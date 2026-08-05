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


def test_update_config_changes_stale_loss_exit_settings():
    with _client() as client:
        response = client.post("/api/config", json={"stale_loss_exit_enabled": False, "stale_loss_minutes": 10})
        assert response.status_code == 200
        body = response.json()
        assert body["stale_loss_exit_enabled"] is False
        assert body["stale_loss_minutes"] == 10


def test_update_config_rejects_non_positive_stale_loss_minutes():
    with _client() as client:
        response = client.post("/api/config", json={"stale_loss_minutes": 0})
        assert response.status_code == 400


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


def test_open_positions_include_estimated_close_cost_and_net_pnl():
    import pytest

    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, tradingsymbol="RELIANCE", quantity=10, last_price=105.0)  # entry 100, gross +50 unrealized

    with _client() as client:
        position = client.get("/api/positions").json()["open"][0]

    assert position["unrealized_pnl"] == 50.0  # gross, unaffected by this change
    assert position["estimated_close_cost"] > 0  # brokerage/STT/etc. estimated on a hypothetical exit at last_price
    assert position["estimated_net_pnl_if_closed"] == pytest.approx(position["unrealized_pnl"] - position["estimated_close_cost"])
    assert position["estimated_net_pnl_if_closed"] < position["unrealized_pnl"]  # costs always reduce it


def test_estimated_close_fields_are_none_without_a_last_price():
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, tradingsymbol="RELIANCE", quantity=10, last_price=None)

    with _client() as client:
        position = client.get("/api/positions").json()["open"][0]

    assert position["unrealized_pnl"] is None
    assert position["estimated_close_cost"] is None
    assert position["estimated_net_pnl_if_closed"] is None


def _open_position(session, tradingsymbol="RELIANCE", exchange="NSE", quantity=10, last_price=105.0):
    import uuid

    from app.persistence.models import OrderIntent, Position

    intent = OrderIntent(
        id=uuid.uuid4().hex,
        strategy_name="ema_crossover",
        instrument_mode="equity_intraday",
        tradingsymbol=tradingsymbol,
        exchange=exchange,
        transaction_type="BUY",
        quantity=quantity,
        order_type="MARKET",
        product="MIS",
        mode="paper",
        status="CONFIRMED",
    )
    session.add(intent)
    session.commit()

    position = Position(
        opening_intent_id=intent.id,
        strategy_name="ema_crossover",
        instrument_mode="equity_intraday",
        tradingsymbol=tradingsymbol,
        exchange=exchange,
        direction="LONG",
        quantity=quantity,
        mode="paper",
        entry_price=100.0,
        last_price=last_price,
        status="OPEN",
    )
    session.add(position)
    session.commit()
    session.refresh(position)
    return position


def test_pnl_reports_overall_capital_utilization():
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, tradingsymbol="RELIANCE", quantity=10)  # entry_price=100 -> 1_000 deployed

    with _client() as client:
        pnl = client.get("/api/pnl").json()

    util = pnl["capital_utilization"]
    assert util["total_deployed"] == 1_000.0
    assert util["max_capital_allocated"] == 50_000  # Settings default seeded by init_db
    assert util["utilization_pct"] == 1_000.0 / 50_000
    assert util["deployed_by_instrument_mode"]["equity_intraday"] == 1_000.0
    assert util["deployed_by_instrument_mode"]["futures"] == 0.0
    # No isolated per-mode pool configured -- nothing extra reported for futures/options.
    assert "futures_pool_utilization_pct" not in util


def test_pnl_reports_isolated_futures_pool_utilization_once_configured():
    from sqlmodel import select

    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.futures_max_capital_allocated = 20_000
        session.add(config)
        session.commit()
        _open_position(session, tradingsymbol="NIFTYFUT", exchange="NFO", quantity=50)  # entry_price=100 -> 5_000 deployed
        position = session.exec(select(Position)).first()
        position.instrument_mode = "futures"
        session.add(position)
        session.commit()

    with _client() as client:
        pnl = client.get("/api/pnl").json()

    util = pnl["capital_utilization"]
    assert util["futures_pool_max_capital_allocated"] == 20_000
    assert util["futures_pool_utilization_pct"] == 5_000.0 / 20_000


def test_close_position_closes_a_single_open_position():
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        position = _open_position(session)
        position_id = position.id

    with _client() as client:
        response = client.post(f"/api/positions/{position_id}/close")
        assert response.status_code == 200
        body = response.json()
        assert body["outcome"] == "closed"
        assert body["position"]["status"] == "CLOSED"
        assert body["position"]["exit_price"] == 105.0

    with db_module.get_session() as session:
        from app.persistence.models import EventLog
        from sqlmodel import select

        events = session.exec(select(EventLog).where(EventLog.event_type == "MANUAL_POSITION_CLOSE")).all()
    assert len(events) == 1


