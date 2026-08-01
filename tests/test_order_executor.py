from datetime import datetime
from unittest.mock import MagicMock, patch


def _session():
    from app.persistence import db as db_module

    db_module.init_db()
    return db_module.get_session()


def _request(**overrides):
    from app.config import InstrumentMode
    from app.execution.order_executor import OrderRequest

    defaults = dict(
        strategy_name="ema_crossover",
        instrument_mode=InstrumentMode.EQUITY_INTRADAY,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        transaction_type="BUY",
        quantity=10,
        product="MIS",
    )
    defaults.update(overrides)
    return OrderRequest(**defaults)


def test_paper_open_position_confirms_immediately_and_creates_position():
    from app.config import TradingMode
    from app.execution.order_executor import OrderExecutor
    from app.persistence.models import OrderIntent

    executor = OrderExecutor()
    with _session() as session:
        position = executor.open_position(
            session,
            _request(),
            mode=TradingMode.PAPER,
            fill_price=100.0,
            fill_time=datetime(2026, 7, 31, 9, 30),
            stop_loss=95.0,
            target=110.0,
        )

        assert position is not None
        assert position.status == "OPEN"
        assert position.direction == "LONG"
        assert position.entry_price == 100.0

        intent = session.get(OrderIntent, position.opening_intent_id)
        assert intent.status == "CONFIRMED"
        assert intent.kite_order_id is None


def test_paper_close_position_computes_net_pnl():
    from app.config import TradingMode
    from app.execution.order_executor import OrderExecutor
    from paper_trading.cost_model import CostModel

    executor = OrderExecutor()
    with _session() as session:
        position = executor.open_position(
            session,
            _request(),
            mode=TradingMode.PAPER,
            fill_price=100.0,
            fill_time=datetime(2026, 7, 31, 9, 30),
        )

        closed = executor.close_position(
            session,
            position,
            _request(transaction_type="SELL"),
            mode=TradingMode.PAPER,
            exit_price=110.0,
            exit_time=datetime(2026, 7, 31, 10, 0),
        )

        expected_charges = CostModel().compute(buy_value=1000.0, sell_value=1100.0)
        assert closed.status == "CLOSED"
        assert closed.gross_pnl == 100.0
        assert closed.net_pnl == closed.gross_pnl - expected_charges.total


def test_live_open_position_success_creates_order_and_confirms_intent():
    from app.broker import kite_client
    from app.config import TradingMode
    from app.execution.order_executor import OrderExecutor
    from app.persistence.models import Order, OrderIntent

    with patch("app.broker.kite_client.KiteConnect") as mock_kite_cls:
        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.place_order.return_value = "kite-order-123"
        mock_kite_cls.return_value = mock_kite

        from app.broker import auth as auth_module

        with patch("app.broker.auth.KiteConnect") as mock_auth_kite_cls:
            mock_auth_kite = MagicMock()
            mock_auth_kite.generate_session.return_value = {"access_token": "tok"}
            mock_auth_kite_cls.return_value = mock_auth_kite
            auth_module.exchange_request_token("req-token")

        kite_client.reset_client()

        executor = OrderExecutor()
        with _session() as session:
            position = executor.open_position(
                session,
                _request(),
                mode=TradingMode.LIVE,
                fill_price=100.0,
                fill_time=datetime(2026, 7, 31, 9, 30),
            )

            assert position is not None
            intent = session.get(OrderIntent, position.opening_intent_id)
            assert intent.status == "CONFIRMED"
            assert intent.kite_order_id == "kite-order-123"

            import sqlmodel

            orders = session.exec(sqlmodel.select(Order)).all()
            assert len(orders) == 1
            assert orders[0].kite_order_id == "kite-order-123"


def test_live_open_position_ambiguous_failure_reconciles_as_confirmed_when_order_found():
    from app.broker import auth as auth_module
    from app.broker import kite_client
    from app.config import TradingMode
    from app.execution.order_executor import OrderExecutor
    from app.persistence.models import EventLog, OrderIntent

    captured = {}

    def fake_place_order(**kwargs):
        captured["tag"] = kwargs["tag"]
        raise TimeoutError("network timeout — unknown if order reached the exchange")

    def fake_orders():
        return [{"tag": captured["tag"], "order_id": "recovered-999"}]

    with patch("app.broker.auth.KiteConnect") as mock_auth_kite_cls:
        mock_auth_kite = MagicMock()
        mock_auth_kite.generate_session.return_value = {"access_token": "tok"}
        mock_auth_kite_cls.return_value = mock_auth_kite
        auth_module.exchange_request_token("req-token")

    with patch("app.broker.kite_client.KiteConnect") as mock_kite_cls:
        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.place_order.side_effect = fake_place_order
        mock_kite.orders.side_effect = fake_orders
        mock_kite_cls.return_value = mock_kite
        kite_client.reset_client()

        executor = OrderExecutor()
        with _session() as session:
            position = executor.open_position(
                session,
                _request(),
                mode=TradingMode.LIVE,
                fill_price=100.0,
                fill_time=datetime(2026, 7, 31, 9, 30),
            )

            assert position is not None  # the order DID go through, just ambiguously
            intent = session.get(OrderIntent, position.opening_intent_id)
            assert intent.status == "CONFIRMED"
            assert intent.kite_order_id == "recovered-999"

            import sqlmodel

            events = session.exec(sqlmodel.select(EventLog)).all()
            assert any(e.event_type == "ORDER_RECONCILIATION" for e in events)


