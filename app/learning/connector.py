"""Tries each configured AIProvider in priority order, retrying a single
provider's own transient failures with backoff before falling through to
the next one. Adding/reordering/removing providers is a config change (see
app/config.py's ai_provider_priority + per-provider api keys and
app/learning/pipeline.py::_build_connector) -- this class and the analysis
pipeline never need to change for it.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from app.learning.providers.base import AIProvider, ProviderError

logger = logging.getLogger(__name__)


@dataclass
class AnalysisResult:
    provider: str
    model: str
    raw_text: str


class AllProvidersFailedError(Exception):
    pass


class AIConnector:
    def __init__(self, providers: list[AIProvider], max_retries_per_provider: int = 2, backoff_seconds: float = 2.0):
        self.providers = providers
        self.max_retries_per_provider = max_retries_per_provider
        self.backoff_seconds = backoff_seconds

    def complete(self, system_prompt: str, dataset: str) -> AnalysisResult:
        if not self.providers:
            raise AllProvidersFailedError("no AI provider configured")

        errors = []
        for provider in self.providers:
            attempt = 0
            while True:
                attempt += 1
                try:
                    text = provider.complete(system_prompt, dataset)
                    return AnalysisResult(provider=provider.name, model=getattr(provider, "model", ""), raw_text=text)
                except ProviderError as exc:
                    logger.warning("AI provider %s failed (attempt %d): %s", provider.name, attempt, exc)
                    errors.append(f"{provider.name}: {exc}")
                    if exc.retryable and attempt <= self.max_retries_per_provider:
                        if self.backoff_seconds:
                            time.sleep(self.backoff_seconds)
                        continue
                    break
        raise AllProvidersFailedError("; ".join(errors))
