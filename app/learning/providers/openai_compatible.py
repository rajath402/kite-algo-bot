"""One class for every free-tier vendor that speaks the OpenAI
chat-completions wire format -- OpenRouter and Groq today; a locally-run
Ollama later is just base_url="http://localhost:11434/v1" with no new code.
"""

from __future__ import annotations

import httpx

from app.learning.providers.base import AIProvider, ProviderError


class OpenAICompatibleProvider(AIProvider):
    def __init__(self, name: str, base_url: str, api_key: str, model: str, timeout: float = 60.0):
        self.name = name
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model = model
        self.timeout = timeout

    def complete(self, system_prompt: str, dataset: str) -> str:
        try:
            response = httpx.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"},
                json={
                    "model": self.model,
                    "messages": [
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": dataset},
                    ],
                },
                timeout=self.timeout,
            )
        except httpx.TimeoutException as exc:
            raise ProviderError(f"{self.name}: request timed out", retryable=True) from exc
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name}: request failed ({exc})", retryable=True) from exc

        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderError(f"{self.name}: HTTP {response.status_code}", retryable=True)
        if response.status_code >= 400:
            raise ProviderError(f"{self.name}: HTTP {response.status_code} - {response.text[:200]}", retryable=False)

        try:
            data = response.json()
            return data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, ValueError) as exc:
            raise ProviderError(f"{self.name}: unexpected response shape", retryable=False) from exc
