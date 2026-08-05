"""The single function both the daily scheduler job and the dashboard's
manual "Run AI Analysis" button call: export -> connector.complete -> parse
-> persist. Never raises -- a fully failed run (bad/missing API keys, every
provider down) is recorded as an AnalysisRun with status="failed" and an
error string, exactly like a successful one, so both the scheduler and the
dashboard handle it the same uneventful way.
"""

from __future__ import annotations

import json
from datetime import datetime

from sqlmodel import Session

from app.config import Settings
from app.learning.connector import AIConnector, AllProvidersFailedError
from app.learning.portfolio_snapshot import build_portfolio_snapshot
from app.learning.prompting import build_system_prompt
from app.learning.providers.gemini import GeminiProvider
from app.learning.providers.openai_compatible import OpenAICompatibleProvider
from app.learning.secrets import get_decrypted_key
from app.learning.trade_export import build_trade_csv
from app.learning.response_parser import parse_ai_response
from app.persistence.models import AnalysisRun, Recommendation

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
GROQ_BASE_URL = "https://api.groq.com/openai/v1"


def build_connector(session: Session, settings: Settings) -> AIConnector:
    """API keys come from the encrypted LearningCredentials DB row (set via
    the dashboard's Strategy & Config tab -- see app/learning/secrets.py),
    not from Settings/.env: model names and provider priority are the only
    AI-provider knobs still sourced from Settings, since they're not
    secrets and ship with working defaults."""
    openrouter_key = get_decrypted_key(session, "openrouter")
    groq_key = get_decrypted_key(session, "groq")
    gemini_key = get_decrypted_key(session, "gemini")

    factories = {
        "openrouter": lambda: OpenAICompatibleProvider("openrouter", OPENROUTER_BASE_URL, openrouter_key, settings.openrouter_model)
        if openrouter_key
        else None,
        "groq": lambda: OpenAICompatibleProvider("groq", GROQ_BASE_URL, groq_key, settings.groq_model) if groq_key else None,
        "gemini": lambda: GeminiProvider(gemini_key, settings.gemini_model) if gemini_key else None,
    }
    order = [name.strip() for name in settings.ai_provider_priority.split(",") if name.strip()]
    providers = [provider for name in order if (provider := factories.get(name, lambda: None)()) is not None]
    return AIConnector(providers)


def run_analysis(session: Session, trigger: str = "manual", settings: Settings | None = None) -> AnalysisRun:
    if settings is None:
        from app.config import settings as settings  # local import: always the current (possibly test-reloaded) instance
    run = AnalysisRun(trigger=trigger, status="running")
    session.add(run)
    session.commit()
    session.refresh(run)

    try:
        csv_text, filename = build_trade_csv(session)
        snapshot = build_portfolio_snapshot(session)
        dataset = f"{csv_text}\n\n---PORTFOLIO CONTEXT (JSON)---\n{json.dumps(snapshot, default=str)}"

        connector = build_connector(session, settings)
        result = connector.complete(build_system_prompt(), dataset)
        recommendations = parse_ai_response(result.raw_text)

        for rec in recommendations:
            session.add(
                Recommendation(
                    run_id=run.id,
                    provider=result.provider,
                    model=result.model,
                    dataset_filename=filename,
                    confidence=rec["confidence"],
                    priority=rec["priority"],
                    category=rec["category"],
                    affected_modules=json.dumps(rec["affected_modules"]),
                    summary=rec["summary"],
                    recommendation_json=json.dumps(rec),
                    markdown_prompt=rec["markdown_prompt"],
                    original_markdown_prompt=rec["markdown_prompt"],
                )
            )

        run.status = "success"
        run.dataset_filename = filename
        run.provider_used = result.provider
        run.model_used = result.model
        run.recommendations_created = len(recommendations)
    except AllProvidersFailedError as exc:
        run.status = "failed"
        run.error = str(exc)
    except Exception as exc:  # a bad dataset/response must never crash the caller (scheduler or dashboard)
        run.status = "failed"
        run.error = str(exc)
    finally:
        run.finished_at = datetime.utcnow()
        session.add(run)
        session.commit()
        session.refresh(run)

    return run