def test_live_open_position_failure_with_no_matching_order_does_not_create_position():
    from app.broker import auth as auth_module
    from app.broker import kite_client
    from app.config import TradingMode
    from app.execution.order_executor import OrderExecutor
    from app.persistence.models import OrderIntent, Position

    with patch("app.broker.auth.KiteConnect") as mock_auth_kite_cls:
        mock_auth_kite = MagicMock()
        mock_auth_kite.generate_session.return_value = {"access_token": "tok"}
        mock_auth_kite_cls.return_value = mock_auth_kite
        auth_module.exchange_request_token("req-token")

    with patch("app.broker.kite_client.KiteConnect") as mock_kite_cls:
        mock_kite = MagicMock()
        mock_kite.VARIETY_REGULAR = "regular"
        mock_kite.place_order.side_effect = TimeoutError("network timeout")
        mock_kite.orders.return_value = []  # nothing matches -> genuinely failed
        mock_kite_cls.return_value = mock_kite
        kite_client.reset_client()

        executor = OrderExecutor()
        with _session() as session:
            position = executor.open_position(
                session,
                _request(),
                mode=TradingMode.LIVE,
                fill_price=100.0,
                fill_time=datetime(2026, 7, 31, 9, 30),
            )

            assert position is None

            import sqlmodel

            all_intents = session.exec(sqlmodel.select(OrderIntent)).all()
            assert len(all_intents) == 1
            assert all_intents[0].status == "FAILED"

            all_positions = session.exec(sqlmodel.select(Position)).all()
            assert len(all_positions) == 0


def test_live_close_position_failure_leaves_position_open():
    from app.broker import auth as auth_module
    from app.broker import kite_client
    from app.config import TradingMode
    from app.execution.order_executor import OrderExecutor

    with patch("app.broker.auth.KiteConnect") as mock_auth_kite_cls:
        mock_auth_kite = MagicMock()
        mock_auth_kite.generate_session.return_value = {"access_token": "tok"}
        mock_auth_kite_cls.return_value = mock_auth_kite
        auth_module.exchange_request_token("req-token")

    executor = OrderExecutor()
    with _session() as session:
        # open in paper mode first so we have a position to try (and fail) to close live
        position = executor.open_position(
            session,
            _request(),
            mode=TradingMode.PAPER,
            fill_price=100.0,
            fill_time=datetime(2026, 7, 31, 9, 30),
        )

        with patch("app.broker.kite_client.KiteConnect") as mock_kite_cls:
            mock_kite = MagicMock()
            mock_kite.VARIETY_REGULAR = "regular"
            mock_kite.place_order.side_effect = TimeoutError("network timeout")
            mock_kite.orders.return_value = []
            mock_kite_cls.return_value = mock_kite
            kite_client.reset_client()

            result = executor.close_position(
                session,
                position,
                _request(transaction_type="SELL"),
                mode=TradingMode.LIVE,
                exit_price=110.0,
                exit_time=datetime(2026, 7, 31, 10, 0),
            )

        assert result is None
        session.refresh(position)
        assert position.status == "OPEN"


def test_find_orders_by_tag_returns_matching_orders():
    from app.execution.order_executor import find_orders_by_tag

    kite = MagicMock()
    kite.orders.return_value = [
        {"tag": "abc", "order_id": "1"},
        {"tag": "xyz", "order_id": "2"},
        {"tag": "abc", "order_id": "3"},
    ]

    matches = find_orders_by_tag(kite, "abc")

    assert [m["order_id"] for m in matches] == ["1", "3"]


def test_find_orders_by_tag_swallows_exceptions():
    from app.execution.order_executor import find_orders_by_tag

    kite = MagicMock()
    kite.orders.side_effect = TimeoutError("network timeout")

    assert find_orders_by_tag(kite, "abc") == []
