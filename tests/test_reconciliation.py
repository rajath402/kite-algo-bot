from unittest.mock import MagicMock

SYMBOL = "RELIANCE"


def _dummy_intent_id(session):
    import uuid

    from app.persistence.models import OrderIntent

    intent = OrderIntent(
        id=uuid.uuid4().hex,
        strategy_name="test",
        instrument_mode="equity_intraday",
        tradingsymbol=SYMBOL,
        exchange="NSE",
        transaction_type="BUY",
        quantity=1,
        order_type="MARKET",
        product="MIS",
        mode="paper",
        status="CONFIRMED",
    )
    session.add(intent)
    session.commit()
    return intent.id


def _open_position(session, tradingsymbol=SYMBOL, exchange="NSE", quantity=10):
    from app.persistence.models import Position

    intent_id = _dummy_intent_id(session)
    position = Position(
        opening_intent_id=intent_id,
        strategy_name="ema_crossover",
        instrument_mode="equity_intraday",
        tradingsymbol=tradingsymbol,
        exchange=exchange,
        direction="LONG",
        quantity=quantity,
        mode="live",
        entry_price=100.0,
        status="OPEN",
    )
    session.add(position)
    session.commit()
    return position


def _broker_position(tradingsymbol=SYMBOL, exchange="NSE", quantity=10):
    return {"tradingsymbol": tradingsymbol, "exchange": exchange, "quantity": quantity}


def test_check_reconciliation_no_mismatch_when_local_and_broker_agree():
    from app.execution.reconciliation import check_reconciliation
    from app.persistence import db as db_module

    db_module.init_db()
    kite = MagicMock()
    kite.positions.return_value = {"net": [_broker_position(quantity=10)]}

    with db_module.get_session() as session:
        _open_position(session, quantity=10)
        result = check_reconciliation(session, kite)

    assert result.mismatches == []
    assert result.skipped is False


def test_check_reconciliation_detects_local_position_not_at_broker():
    from app.execution.reconciliation import check_reconciliation
    from app.persistence import db as db_module

    db_module.init_db()
    kite = MagicMock()
    kite.positions.return_value = {"net": []}

    with db_module.get_session() as session:
        _open_position(session, quantity=10)
        result = check_reconciliation(session, kite)

    assert len(result.mismatches) == 1
    assert result.mismatches[0].kind == "LOCAL_POSITION_NOT_AT_BROKER"


def test_check_reconciliation_detects_broker_position_not_local():
    from app.execution.reconciliation import check_reconciliation
    from app.persistence import db as db_module

    db_module.init_db()
    kite = MagicMock()
    kite.positions.return_value = {"net": [_broker_position(tradingsymbol="INFY", quantity=5)]}

    with db_module.get_session() as session:
        result = check_reconciliation(session, kite)

    assert len(result.mismatches) == 1
    assert result.mismatches[0].kind == "BROKER_POSITION_NOT_LOCAL"


def test_check_reconciliation_detects_quantity_mismatch():
    from app.execution.reconciliation import check_reconciliation
    from app.persistence import db as db_module

    db_module.init_db()
    kite = MagicMock()
    kite.positions.return_value = {"net": [_broker_position(quantity=7)]}

    with db_module.get_session() as session:
        _open_position(session, quantity=10)
        result = check_reconciliation(session, kite)

    assert len(result.mismatches) == 1
    assert result.mismatches[0].kind == "QUANTITY_MISMATCH"


def test_check_reconciliation_fails_closed_when_broker_call_raises():
    from app.execution.reconciliation import check_reconciliation
    from app.persistence import db as db_module

    db_module.init_db()
    kite = MagicMock()
    kite.positions.side_effect = TimeoutError("network blip")

    with db_module.get_session() as session:
        result = check_reconciliation(session, kite)

    assert len(result.mismatches) == 1
    assert result.mismatches[0].kind == "RECONCILIATION_CHECK_FAILED"


def test_resolve_pending_intents_confirms_matching_and_fails_unmatched():
    from app.execution.reconciliation import resolve_pending_intents
    from app.persistence import db as db_module
    from app.persistence.models import OrderIntent
    from sqlmodel import select

    db_module.init_db()
    kite = MagicMock()
    kite.orders.return_value = [{"tag": "found-id", "order_id": "kite-1"}]

    with db_module.get_session() as session:
        session.add(
            OrderIntent(
                id="found-id",
                strategy_name="ema_crossover",
                instrument_mode="equity_intraday",
                tradingsymbol=SYMBOL,
                exchange="NSE",
                transaction_type="BUY",
                quantity=1,
                order_type="MARKET",
                product="MIS",
                mode="live",
                status="PENDING",
            )
        )
        session.add(
            OrderIntent(
                id="missing-id",
                strategy_name="ema_crossover",
                instrument_mode="equity_intraday",
                tradingsymbol=SYMBOL,
                exchange="NSE",
                transaction_type="BUY",
                quantity=1,
                order_type="MARKET",
                product="MIS",
                mode="live",
                status="PENDING",
            )
        )
        session.commit()

        resolved_count = resolve_pending_intents(session, kite)

    assert resolved_count == 2
    with db_module.get_session() as session:
        found = session.get(OrderIntent, "found-id")
        missing = session.get(OrderIntent, "missing-id")
    assert found.status == "CONFIRMED"
    assert found.kite_order_id == "kite-1"
    assert missing.status == "FAILED"


def test_run_startup_reconciliation_skips_in_paper_mode_with_zero_kite_calls():
    from app.execution.reconciliation import run_startup_reconciliation
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        assert config.trading_mode.value == "paper"
        result = run_startup_reconciliation(session, config)

    assert result.skipped is True
    assert config.reconciliation_halted is False


def test_run_startup_reconciliation_halts_on_mismatch_in_live_mode(monkeypatch):
    from unittest.mock import patch

    from app.execution import reconciliation as reconciliation_module
    from app.persistence import db as db_module
    from app.persistence.models import EventLog
    from sqlmodel import select

    db_module.init_db()
    kite = MagicMock()
    kite.positions.return_value = {"net": []}
    kite.orders.return_value = []

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.trading_mode = "live"
        session.add(config)
        session.commit()

        _open_position(session, quantity=10)

        with patch("app.broker.kite_client.get_kite", return_value=kite):
            result = reconciliation_module.run_startup_reconciliation(session, config)

    assert len(result.mismatches) == 1

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        events = session.exec(select(EventLog).where(EventLog.event_type == "RECONCILIATION_HALT")).all()
    assert config.reconciliation_halted is True
    assert len(events) == 1