def test_close_position_rejects_unknown_id():
    from app.persistence import db as db_module

    db_module.init_db()
    with _client() as client:
        response = client.post("/api/positions/999999/close")
        assert response.status_code == 404


def test_close_position_rejects_an_already_closed_position():
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        position = _open_position(session)
        position.status = "CLOSED"
        session.add(position)
        session.commit()
        position_id = position.id

    with _client() as client:
        response = client.post(f"/api/positions/{position_id}/close")
        assert response.status_code == 400


def test_close_all_positions_closes_every_open_position_and_requests_a_selection_cycle():
    from unittest.mock import patch

    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, tradingsymbol="RELIANCE")
        _open_position(session, tradingsymbol="TCS")

    with _client() as client:
        with (
            patch("app.runner.request_immediate_selection_cycle") as mock_request,
            patch("app.runner.request_immediate_futures_cycle") as mock_futures_request,
            patch("app.runner.request_immediate_options_cycle") as mock_options_request,
        ):
            response = client.post("/api/positions/close-all")
        assert response.status_code == 200
        body = response.json()
        assert body == {"closed": 2, "already_flat": 0, "failed": 0, "attempted": 2}
        mock_request.assert_called_once()
        mock_futures_request.assert_called_once()
        mock_options_request.assert_called_once()

    with db_module.get_session() as session:
        from app.persistence.models import EventLog, Position
        from sqlmodel import select

        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
        events = session.exec(select(EventLog).where(EventLog.event_type == "MANUAL_CLOSE_ALL_POSITIONS")).all()
    assert open_positions == []
    assert len(events) == 1


def test_close_all_positions_is_a_noop_when_nothing_is_open():
    from unittest.mock import patch

    from app.persistence import db as db_module

    db_module.init_db()
    with _client() as client:
        with (
            patch("app.runner.request_immediate_selection_cycle") as mock_request,
            patch("app.runner.request_immediate_futures_cycle") as mock_futures_request,
            patch("app.runner.request_immediate_options_cycle") as mock_options_request,
        ):
            response = client.post("/api/positions/close-all")
        assert response.status_code == 200
        assert response.json() == {"closed": 0, "already_flat": 0, "failed": 0, "attempted": 0}
        mock_request.assert_called_once()  # still requested — harmless no-op if auto-select is off
        mock_futures_request.assert_called_once()
        mock_options_request.assert_called_once()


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


def test_get_positions_reports_effective_holding_cap_minutes():
    """/api/dashboard.html's Lifecycle column relies on this to know when a
    position is approaching a forced holding-period exit -- see
    app/execution/holding_period_exit.py, which this reuses verbatim."""
    from app.persistence import db as db_module
    from app.persistence.models import OrderIntent, Position

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, tradingsymbol="RELIANCE")  # equity_intraday -- no default holding cap

        intent = OrderIntent(
            id="intent-opt-holding-cap", strategy_name="options_orb", instrument_mode="index_options",
            tradingsymbol="NIFTY26AUG24800CE", exchange="NFO", transaction_type="BUY", quantity=50,
            order_type="MARKET", product="MIS", mode="paper", status="CONFIRMED",
        )
        session.add(intent)
        session.commit()
        session.add(
            Position(
                opening_intent_id=intent.id, strategy_name="options_orb", instrument_mode="index_options",
                tradingsymbol="NIFTY26AUG24800CE", exchange="NFO", direction="LONG", quantity=50, mode="paper",
                entry_price=150.0, status="OPEN",
            )
        )
        session.commit()

    with _client() as client:
        body = client.get("/api/positions").json()

    by_symbol = {p["tradingsymbol"]: p for p in body["open"]}
    assert by_symbol["RELIANCE"]["effective_holding_cap_minutes"] is None
    assert by_symbol["NIFTY26AUG24800CE"]["effective_holding_cap_minutes"] == 180  # InstrumentProfile's options default


def test_get_strategy_stop_loss_config_reports_every_registered_strategy():
    with _client() as client:
        body = client.get("/api/strategies/stop-loss").json()

    # A strategy with no trailing config configures none -- reported as "fixed".
    assert body["ema_crossover"] == {"module": "equity", "kind": "fixed"}

    # The Supertrend family self-defaults to kind="supertrend" using its own period/multiplier.
    assert body["supertrend"]["module"] == "equity"
    assert body["supertrend"]["kind"] == "supertrend"
    assert body["supertrend"]["supertrend_period"] == 10
    assert body["supertrend"]["supertrend_multiplier"] == 3.0

    assert body["futures_orb"]["module"] == "futures"
    assert body["options_trend_following"]["module"] == "options"
    assert body["options_trend_following"]["kind"] == "supertrend"
