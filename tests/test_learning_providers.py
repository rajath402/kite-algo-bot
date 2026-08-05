from unittest.mock import MagicMock, patch

import httpx
import pytest


def _response(status_code, json_body=None, text=""):
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = json_body or {}
    resp.text = text
    return resp


class TestOpenAICompatibleProvider:
    def test_complete_returns_message_content_on_success(self):
        from app.learning.providers.openai_compatible import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider("openrouter", "https://openrouter.ai/api/v1", "key", "some-model")
        with patch("app.learning.providers.openai_compatible.httpx.post") as mock_post:
            mock_post.return_value = _response(200, {"choices": [{"message": {"content": "hello world"}}]})
            result = provider.complete("system", "dataset")

        assert result == "hello world"
        called_url = mock_post.call_args.args[0]
        assert called_url == "https://openrouter.ai/api/v1/chat/completions"

    def test_429_raises_retryable_provider_error(self):
        from app.learning.providers.base import ProviderError
        from app.learning.providers.openai_compatible import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider("groq", "https://api.groq.com/openai/v1", "key", "model")
        with patch("app.learning.providers.openai_compatible.httpx.post") as mock_post:
            mock_post.return_value = _response(429, text="rate limited")
            with pytest.raises(ProviderError) as exc_info:
                provider.complete("system", "dataset")

        assert exc_info.value.retryable is True

    def test_401_raises_non_retryable_provider_error(self):
        from app.learning.providers.base import ProviderError
        from app.learning.providers.openai_compatible import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider("groq", "https://api.groq.com/openai/v1", "bad-key", "model")
        with patch("app.learning.providers.openai_compatible.httpx.post") as mock_post:
            mock_post.return_value = _response(401, text="unauthorized")
            with pytest.raises(ProviderError) as exc_info:
                provider.complete("system", "dataset")

        assert exc_info.value.retryable is False

    def test_timeout_raises_retryable_provider_error(self):
        from app.learning.providers.base import ProviderError
        from app.learning.providers.openai_compatible import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider("groq", "https://api.groq.com/openai/v1", "key", "model")
        with patch("app.learning.providers.openai_compatible.httpx.post", side_effect=httpx.TimeoutException("timed out")):
            with pytest.raises(ProviderError) as exc_info:
                provider.complete("system", "dataset")

        assert exc_info.value.retryable is True

    def test_malformed_response_shape_raises_non_retryable_provider_error(self):
        from app.learning.providers.base import ProviderError
        from app.learning.providers.openai_compatible import OpenAICompatibleProvider

        provider = OpenAICompatibleProvider("groq", "https://api.groq.com/openai/v1", "key", "model")
        with patch("app.learning.providers.openai_compatible.httpx.post") as mock_post:
            mock_post.return_value = _response(200, {"unexpected": "shape"})
            with pytest.raises(ProviderError) as exc_info:
                provider.complete("system", "dataset")

        assert exc_info.value.retryable is False


class TestGeminiProvider:
    def test_complete_returns_text_from_candidates(self):
        from app.learning.providers.gemini import GeminiProvider

        provider = GeminiProvider("key", "gemini-1.5-flash")
        with patch("app.learning.providers.gemini.httpx.post") as mock_post:
            mock_post.return_value = _response(200, {"candidates": [{"content": {"parts": [{"text": "gemini says hi"}]}}]})
            result = provider.complete("system", "dataset")

        assert result == "gemini says hi"

    def test_5xx_raises_retryable_provider_error(self):
        from app.learning.providers.base import ProviderError
        from app.learning.providers.gemini import GeminiProvider

        provider = GeminiProvider("key")
        with patch("app.learning.providers.gemini.httpx.post") as mock_post:
            mock_post.return_value = _response(503, text="unavailable")
            with pytest.raises(ProviderError) as exc_info:
                provider.complete("system", "dataset")

        assert exc_info.value.retryable is True


class TestAIConnector:
    def test_falls_through_to_next_provider_after_non_retryable_failure(self):
        from app.learning.connector import AIConnector
        from app.learning.providers.base import AIProvider, ProviderError

        class FailingProvider(AIProvider):
            name = "failing"
            model = "m"

            def complete(self, system_prompt, dataset):
                raise ProviderError("bad request", retryable=False)

        class WorkingProvider(AIProvider):
            name = "working"
            model = "m2"

            def complete(self, system_prompt, dataset):
                return "success"

        connector = AIConnector([FailingProvider(), WorkingProvider()], backoff_seconds=0)
        result = connector.complete("system", "dataset")

        assert result.provider == "working"
        assert result.raw_text == "success"

    def test_retries_a_retryable_failure_before_falling_through(self):
        from app.learning.connector import AIConnector
        from app.learning.providers.base import AIProvider, ProviderError

        calls = []

        class FlakyProvider(AIProvider):
            name = "flaky"
            model = "m"

            def complete(self, system_prompt, dataset):
                calls.append(1)
                if len(calls) < 2:
                    raise ProviderError("timeout", retryable=True)
                return "recovered"

        connector = AIConnector([FlakyProvider()], max_retries_per_provider=2, backoff_seconds=0)
        result = connector.complete("system", "dataset")

        assert result.raw_text == "recovered"
        assert len(calls) == 2

    def test_raises_when_every_provider_fails(self):
        from app.learning.connector import AIConnector, AllProvidersFailedError
        from app.learning.providers.base import AIProvider, ProviderError

        class AlwaysFails(AIProvider):
            name = "always_fails"
            model = "m"

            def complete(self, system_prompt, dataset):
                raise ProviderError("nope", retryable=False)

        connector = AIConnector([AlwaysFails()], backoff_seconds=0)
        with pytest.raises(AllProvidersFailedError):
            connector.complete("system", "dataset")

    def test_raises_when_no_providers_configured(self):
        from app.learning.connector import AIConnector, AllProvidersFailedError

        connector = AIConnector([])
        with pytest.raises(AllProvidersFailedError):
            connector.complete("system", "dataset")
