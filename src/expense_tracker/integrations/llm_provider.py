import logging
import re
import time
from collections.abc import Callable, Sequence
from typing import TypeVar

from expense_tracker.integrations.llm_config import (
    FALLBACK_MODELS,
    INITIAL_RETRY_DELAY_SECONDS,
    MAX_ATTEMPTS_PER_MODEL,
    MAX_RETRY_DELAY_SECONDS,
    PRIMARY_MODEL,
)


ResponseT = TypeVar("ResponseT")
logger = logging.getLogger(__name__)


class LLMProviderError(RuntimeError):
  def __init__(self, failures: list[tuple[str, Exception]]):
    self.failures = tuple(failures)
    details = "; ".join(
        f"{model}: {type(error).__name__}: {error}" for model, error in failures
    )
    super().__init__(f"All configured LLM models failed. {details}")


class LLMProvider:
  def __init__(
      self,
      models: Sequence[str] | None = None,
      max_attempts: int = MAX_ATTEMPTS_PER_MODEL,
      initial_delay_seconds: float = INITIAL_RETRY_DELAY_SECONDS,
      max_delay_seconds: float = MAX_RETRY_DELAY_SECONDS,
      sleep: Callable[[float], None] | None = None,
  ):
    configured_models = (
        (PRIMARY_MODEL, *FALLBACK_MODELS) if models is None else models
    )
    self.models = tuple(dict.fromkeys(model.strip() for model in configured_models))
    if not self.models or any(not model for model in self.models):
      raise ValueError("At least one non-empty LLM model must be configured.")
    if max_attempts < 1:
      raise ValueError("max_attempts must be at least 1.")
    if initial_delay_seconds < 0 or max_delay_seconds < 0:
      raise ValueError("Retry delays cannot be negative.")
    self.max_attempts = max_attempts
    self.initial_delay_seconds = initial_delay_seconds
    self.max_delay_seconds = max_delay_seconds
    self._sleep = sleep or time.sleep

  def generate(self, request: Callable[[str], ResponseT]) -> ResponseT:
    failures: list[tuple[str, Exception]] = []
    for model in self.models:
      logger.info("Using LLM model %s", model)
      for attempt in range(1, self.max_attempts + 1):
        try:
          return request(model)
        except Exception as error:
          logger.warning(
              "LLM model %s failed on attempt %d/%d: %s: %s",
              model,
              attempt,
              self.max_attempts,
              type(error).__name__,
              error,
          )
          if _is_retryable(error):
            if attempt < self.max_attempts:
              self._sleep(
                  min(
                      self.initial_delay_seconds * (2 ** (attempt - 1)),
                      self.max_delay_seconds,
                  )
              )
              continue
            failures.append((model, error))
            break
          if _is_model_unavailable(error):
            failures.append((model, error))
            break
          raise
    raise LLMProviderError(failures) from failures[-1][1]


def _status_code(error: Exception) -> int | None:
  for attribute in ("code", "status_code"):
    value = getattr(error, attribute, None)
    if isinstance(value, int):
      return value
    if isinstance(value, str) and value.isdigit():
      return int(value)
  return None


def _is_retryable(error: Exception) -> bool:
  if _status_code(error) in {408, 429, 500, 502, 503, 504}:
    return True
  if isinstance(error, (TimeoutError, ConnectionError)):
    return True
  message = str(error).casefold()
  return any(
      phrase in message
      for phrase in (
          "rate limit",
          "quota",
          "resource exhausted",
          "too many requests",
          "temporarily unavailable",
          "service unavailable",
          "unavailable",
      )
  )


def _is_model_unavailable(error: Exception) -> bool:
  if _status_code(error) == 404:
    return True
  message = str(error).casefold()
  return bool(re.search(r"\bmodel\b.*\b(not found|does not exist|not available)\b", message))
