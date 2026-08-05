"""Google Gemini's generateContent REST shape -- deliberately structurally
different from OpenAICompatibleProvider, proving the AIProvider abstraction
isn't secretly tied to one vendor's wire format.
"""

from __future__ import annotations

import httpx

from app.learning.providers.base import AIProvider, ProviderError

GEMINI_BASE_URL = "https://generativelanguage.googleapis.com/v1beta"


class GeminiProvider(AIProvider):
    def __init__(self, api_key: str, model: str = "gemini-1.5-flash", timeout: float = 60.0):
        self.name = "gemini"
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def complete(self, system_prompt: str, dataset: str) -> str:
        url = f"{GEMINI_BASE_URL}/models/{self.model}:generateContent"
        try:
            response = httpx.post(
                url,
                params={"key": self.api_key},
                json={
                    "systemInstruction": {"parts": [{"text": system_prompt}]},
                    "contents": [{"parts": [{"text": dataset}]}],
                },
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError("gemini: request timed out", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"gemini: request failed ({exc})", retryable=True) from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderError(f"gemini: HTTP {response.status_code}", retryable=True)
        if response.status_code >= 400:
            raise ProviderError(f"gemini: HTTP {response.status_code} - {response.text[:200]}", retryable=False)

        try:
            data = response.json()
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except (KeyError, IndexError, ValueError) as exc:
            raise ProviderError("gemini: unexpected response shape", retryable=False) from exc
