from datetime import date
import re
from typing import Literal

from pydantic import BaseModel, ValidationError

from expense_tracker.analytics.spending import is_spending_transaction, query_local_aggregates
from expense_tracker.domain.classification import CATEGORIES
from expense_tracker.domain.money import minor_unit_exponent, to_major_units
from expense_tracker.domain.models import Transaction
from expense_tracker.integrations.gemini import GeminiAdapter


class ChatIntent(BaseModel):
  tool: Literal["overall_spending", "category_totals", "monthly_totals", "top_categories"]
  start_date: str | None = None
  end_date: str | None = None
  category: str | None = None
  currency: str | None = None
  limit: int = 20


def _validated_intent(data: dict) -> ChatIntent:
  try:
    intent = ChatIntent.model_validate(data)
  except ValidationError as error:
    raise ValueError("Gemini returned an invalid spending-query request.") from error
  start = date.fromisoformat(intent.start_date) if intent.start_date else None
  end = date.fromisoformat(intent.end_date) if intent.end_date else None
  if start and end and start > end:
    raise ValueError("The requested date range is invalid.")
  if intent.category is not None and intent.category not in CATEGORIES:
    raise ValueError("The requested category is not supported.")
  if intent.currency is not None and not re.fullmatch(r"[A-Za-z]{3}", intent.currency):
    raise ValueError("The requested currency is invalid.")
  if not 1 <= intent.limit <= 20:
    raise ValueError("The requested result size is invalid.")
  return intent


def _category_from_question(question: str) -> str | None:
  words = " ".join(re.findall(r"[a-z0-9]+", question.casefold()))
  category_names = sorted(
      (
          category for category in CATEGORIES
          if category != "Unknown / Review Required"
      ),
      key=len,
      reverse=True,
  )
  for category in category_names:
    category_words = " ".join(re.findall(r"[a-z0-9]+", category.casefold()))
    if f" {category_words} " in f" {words} ":
      return category

  aliases = {
      "food": "Food & Dining",
      "dining": "Food & Dining",
      "grocery": "Groceries",
      "groceries": "Groceries",
      "utility": "Utilities & Bills",
      "utilities": "Utilities & Bills",
      "investment": "Investments & SIP",
      "investments": "Investments & SIP",
      "fuel": "Travel & Fuel",
      "travel": "Travel & Fuel",
      "health": "Medical & Health",
      "medical": "Medical & Health",
      "housing": "Rent & Housing",
      "rent": "Rent & Housing",
      "fee": "Fees",
      "fees": "Fees",
  }
  return next(
      (
          category
          for alias, category in aliases.items()
          if f" {alias} " in f" {words} "
      ),
      None,
  )


def answer_from_local_question(
    question: str, transactions: list[Transaction]
) -> str | None:
  if not question.strip() or len(question) > 1000:
    raise ValueError("Enter a question of 1,000 characters or fewer.")

  normalized = question.casefold()
  is_highest = bool(re.search(r"\b(most|highest|largest|top|max(?:imum)?)\b", normalized))
  is_lowest = bool(re.search(r"\b(least|lowest|smallest|min(?:imum)?)\b", normalized))
  wants_month = bool(re.search(r"\b(month|monthly)\b", normalized))
  wants_category = bool(re.search(r"\b(categories|category)\b", normalized))
  requested_category = _category_from_question(normalized)
  wants_amount = bool(
      re.search(
          r"\b(how much|amount|total|spend|spent|spending|expense|expenses|cost)\b",
          normalized,
      )
  )
  wants_total = (
      "total" in normalized
      or "overall" in normalized
      or ("how much" in normalized and "spend" in normalized)
  )

  if requested_category and wants_amount:
    dimension = "category_amount"
  elif wants_month and (is_highest or is_lowest):
    dimension = "month"
  elif wants_category and (is_highest or is_lowest):
    dimension = "category"
  elif wants_total:
    dimension = "total"
  elif is_highest or is_lowest:
    dimension = "both_extremes"
  else:
    return None

  expenses = [row for row in transactions if is_spending_transaction(row)]
  if not expenses:
    return "There is no reviewed spending in the selected data."
  category_expenses = (
      [row for row in expenses if row.category == requested_category]
      if dimension == "category_amount" else expenses
  )
  if dimension == "category_amount" and not category_expenses:
    return f"No reviewed spending was recorded in {requested_category}."
  currencies = {row.currency for row in category_expenses}
  if len(currencies) > 1:
    return (
        "Your selected data contains multiple currencies. Filter to one currency "
        "so I don't compare or combine unlike amounts."
    )
  currency = next(iter(currencies))

  if dimension == "category_amount":
    amount = sum(row.amount_minor for row in category_expenses)
    major = to_major_units(amount, currency)
    return (
        f"Total spent in {requested_category}: "
        f"{major:,.{minor_unit_exponent(currency)}f} {currency} "
        f"across {len(category_expenses)} transaction(s)."
    )

  if dimension == "total":
    amount = sum(row.amount_minor for row in expenses)
    major = to_major_units(amount, currency)
    return (
        f"Total reviewed spending in the selected data: "
        f"{major:,.{minor_unit_exponent(currency)}f} {currency} "
        f"across {len(expenses)} transaction(s)."
    )

  def totals_for(key_function) -> dict[str, int]:
    totals: dict[str, int] = {}
    for row in expenses:
      key = key_function(row)
      totals[key] = totals.get(key, 0) + row.amount_minor
    return totals

  dimensions = []
  if dimension in ("month", "both_extremes"):
    monthly_totals = totals_for(
        lambda row: row.transaction_date.strftime("%Y-%m")
    )
    dimensions.append(
        ("month", {key: amount for key, amount in monthly_totals.items() if amount > 0})
    )
  if dimension in ("category", "both_extremes"):
    dimensions.append(
        (
            "category",
            totals_for(lambda row: row.category or "Unknown / Review Required"),
        )
    )
  if not any(totals for _, totals in dimensions):
    return "There is no reviewed spending in the selected data."

  answers = []
  for name, totals in dimensions:
    if not totals:
      continue
    target = min(totals.values()) if is_lowest else max(totals.values())
    labels = sorted(key for key, amount in totals.items() if amount == target)
    amount_text = (
          f"{to_major_units(target, currency):,.{minor_unit_exponent(currency)}f} "
          f"{currency}"
    )
    if name == "month":
        label = ", ".join(
            date.fromisoformat(f"{month}-01").strftime("%B %Y") for month in labels
        )
        qualifier = (
            "Lowest-spending month with recorded expenses"
            if is_lowest else "Highest-spending month"
        )
    else:
        label = ", ".join(labels)
        qualifier = (
            "Lowest-spending category" if is_lowest else "Highest-spending category"
        )
    answers.append(f"{qualifier}: {label} — {amount_text}.")
  return "\n".join(answers)


