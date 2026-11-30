import json
import os

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from expense_tracker.integrations.llm_provider import LLMProvider
from expense_tracker.domain.classification import redact_identifiers


class CategorySuggestion(BaseModel):
  merchant: str
  category: str
  reason: str
  confidence: float = Field(ge=0, le=1)


class CategorySuggestionResponse(BaseModel):
  suggestions: list[CategorySuggestion]


class ChatIntentResponse(BaseModel):
  tool: str
  start_date: str | None = None
  end_date: str | None = None
  category: str | None = None
  currency: str | None = None
  limit: int = 20


class GeminiAdapter:
  def __init__(
      self, api_key: str | None = None, provider: LLMProvider | None = None
  ):
    self.api_key = (api_key if api_key is not None else os.environ.get("GEMINI_API_KEY", "")).strip()
    if not self.api_key:
      raise ValueError("Gemini is not configured. Set GEMINI_API_KEY to enable it.")
    self.provider = provider or LLMProvider()

  def _client(self) -> genai.Client:
    return genai.Client(
        api_key=self.api_key,
        http_options=types.HttpOptions(
            retry_options=types.HttpRetryOptions(
                attempts=1,
                http_status_codes=[408, 429, 500, 502, 503, 504],
            )
        ),
    )

  def _generate_content(self, prompt: str, config: types.GenerateContentConfig):
    def request(model: str):
      with self._client() as client:
        return client.models.generate_content(
            model=model,
            contents=prompt,
            config=config,
        )

    return self.provider.generate(request)

  def suggest_categories(self, merchants: list[str], categories: tuple[str, ...]) -> list[dict]:
    if len(merchants) > 100:
      raise ValueError("Categorization requests are limited to 100 merchant labels.")
    prompt = (
        "Suggest one category for each sanitized merchant label. Return only the "
        "provided merchant labels and one exact category from the allowlist. "
        "Use Unknown / Review Required when evidence is insufficient. Suggestions "
        "are not accounting decisions.\n"
        f"Allowed categories: {json.dumps(categories)}\n"
        f"Merchant labels: {json.dumps(merchants)}"
    )
    response = self._generate_content(
        prompt,
        types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=CategorySuggestionResponse,
            temperature=0.1,
        ),
      )
    try:
      payload = json.loads(response.text or "")
      suggestions = payload["suggestions"]
    except (TypeError, ValueError, KeyError) as error:
      raise ValueError("Gemini returned malformed categorization suggestions.") from error
    if not isinstance(suggestions, list) or len(suggestions) > 100:
      raise ValueError("Gemini returned malformed categorization suggestions.")
    valid_merchants = set(merchants)
    results = []
    for suggestion in suggestions:
      if not isinstance(suggestion, dict):
        raise ValueError("Gemini returned malformed categorization suggestions.")
      merchant = suggestion.get("merchant")
      category = suggestion.get("category")
      confidence = suggestion.get("confidence")
      if (
          isinstance(merchant, str)
          and merchant in valid_merchants
          and isinstance(category, str)
          and category in categories
          and isinstance(suggestion.get("reason"), str)
          and len(suggestion["reason"]) <= 500
          and isinstance(confidence, (int, float))
          and not isinstance(confidence, bool)
          and 0 <= confidence <= 1
      ):
        results.append(suggestion)
      else:
        raise ValueError("Gemini returned an unsupported categorization suggestion.")
    return results

  def interpret_question(self, question: str, categories: tuple[str, ...]) -> dict:
    question = redact_identifiers(question)
    prompt = (
        "Interpret the user's question as exactly one read-only local spending "
        "query. Never request raw transactions or make changes. Use only these "
        "tools: overall_spending, category_totals, monthly_totals, top_categories. "
        "Dates must be ISO YYYY-MM-DD. Category must exactly match the allowlist. "
        "If a filter is not clear, omit it. Limit results to 20.\n"
        f"Categories: {json.dumps(categories)}\nQuestion: {question}"
    )
    response = self._generate_content(
        prompt,
        types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=ChatIntentResponse,
            temperature=0,
        ),
      )
    try:
      return json.loads(response.text or "")
    except (TypeError, ValueError) as error:
      raise ValueError("Gemini returned a malformed spending query.") from error

