from datetime import datetime
from unittest.mock import MagicMock, patch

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


def _open_position(session, mode="paper", quantity=10, last_price=105.0):
    from app.persistence.models import Position

    intent_id = _dummy_intent_id(session)
    position = Position(
        opening_intent_id=intent_id,
        strategy_name="ema_crossover",
        instrument_mode="equity_intraday",
        tradingsymbol=SYMBOL,
        exchange="NSE",
        direction="LONG",
        quantity=quantity,
        mode=mode,
        entry_price=100.0,
        entry_time=datetime(2026, 7, 31, 9, 30),
        last_price=last_price,
        status="OPEN",
    )
    session.add(position)
    session.commit()
    return position


def test_squareoff_closes_paper_positions_with_no_kite_calls():
    from app.persistence import db as db_module
    from app.scheduling.squareoff import run_auto_squareoff

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, mode="paper")

    result = run_auto_squareoff()

    assert result == {"closed": 1, "already_flat": 0, "attempted": 1}
    with db_module.get_session() as session:
        from app.persistence.models import EventLog, Position
        from sqlmodel import select

        positions = session.exec(select(Position)).all()
        events = session.exec(select(EventLog).where(EventLog.event_type == "AUTO_SQUAREOFF")).all()
    assert positions[0].status == "CLOSED"
    assert positions[0].exit_price == 105.0
    assert len(events) == 1


def test_squareoff_noop_when_nothing_open():
    from app.persistence import db as db_module
    from app.scheduling.squareoff import run_auto_squareoff

    db_module.init_db()
    result = run_auto_squareoff()

    assert result == {"closed": 0, "already_flat": 0, "attempted": 0}


def _authenticate_and_patch_live_kite():
    """Matches tests/test_order_executor.py's live-mode pattern: authenticate
    first (so get_kite() doesn't raise AuthError), then patch kite_client's
    KiteConnect and reset_client() so the real get_kite() singleton returns
    our mock — patching get_kite directly wouldn't affect order_executor.py's
    own already-bound module-level import of it."""
    from app.broker import kite_client

    with patch("app.broker.auth.KiteConnect") as mock_auth_kite_cls:
        mock_auth_kite = MagicMock()
        mock_auth_kite.generate_session.return_value = {"access_token": "tok"}
        mock_auth_kite_cls.return_value = mock_auth_kite

        from app.broker import auth as auth_module

        auth_module.exchange_request_token("req-token")

    kite_patch = patch("app.broker.kite_client.KiteConnect")
    mock_kite_cls = kite_patch.start()
    mock_kite = MagicMock()
    mock_kite.VARIETY_REGULAR = "regular"
    mock_kite_cls.return_value = mock_kite
    kite_client.reset_client()
    return mock_kite, kite_patch


def test_squareoff_clamps_to_broker_quantity_in_live_mode():
    from app.persistence import db as db_module
    from app.scheduling.squareoff import run_auto_squareoff

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, mode="live", quantity=10)

    mock_kite, kite_patch = _authenticate_and_patch_live_kite()
    try:
        mock_kite.positions.return_value = {"net": [{"tradingsymbol": SYMBOL, "exchange": "NSE", "quantity": 6}]}
        mock_kite.place_order.return_value = "kite-order-1"

        result = run_auto_squareoff()
    finally:
        kite_patch.stop()

    assert result["closed"] == 1
    # the order actually sent to the broker is clamped to what it holds (6),
    # even though the local Position row still records the original 10 —
    # close_position() doesn't rewrite quantity, only exit/pnl fields
    assert mock_kite.place_order.call_args.kwargs["quantity"] == 6


def test_squareoff_marks_closed_without_ordering_when_broker_already_flat():
    from app.persistence import db as db_module
    from app.scheduling.squareoff import run_auto_squareoff

    db_module.init_db()
    with db_module.get_session() as session:
        _open_position(session, mode="live", quantity=10)

    mock_kite, kite_patch = _authenticate_and_patch_live_kite()
    try:
        mock_kite.positions.return_value = {"net": []}

        result = run_auto_squareoff()
    finally:
        kite_patch.stop()

    assert result == {"closed": 0, "already_flat": 1, "attempted": 1}
    mock_kite.place_order.assert_not_called()
    with db_module.get_session() as session:
        from app.persistence.models import EventLog, Position
        from sqlmodel import select

        position = session.exec(select(Position)).first()
        events = session.exec(
            select(EventLog).where(EventLog.event_type == "SQUAREOFF_ALREADY_FLAT_AT_BROKER")
        ).all()
    assert position.status == "CLOSED"
    assert len(events) == 1