def answer_with_local_tools(
    question: str, transactions: list[Transaction], gemini: GeminiAdapter
) -> str:
  if not question.strip() or len(question) > 1000:
    raise ValueError("Enter a question of 1,000 characters or fewer.")
  local_answer = answer_from_local_question(question, transactions)
  if local_answer is not None:
    return local_answer
  intent_data = gemini.interpret_question(question, CATEGORIES)
  intent = _validated_intent(intent_data)
  start = date.fromisoformat(intent.start_date) if intent.start_date else None
  end = date.fromisoformat(intent.end_date) if intent.end_date else None
  matching_currencies = {
      row.currency for row in transactions
      if (start is None or row.transaction_date >= start)
      and (end is None or row.transaction_date <= end)
  }
  if intent.currency is None and len(matching_currencies) > 1:
    return (
        "Your local records contain multiple currencies. Please specify one "
        "currency so I don't compare or combine unlike amounts."
    )
  aggregate = query_local_aggregates(
      transactions, intent.tool, start, end, intent.category, intent.currency, intent.limit
  )
  if not aggregate["result"]:
    if aggregate["data_quality"]["transactions_needing_review"]:
      return (
          "No classified expenses matched this query. "
          f"{aggregate['data_quality']['transactions_needing_review']} transaction(s) "
          "in the selected data need classification review."
      )
    return "No matching recorded expenses were found for that query."
  return _format_aggregate_answer(aggregate, start, end, intent.category, intent.currency)


def _format_aggregate_answer(
    aggregate: dict, start: date | None, end: date | None,
    category: str | None, currency: str | None
) -> str:
  filters = []
  filters.append(
      f"{start.isoformat() if start else 'earliest'} through "
      f"{end.isoformat() if end else 'latest'}"
      if start or end else "all recorded dates"
  )
  if currency:
    filters.append(f"currency {currency.upper()}")
  if category:
    filters.append(f"category {category}")
  result = aggregate["result"]
  if aggregate["tool"] == "overall_spending":
    rows = [
        f"{to_major_units(row['total_minor'], row['currency']):,.{row['minor_unit_exponent']}f} {row['currency']}"
        for row in result
    ]
    details = ", ".join(rows)
    summary = f"Recorded spending: {details} across {aggregate['count']} transaction(s)."
  else:
    values = []
    for row in result:
      if "month" in row:
        label = date.fromisoformat(row["month"] + "-01").strftime("%B %Y")
      else:
        label = row["category"]
      amount = to_major_units(row["total_minor"], row["currency"])
      count = row.get("transactions")
      suffix = f" ({count} transaction(s))" if count is not None else ""
      values.append(
          f"{label}: {amount:,.{row['minor_unit_exponent']}f} {row['currency']}{suffix}"
      )
    heading = {
        "category_totals": "Category totals",
        "top_categories": "Largest categories",
        "monthly_totals": "Monthly totals",
    }[aggregate["tool"]]
    summary = f"{heading}:\n" + "\n".join(f"- {value}" for value in values)
  answer = summary + f"\nFilters: {'; '.join(filters)}."
  review_count = aggregate["data_quality"]["transactions_needing_review"]
  if review_count:
    answer += (
        f"\nNote: {review_count} transaction(s) in this selection need review; "
        "classified totals may be incomplete."
    )
  return answer
