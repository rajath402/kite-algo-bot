def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def test_dashboard_page_renders():
    with _client() as client:
        response = client.get("/")
        assert response.status_code == 200
        assert "kite-algo-bot" in response.text
        assert "ema_crossover" in response.text  # from available_strategies


def test_get_status_returns_defaults():
    with _client() as client:
        response = client.get("/api/status")
        assert response.status_code == 200
        body = response.json()
        assert body["trading_mode"] == "paper"
        assert body["instrument_mode"] == "equity_intraday"
        assert body["circuit_breaker_tripped"] is False
        assert body["tradingsymbol"] == "RELIANCE"
        assert body["exchange"] == "NSE"
        assert body["lot_size"] == 1


def test_update_config_changes_tradingsymbol_exchange_and_lot_size():
    with _client() as client:
        response = client.post(
            "/api/config",
            json={
                "instrument_mode": "index_options",
                "tradingsymbol": "NIFTY25JUL24800CE",
                "exchange": "NFO",
                "lot_size": 75,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["tradingsymbol"] == "NIFTY25JUL24800CE"
        assert body["exchange"] == "NFO"
        assert body["lot_size"] == 75


def test_update_config_rejects_blank_tradingsymbol():
    with _client() as client:
        response = client.post("/api/config", json={"tradingsymbol": "   "})
        assert response.status_code == 400


def test_update_config_rejects_non_positive_lot_size():
    with _client() as client:
        response = client.post("/api/config", json={"lot_size": 0})
        assert response.status_code == 400


def test_update_config_rejects_exchange_invalid_for_instrument_mode():
    with _client() as client:
        # default instrument_mode is equity_intraday — NFO is an F&O exchange, not valid here
        response = client.post("/api/config", json={"exchange": "NFO"})
        assert response.status_code == 400
        assert "exchange" in response.json()["detail"]


def test_update_config_rejects_switching_to_futures_without_a_valid_exchange():
    with _client() as client:
        # exchange stays the default NSE — invalid once instrument_mode becomes futures
        response = client.post("/api/config", json={"instrument_mode": "futures"})
        assert response.status_code == 400


def test_update_config_rejects_lot_size_one_for_futures():
    with _client() as client:
        response = client.post(
            "/api/config",
            json={"instrument_mode": "futures", "exchange": "NFO", "lot_size": 1},
        )
        assert response.status_code == 400
        assert "lot_size" in response.json()["detail"]


def test_update_config_rejects_lot_size_other_than_one_for_equity():
    with _client() as client:
        response = client.post("/api/config", json={"lot_size": 75})
        assert response.status_code == 400


def test_update_config_accepts_consistent_futures_combo():
    with _client() as client:
        response = client.post(
            "/api/config",
            json={
                "instrument_mode": "futures",
                "exchange": "NFO",
                "tradingsymbol": "RELIANCE25JULFUT",
                "lot_size": 250,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["instrument_mode"] == "futures"
        assert body["exchange"] == "NFO"
        assert body["lot_size"] == 250


def test_update_config_unrelated_field_is_not_blocked_by_instrument_fields():
    """A request that doesn't touch instrument_mode/exchange/lot_size at all
    must never be rejected because of them — even if some other legacy state
    were inconsistent, this update isn't the one that created or needs to
    fix it."""
    with _client() as client:
        response = client.post("/api/config", json={"daily_loss_limit": 2000})
        assert response.status_code == 200
        assert response.json()["daily_loss_limit"] == 2000


def test_update_config_changes_active_strategy():
    with _client() as client:
        response = client.post("/api/config", json={"active_strategy": "orb"})
        assert response.status_code == 200
        assert response.json()["active_strategy"] == "orb"

        status = client.get("/api/status").json()
        assert status["active_strategy"] == "orb"


def test_update_config_rejects_unknown_strategy():
    with _client() as client:
        response = client.post("/api/config", json={"active_strategy": "not_a_real_strategy"})
        assert response.status_code == 400


def test_update_config_rejects_non_positive_risk_values():
    with _client() as client:
        response = client.post("/api/config", json={"max_capital_allocated": -100})
        assert response.status_code == 400


def test_switch_to_live_mode_via_config():
    with _client() as client:
        response = client.post("/api/config", json={"trading_mode": "live"})
        assert response.status_code == 200
        assert response.json()["trading_mode"] == "live"


def test_positions_and_pnl_are_empty_initially():
    with _client() as client:
        positions = client.get("/api/positions").json()
        assert positions == {"open": [], "closed": []}

        pnl = client.get("/api/pnl").json()
        assert pnl["realized_today"] == 0
        assert pnl["unrealized"] == 0
        assert pnl["open_position_count"] == 0


def test_circuit_breaker_reset_endpoint():
    with _client() as client:
        with_db = client.get("/api/status").json()
        assert with_db["circuit_breaker_tripped"] is False

        response = client.post("/api/circuit-breaker/reset")
        assert response.status_code == 200
        assert response.json()["circuit_breaker_tripped"] is False


def test_websocket_pushes_a_snapshot():
    with _client() as client:
        with client.websocket_connect("/ws") as websocket:
            message = websocket.receive_json()
            assert "status" in message
            assert "positions" in message
            assert "pnl" in message
            assert "runner" in message
            assert message["status"]["trading_mode"] == "paper"


def test_reconciliation_reset_endpoint():
    with _client() as client:
        from app.persistence import db as db_module

        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
            config.reconciliation_halted = True
            session.add(config)
            session.commit()

        status = client.get("/api/status").json()
        assert status["reconciliation_halted"] is True

        response = client.post("/api/reconciliation/reset")
        assert response.status_code == 200
        assert response.json()["reconciliation_halted"] is False

        status = client.get("/api/status").json()
        assert status["reconciliation_halted"] is False


def test_runner_health_endpoint_returns_safe_default_shape():
    with _client() as client:
        response = client.get("/api/runner-health")
        assert response.status_code == 200
        body = response.json()
        assert "state" in body
        assert "connected" in body
        assert "last_tick_at" in body
        assert "last_error" in body


def test_update_config_changes_bar_timeframe_minutes():
    with _client() as client:
        response = client.post("/api/config", json={"bar_timeframe_minutes": 15})
        assert response.status_code == 200
        assert response.json()["bar_timeframe_minutes"] == 15


def test_update_config_rejects_non_positive_bar_timeframe():
    with _client() as client:
        response = client.post("/api/config", json={"bar_timeframe_minutes": 0})
        assert response.status_code == 400


def test_positions_reflect_engine_activity():
    from datetime import datetime, timedelta

    from app.engine import TradingEngine
    from app.ingestion.candles import Tick
    from app.persistence import db as db_module
    from app.strategy.ema_crossover import EMACrossoverStrategy

    db_module.init_db()
    engine = TradingEngine(
        instrument_token=111,
        tradingsymbol="TESTSTOCK",
        exchange="NSE",
        timeframe=timedelta(minutes=1),
        strategies={"ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)},
    )
    today_9_15 = datetime.combine(datetime.utcnow().date(), datetime.min.time()) + timedelta(hours=9, minutes=15)
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]
    for i, price in enumerate(closes):
        engine.on_tick(Tick(111, price, today_9_15 + timedelta(minutes=i), volume_traded=1000 * (i + 1)))
    engine.on_tick(Tick(111, 90, today_9_15 + timedelta(minutes=len(closes)), volume_traded=1000))

    with _client() as client:
        positions = client.get("/api/positions").json()
        assert len(positions["closed"]) >= 1

        pnl = client.get("/api/pnl").json()
        expected_realized = sum(p["net_pnl"] for p in positions["closed"])
        assert pnl["realized_today"] == expected_realized
