"""The provider abstraction the AI connector (app/learning/connector.py)
fans out over. Adding a new free-tier vendor means adding one small class
here, never touching the connector or the analysis pipeline -- see
OpenAICompatibleProvider (covers OpenRouter/Groq/a local Ollama, all of
which speak the same /chat/completions wire format) and GeminiProvider (a
structurally different REST shape) as the two concrete examples.
"""

from __future__ import annotations

from abc import ABC, abstractmethod


class ProviderError(Exception):
    """Raised by AIProvider.complete() on any failure. `retryable` tells the
    connector whether to retry this same provider (timeouts, 429, 5xx) or
    give up on it immediately and fall through to the next one (bad
    request, auth failure, malformed response)."""

    def __init__(self, message: str, retryable: bool = False):
        super().__init__(message)
        self.retryable = retryable


class AIProvider(ABC):
    name: str
    model: str

    @abstractmethod
    def complete(self, system_prompt: str, dataset: str) -> str:
        """Returns the raw text response. Raises ProviderError on failure."""
