import unittest
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from expense_tracker.integrations.llm_provider import LLMProvider, LLMProviderError


class RateLimitError(Exception):
  code = 429


class ServiceUnavailableError(Exception):
  status_code = 503


class ModelNotFoundError(Exception):
  status_code = 404


class LLMProviderTests(unittest.TestCase):
  def test_default_model_order_uses_text_generation_fallback(self) -> None:
    request = Mock(side_effect=[ServiceUnavailableError("busy"), "fallback response"])
    provider = LLMProvider(max_attempts=1, sleep=Mock())

    self.assertEqual(provider.generate(request), "fallback response")
    self.assertEqual(
        [call.args[0] for call in request.call_args_list],
        ["gemini-3.8-flash", "gemini-3.6-flash"],
    )

  def test_retries_primary_with_exponential_backoff_then_falls_back(self) -> None:
    sleep = Mock()
    request = Mock(
        side_effect=[
            RateLimitError("rate limit exceeded"),
            ServiceUnavailableError("temporarily unavailable"),
            ServiceUnavailableError("temporarily unavailable"),
            "fallback response",
        ]
    )
    provider = LLMProvider(
        models=("primary", "fallback"),
        max_attempts=3,
        initial_delay_seconds=1,
        max_delay_seconds=4,
        sleep=sleep,
    )

    result = provider.generate(request)

    self.assertEqual(result, "fallback response")
    self.assertEqual([call.args[0] for call in request.call_args_list], [
        "primary", "primary", "primary", "fallback"
    ])
    self.assertEqual([call.args[0] for call in sleep.call_args_list], [1, 2])

  def test_model_not_found_skips_to_next_configured_model(self) -> None:
    request = Mock(side_effect=[ModelNotFoundError("model not found"), "available"])
    provider = LLMProvider(models=("unavailable", "available"), sleep=Mock())

    self.assertEqual(provider.generate(request), "available")
    self.assertEqual([call.args[0] for call in request.call_args_list], [
        "unavailable", "available"
    ])

  def test_all_transient_models_failing_raises_meaningful_error(self) -> None:
    provider = LLMProvider(
        models=("primary", "fallback"),
        max_attempts=1,
        sleep=Mock(),
    )

    with self.assertRaisesRegex(LLMProviderError, "All configured LLM models failed") as raised:
      provider.generate(lambda model: (_ for _ in ()).throw(RateLimitError("quota exhausted")))

    self.assertEqual([model for model, _ in raised.exception.failures], ["primary", "fallback"])
    self.assertIn("quota exhausted", str(raised.exception))

  def test_non_retryable_request_error_is_not_hidden_by_fallback(self) -> None:
    error = ValueError("invalid request")
    request = Mock(side_effect=error)
    provider = LLMProvider(models=("primary", "fallback"), sleep=Mock())

    with self.assertRaises(ValueError) as raised:
      provider.generate(request)

    self.assertIs(raised.exception, error)
    request.assert_called_once_with("primary")


if __name__ == "__main__":
  unittest.main()
