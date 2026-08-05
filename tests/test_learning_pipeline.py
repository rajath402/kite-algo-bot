import json
from unittest.mock import patch

WELL_FORMED_RESPONSE = json.dumps(
    [
        {
            "summary": "Stop-losses are too tight",
            "confidence": 0.75,
            "priority": "High",
            "category": "stop_loss",
            "affected_modules": ["Risk Manager"],
            "recommendation": "Widen ATR multiplier",
            "expected_benefit": "Fewer premature exits",
            "possible_risks": "Larger drawdowns",
            "requires_backtesting": True,
            "markdown_prompt": "# Widen stop-loss\n...",
        }
    ]
)


def _settings_with_no_providers():
    from app.config import Settings

    return Settings(kite_api_key="k", kite_api_secret="s", ai_provider_priority="")


def test_run_analysis_persists_run_and_recommendations_on_success():
    from app.learning.connector import AnalysisResult
    from app.learning.pipeline import run_analysis
    from app.persistence import db as db_module
    from app.persistence.models import Recommendation

    db_module.init_db()
    with db_module.get_session() as session:
        with patch("app.learning.pipeline.AIConnector.complete") as mock_complete:
            mock_complete.return_value = AnalysisResult(provider="groq", model="llama-3.1-8b-instant", raw_text=WELL_FORMED_RESPONSE)
            run = run_analysis(session, trigger="manual", settings=_settings_with_no_providers())

    assert run.status == "success"
    assert run.provider_used == "groq"
    assert run.recommendations_created == 1

    with db_module.get_session() as session:
        from sqlmodel import select

        recs = session.exec(select(Recommendation)).all()

    assert len(recs) == 1
    assert recs[0].category == "stop_loss"
    assert recs[0].status == "new"
    assert recs[0].markdown_prompt.startswith("# Widen stop-loss")
    assert recs[0].original_markdown_prompt == recs[0].markdown_prompt


def test_run_analysis_marks_run_failed_when_every_provider_fails():
    from app.learning.pipeline import run_analysis
    from app.persistence import db as db_module
    from app.persistence.models import Recommendation

    db_module.init_db()
    with db_module.get_session() as session:
        run = run_analysis(session, trigger="manual", settings=_settings_with_no_providers())

    assert run.status == "failed"
    assert run.error
    assert run.finished_at is not None

    with db_module.get_session() as session:
        from sqlmodel import select

        recs = session.exec(select(Recommendation)).all()
    assert recs == []


def test_build_connector_skips_providers_with_no_api_key():
    from app.config import Settings
    from app.learning.pipeline import build_connector
    from app.learning.secrets import set_provider_key
    from app.persistence import db as db_module

    db_module.init_db()
    settings = Settings(kite_api_key="k", kite_api_secret="s", ai_provider_priority="openrouter,groq,gemini")
    with db_module.get_session() as session:
        set_provider_key(session, "groq", "gk")
        connector = build_connector(session, settings)

    assert [p.name for p in connector.providers] == ["groq"]


def test_build_connector_respects_priority_order():
    from app.config import Settings
    from app.learning.pipeline import build_connector
    from app.learning.secrets import set_provider_key
    from app.persistence import db as db_module

    db_module.init_db()
    settings = Settings(kite_api_key="k", kite_api_secret="s", ai_provider_priority="gemini,groq")
    with db_module.get_session() as session:
        set_provider_key(session, "groq", "gk")
        set_provider_key(session, "gemini", "gem")
        connector = build_connector(session, settings)

    assert [p.name for p in connector.providers] == ["gemini", "groq"]
