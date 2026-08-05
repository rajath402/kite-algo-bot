def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def test_get_futures_seeds_the_known_indices_on_first_call():
    with _client() as client:
        response = client.get("/api/futures")
        assert response.status_code == 200
        body = response.json()

        assert body["futures_enabled"] is False
        assert [row["index_name"] for row in body["indices"]] == ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]
        assert all(row["enabled"] is False for row in body["indices"])
        assert all(row["tradingsymbol"] is None for row in body["indices"])


def test_get_futures_is_idempotent_and_does_not_duplicate_rows():
    with _client() as client:
        client.get("/api/futures")
        response = client.get("/api/futures")

    assert len(response.json()["indices"]) == 4


def test_toggle_futures_index_flips_enabled():
    with _client() as client:
        client.get("/api/futures")  # seed
        response = client.post("/api/futures/NIFTY/toggle")
        assert response.status_code == 200
        assert response.json()["enabled"] is True

        response = client.post("/api/futures/NIFTY/toggle")
        assert response.json()["enabled"] is False


def test_toggle_unknown_index_404s():
    with _client() as client:
        response = client.post("/api/futures/DOWJONES/toggle")
        assert response.status_code == 404


def test_get_futures_reports_active_and_open_position_flags():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument

    with _client() as client:
        client.get("/api/futures")  # seed

        with db_module.get_session() as session:
            session.add(
                ActiveInstrument(
                    instrument_token=1001,
                    tradingsymbol="NIFTY24AUGFUT",
                    exchange="NFO",
                    promoted_by_strategy="futures_index_enabled",
                )
            )
            session.commit()

            from app.persistence.models import FuturesIndexWatchlist

            row = session.get(FuturesIndexWatchlist, "NIFTY")
            row.enabled = True
            row.instrument_token = 1001
            row.tradingsymbol = "NIFTY24AUGFUT"
            session.add(row)
            session.commit()

        body = client.get("/api/futures").json()
        nifty_row = next(r for r in body["indices"] if r["index_name"] == "NIFTY")

    assert nifty_row["active"] is True
    assert nifty_row["has_open_position"] is False


def test_update_config_changes_futures_settings():
    with _client() as client:
        response = client.post(
            "/api/config", json={"futures_enabled": True, "futures_rollover_days_before_expiry": 3}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["futures_enabled"] is True
        assert body["futures_rollover_days_before_expiry"] == 3


def test_update_config_rejects_negative_futures_rollover_days():
    with _client() as client:
        response = client.post("/api/config", json={"futures_rollover_days_before_expiry": -1})
        assert response.status_code == 400


def test_update_config_sets_and_clears_the_futures_risk_pool_override():
    with _client() as client:
        response = client.post(
            "/api/config", json={"futures_max_capital_allocated": 20_000, "futures_max_concurrent_positions": 1}
        )
        assert response.status_code == 200
        body = response.json()
        assert body["futures_max_capital_allocated"] == 20_000
        assert body["futures_max_concurrent_positions"] == 1

        # Explicit null clears the override back to "no isolation" (see app/engine.py::risk_pool_scope).
        response = client.post("/api/config", json={"futures_max_capital_allocated": None})
        assert response.status_code == 200
        assert response.json()["futures_max_capital_allocated"] is None


def test_update_config_rejects_non_positive_futures_risk_pool_override():
    with _client() as client:
        response = client.post("/api/config", json={"futures_max_capital_allocated": 0})
        assert response.status_code == 400
        response = client.post("/api/config", json={"futures_max_concurrent_positions": -1})
        assert response.status_code == 400


def test_update_config_sets_futures_risk_per_trade_pct():
    with _client() as client:
        response = client.post("/api/config", json={"futures_risk_per_trade_pct": 0.02})
        assert response.status_code == 200
        assert response.json()["futures_risk_per_trade_pct"] == 0.02


def test_update_config_rejects_out_of_range_risk_per_trade_pct():
    with _client() as client:
        response = client.post("/api/config", json={"futures_risk_per_trade_pct": 0})
        assert response.status_code == 400
        response = client.post("/api/config", json={"futures_risk_per_trade_pct": 1.5})
        assert response.status_code == 400
