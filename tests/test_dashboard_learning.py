import json
from unittest.mock import patch


def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def _closed_position_kwargs(**overrides):
    from app.config import InstrumentMode, TradingMode
    from datetime import datetime

    defaults = dict(
        opening_intent_id="intent-1",
        strategy_name="ema_crossover",
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        direction="LONG",
        quantity=2,
        mode=TradingMode.PAPER,
        entry_price=100.0,
        entry_time=datetime(2026, 7, 31, 9, 15),
        exit_price=105.0,
        exit_time=datetime(2026, 7, 31, 9, 20),
        status="CLOSED",
        gross_pnl=10.0,
        costs=1.0,
        net_pnl=9.0,
    )
    defaults.update(overrides)
    return defaults


def test_export_csv_returns_attachment_even_with_no_trades():
    with _client() as client:
        response = client.get("/api/learning/export.csv")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment; filename=" in response.headers["content-disposition"]
    assert response.text.strip().splitlines()  # header row present


def test_export_csv_includes_a_closed_trade():
    from app.config import InstrumentMode, TradingMode
    from app.persistence import db as db_module
    from app.persistence.models import OrderIntent, Position

    with _client() as client:
        db_module.init_db()
        with db_module.get_session() as session:
            session.add(
                OrderIntent(
                    id="intent-1",
                    strategy_name="ema_crossover",
                    instrument_mode=InstrumentMode.EQUITY_INTRADAY,
                    tradingsymbol="RELIANCE",
                    exchange="NSE",
                    transaction_type="BUY",
                    quantity=2,
                    order_type="MARKET",
                    product="MIS",
                    mode=TradingMode.PAPER,
                    status="CONFIRMED",
                )
            )
            session.add(Position(**_closed_position_kwargs()))
            session.commit()

        response = client.get("/api/learning/export.csv")

    assert response.status_code == 200
    assert "RELIANCE" in response.text


def test_analyze_now_reports_failure_gracefully_with_no_providers_configured():
    with _client() as client:
        response = client.post("/api/learning/analyze-now")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "failed"
    assert body["error"]


def test_analyze_now_with_mocked_connector_creates_recommendations():
    from app.learning.connector import AnalysisResult

    with _client() as client:
        with patch("app.learning.pipeline.AIConnector.complete") as mock_complete:
            mock_complete.return_value = AnalysisResult(
                provider="groq",
                model="llama-3.1-8b-instant",
                raw_text=json.dumps(
                    [
                        {
                            "summary": "test finding",
                            "confidence": 0.5,
                            "priority": "Medium",
                            "category": "other",
                            "affected_modules": [],
                            "recommendation": "do something",
                            "expected_benefit": "",
                            "possible_risks": "",
                            "requires_backtesting": False,
                            "markdown_prompt": "# do something",
                        }
                    ]
                ),
            )
            response = client.post("/api/learning/analyze-now")

        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "success"
        assert body["recommendations_created"] == 1

        listing = client.get("/api/learning/recommendations").json()
        assert len(listing) == 1
        assert listing[0]["summary"] == "test finding"
        assert listing[0]["status"] == "new"

        rec_id = listing[0]["id"]
        approved = client.post(f"/api/learning/recommendations/{rec_id}/status", json={"status": "approved"})
        assert approved.status_code == 200
        assert approved.json()["status"] == "approved"

        edited = client.post(
            f"/api/learning/recommendations/{rec_id}/prompt",
            json={"markdown_prompt": "# revised prompt", "note": "clarified wording"},
        )
        assert edited.status_code == 200
        assert edited.json()["markdown_prompt"] == "# revised prompt"
        revisions = json.loads(edited.json()["prompt_revisions"])
        assert len(revisions) == 1
        assert revisions[0]["text"] == "# do something"


def test_update_recommendation_status_rejects_unknown_status():
    from app.learning.connector import AnalysisResult

    with _client() as client:
        with patch("app.learning.pipeline.AIConnector.complete") as mock_complete:
            mock_complete.return_value = AnalysisResult(
                provider="groq",
                model="m",
                raw_text=json.dumps(
                    [{"summary": "x", "priority": "Low", "category": "other", "recommendation": "y", "markdown_prompt": "z"}]
                ),
            )
            client.post("/api/learning/analyze-now")

        rec_id = client.get("/api/learning/recommendations").json()[0]["id"]
        response = client.post(f"/api/learning/recommendations/{rec_id}/status", json={"status": "bogus"})

    assert response.status_code == 400


def test_update_status_on_missing_recommendation_404s():
    with _client() as client:
        response = client.post("/api/learning/recommendations/999/status", json={"status": "approved"})

    assert response.status_code == 404


def test_runs_endpoint_reflects_analyze_now_history():
    with _client() as client:
        client.post("/api/learning/analyze-now")
        response = client.get("/api/learning/runs")

    assert response.status_code == 200
    runs = response.json()
    assert len(runs) == 1
    assert runs[0]["trigger"] == "manual"


def test_credentials_get_starts_all_unconfigured():
    with _client() as client:
        response = client.get("/api/learning/credentials")

    assert response.status_code == 200
    body = response.json()
    assert body == {
        "openrouter": {"configured": False},
        "groq": {"configured": False},
        "gemini": {"configured": False},
    }


def test_credentials_post_never_echoes_the_raw_key_back():
    with _client() as client:
        response = client.post("/api/learning/credentials", json={"groq_api_key": "gk-super-secret-value"})

    assert response.status_code == 200
    body = response.json()
    assert "gk-super-secret-value" not in json.dumps(body)
    assert body["groq"]["configured"] is True
    assert body["openrouter"]["configured"] is False


def test_credentials_post_partial_body_leaves_other_providers_untouched():
    with _client() as client:
        client.post("/api/learning/credentials", json={"openrouter_api_key": "or-key"})
        response = client.post("/api/learning/credentials", json={"groq_api_key": "gk-key"})

    assert response.status_code == 200
    body = response.json()
    assert body["openrouter"]["configured"] is True  # untouched by the second POST, which omitted this field
    assert body["groq"]["configured"] is True


def test_credentials_post_empty_string_clears_a_key():
    with _client() as client:
        client.post("/api/learning/credentials", json={"gemini_api_key": "gem-key"})
        response = client.post("/api/learning/credentials", json={"gemini_api_key": ""})

    assert response.status_code == 200
    assert response.json()["gemini"]["configured"] is False


def test_analyze_now_uses_a_key_saved_via_the_credentials_endpoint():
    from app.learning.connector import AnalysisResult

    with _client() as client:
        client.post("/api/learning/credentials", json={"groq_api_key": "gk-real-key"})

        with patch("app.learning.pipeline.AIConnector.complete") as mock_complete:
            mock_complete.return_value = AnalysisResult(provider="groq", model="llama-3.1-8b-instant", raw_text="[]")
            response = client.post("/api/learning/analyze-now")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "success"
    # the connector was actually built with a real (decrypted) groq provider configured
    assert mock_complete.call_count == 1
