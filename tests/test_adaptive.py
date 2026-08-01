from datetime import datetime, timedelta

TOKEN = 222
SYMBOL = "SHADOWSTOCK"
ONE_MIN = timedelta(minutes=1)


def _snapshot(price=100.0):
    from app.ingestion.candles import Candle
    from app.strategy.base import MarketSnapshot

    candle = Candle(
        instrument_token=TOKEN,
        timeframe=ONE_MIN,
        start_time=datetime(2026, 7, 31, 9, 15),
        end_time=datetime(2026, 7, 31, 9, 16),
        open=price,
        high=price,
        low=price,
        close=price,
        volume=1000,
    )
    return MarketSnapshot(TOKEN, SYMBOL, ONE_MIN, [candle], {})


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


def _scripted_strategy(signals):
    from app.strategy.base import Strategy

    class ScriptedStrategy(Strategy):
        name = "scripted"

        def __init__(self):
            self._signals = list(signals)

        @property
        def required_indicators(self):
            return set()

        def on_bar(self, snapshot, position):
            return self._signals.pop(0)

    return ScriptedStrategy()


# -- ShadowTracker -----------------------------------------------------------


def test_shadow_tracker_buy_then_exit_produces_one_shadow_position():
    from app.adaptive.shadow import ShadowTracker
    from app.persistence import db as db_module
    from app.persistence.models import OrderIntent, Position, ShadowPosition
    from app.strategy.base import Signal, SignalAction
    from sqlmodel import select

    db_module.init_db()
    tracker = ShadowTracker()
    strategy = _scripted_strategy(
        [
            Signal(SignalAction.BUY, quantity=10, stop_loss=90, target=120),
            Signal(SignalAction.EXIT),
        ]
    )

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        tracker.run_bar(session, "scripted", strategy, _snapshot(100.0), config, "NSE", 1, 100.0, datetime(2026, 7, 31, 9, 16))
        tracker.run_bar(session, "scripted", strategy, _snapshot(110.0), config, "NSE", 1, 110.0, datetime(2026, 7, 31, 9, 17))

    with db_module.get_session() as session:
        shadow_rows = session.exec(select(ShadowPosition)).all()
        real_positions = session.exec(select(Position)).all()
        intents = session.exec(select(OrderIntent)).all()

    assert len(shadow_rows) == 1
    assert shadow_rows[0].status == "CLOSED"
    assert shadow_rows[0].strategy_name == "scripted"
    assert shadow_rows[0].direction == "LONG"
    assert shadow_rows[0].net_pnl is not None
    assert real_positions == []
    assert intents == []  # shadow trades never touch the idempotency ledger


def test_shadow_tracker_sizes_by_capital_and_lot_size():
    from app.adaptive.shadow import ShadowTracker
    from app.persistence import db as db_module
    from app.persistence.models import ShadowPosition
    from app.strategy.base import Signal, SignalAction
    from sqlmodel import select

    db_module.init_db()
    tracker = ShadowTracker()
    strategy = _scripted_strategy([Signal(SignalAction.BUY, quantity=1000)])

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.max_capital_per_trade = 1000  # at price 100 -> 10 shares before lot rounding
        session.add(config)
        session.commit()
        tracker.run_bar(session, "scripted", strategy, _snapshot(100.0), config, "NSE", 4, 100.0, datetime(2026, 7, 31, 9, 16))

    with db_module.get_session() as session:
        rows = session.exec(select(ShadowPosition)).all()

    assert len(rows) == 1
    assert rows[0].quantity == 8  # 10 shares rounded down to a multiple of lot_size=4


def test_shadow_tracker_reconciles_active_strategy_by_force_closing():
    from app.adaptive.shadow import ShadowTracker
    from app.persistence import db as db_module
    from app.persistence.models import ShadowPosition
    from app.strategy.base import Signal, SignalAction
    from sqlmodel import select

    db_module.init_db()
    tracker = ShadowTracker()
    strategy = _scripted_strategy([Signal(SignalAction.BUY, quantity=5)])

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        tracker.run_bar(session, "scripted", strategy, _snapshot(100.0), config, "NSE", 1, 100.0, datetime(2026, 7, 31, 9, 16))
        # first observation just records the baseline, no force-close yet
        tracker.reconcile_active_strategy(session, SYMBOL, "ema_crossover", config.instrument_mode, 105.0, datetime(2026, 7, 31, 9, 17))

    with db_module.get_session() as session:
        rows = session.exec(select(ShadowPosition)).all()
    assert rows[0].status == "OPEN"

    with db_module.get_session() as session:
        # active strategy flips to "scripted" -> its open shadow position must be force-closed
        tracker.reconcile_active_strategy(session, SYMBOL, "scripted", "equity_intraday", 105.0, datetime(2026, 7, 31, 9, 18))

    with db_module.get_session() as session:
        rows = session.exec(select(ShadowPosition)).all()
    assert len(rows) == 1
    assert rows[0].status == "CLOSED"


# -- scoring.py ----------------------------------------------------------


def test_score_card_from_trades_matches_hand_computed_values():
    from app.adaptive.scoring import score_card_from_trades
    from datetime import date

    trades = [(date(2026, 7, 1), 10.0), (date(2026, 7, 1), 10.0), (date(2026, 7, 2), 20.0)]

    card = score_card_from_trades("ema_crossover", trades, max_capital_per_trade=10_000)

    assert card.trade_count == 3
    assert card.distinct_trading_days == 2
    assert card.eligible is False  # well below the 20-day/50-trade floor
    assert card.mean_daily_pnl == 20.0  # (20 + 20) / 2 days
    assert card.stdev_daily_pnl == 0.0  # both days net exactly +20
    assert card.max_drawdown == 0.0
    assert card.score == 20.0  # (20 / (0 + 1)) - (0 / 10000)


def test_score_card_from_trades_empty_is_ineligible_with_negative_infinity_score():
    from app.adaptive.scoring import score_card_from_trades

    card = score_card_from_trades("ema_crossover", [], max_capital_per_trade=10_000)

    assert card.trade_count == 0
    assert card.eligible is False
    assert card.score == float("-inf")


def test_score_card_ineligible_below_floor():
    from app.adaptive.scoring import compute_score_card
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        card = compute_score_card(session, "ema_crossover", config)

    assert card.eligible is False
    assert card.trade_count == 0


def test_score_card_hand_computed_flat_series():
    from app.adaptive.scoring import compute_score_card
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from datetime import date

    db_module.init_db()
    today = date(2026, 7, 31)

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.max_capital_per_trade = 10_000
        session.add(config)
        session.commit()
        intent_id = _dummy_intent_id(session)

        # 25 distinct days, 2 trades/day = 50 trades, net +10 per trade, no drawdown
        for day_offset in range(25):
            trade_date = today - timedelta(days=day_offset)
            for _ in range(2):
                session.add(
                    Position(
                        opening_intent_id=intent_id,
                        strategy_name="ema_crossover",
                        instrument_mode="equity_intraday",
                        tradingsymbol=SYMBOL,
                        exchange="NSE",
                        direction="LONG",
                        quantity=1,
                        mode="paper",
                        entry_price=100.0,
                        entry_time=datetime.combine(trade_date, datetime.min.time()),
                        exit_price=110.0,
                        exit_time=datetime.combine(trade_date, datetime.min.time()),
                        status="CLOSED",
                        gross_pnl=10.0,
                        costs=0.0,
                        net_pnl=10.0,
                    )
                )
        session.commit()

        card = compute_score_card(session, "ema_crossover", config, as_of=today)

    assert card.trade_count == 50
    assert card.distinct_trading_days == 25
    assert card.eligible is True
    assert card.mean_daily_pnl == 20.0  # 2 trades * 10 net each, per day
    assert card.stdev_daily_pnl == 0.0  # perfectly flat series
    assert card.max_drawdown == 0.0  # monotonically increasing equity curve
    assert card.score == 20.0  # (20 / (0 + 1)) - (0 / 10000)


def test_score_card_excludes_trades_outside_90_day_window():
    from app.adaptive.scoring import compute_score_card
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from datetime import date

    db_module.init_db()
    today = date(2026, 7, 31)
    too_old = today - timedelta(days=91)

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        intent_id = _dummy_intent_id(session)
        session.add(
            Position(
                opening_intent_id=intent_id,
                strategy_name="ema_crossover",
                instrument_mode="equity_intraday",
                tradingsymbol=SYMBOL,
                exchange="NSE",
                direction="LONG",
                quantity=1,
                mode="paper",
                entry_price=100.0,
                entry_time=datetime.combine(too_old, datetime.min.time()),
                exit_price=110.0,
                exit_time=datetime.combine(too_old, datetime.min.time()),
                status="CLOSED",
                gross_pnl=10.0,
                costs=0.0,
                net_pnl=10.0,
            )
        )
        session.commit()

        card = compute_score_card(session, "ema_crossover", config, as_of=today)

    assert card.trade_count == 0  # outside the 90-day window, excluded entirely


# -- selector.py -----------------------------------------------------------


def test_run_daily_selection_is_noop_when_adaptive_mode_off():
    from app.adaptive.selector import run_daily_selection
    from app.persistence import db as db_module

    db_module.init_db()
    result = run_daily_selection()
    assert result == {"switched": False, "reason": "adaptive_mode is off"}


def test_run_daily_selection_is_noop_when_no_strategy_eligible():
    from app.adaptive.selector import run_daily_selection
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.adaptive_mode = True
        session.add(config)
        session.commit()

    result = run_daily_selection()
    assert result["switched"] is False
    assert result["reason"] == "no strategy eligible yet"


def test_run_daily_selection_switches_to_best_eligible_strategy_and_logs():
    from app.adaptive.selector import run_daily_selection
    from app.persistence import db as db_module
    from app.persistence.models import EventLog, Position
    from datetime import date
    from sqlmodel import select

    db_module.init_db()
    today = date(2026, 7, 31)

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.adaptive_mode = True
        config.active_strategy = "ema_crossover"  # currently active, but never traded -> ineligible
        session.add(config)
        session.commit()
        intent_id = _dummy_intent_id(session)

        # "orb" clears the eligibility floor with a clean profitable record
        for day_offset in range(25):
            trade_date = today - timedelta(days=day_offset)
            for _ in range(2):
                session.add(
                    Position(
                        opening_intent_id=intent_id,
                        strategy_name="orb",
                        instrument_mode="equity_intraday",
                        tradingsymbol=SYMBOL,
                        exchange="NSE",
                        direction="LONG",
                        quantity=1,
                        mode="paper",
                        entry_price=100.0,
                        entry_time=datetime.combine(trade_date, datetime.min.time()),
                        exit_price=110.0,
                        exit_time=datetime.combine(trade_date, datetime.min.time()),
                        status="CLOSED",
                        gross_pnl=10.0,
                        costs=0.0,
                        net_pnl=10.0,
                    )
                )
        session.commit()

    result = run_daily_selection(as_of=today)

    assert result["switched"] is True
    assert result["old_strategy"] == "ema_crossover"
    assert result["new_strategy"] == "orb"

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        events = session.exec(select(EventLog).where(EventLog.event_type == "ADAPTIVE_STRATEGY_SWITCH")).all()
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()

    assert config.active_strategy == "orb"
    assert len(events) == 1
    assert open_positions == []  # this test never opened a real position for either strategy


def test_run_daily_selection_never_closes_an_open_position_on_switch():
    from app.adaptive.selector import run_daily_selection
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from datetime import date
    from sqlmodel import select

    db_module.init_db()
    today = date(2026, 7, 31)

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.adaptive_mode = True
        config.active_strategy = "ema_crossover"
        session.add(config)
        session.commit()
        intent_id = _dummy_intent_id(session)

        # ema_crossover has an open real position that must survive any switch
        open_position = Position(
            opening_intent_id=intent_id,
            strategy_name="ema_crossover",
            instrument_mode="equity_intraday",
            tradingsymbol=SYMBOL,
            exchange="NSE",
            direction="LONG",
            quantity=5,
            mode="paper",
            entry_price=100.0,
            status="OPEN",
        )
        session.add(open_position)

        for day_offset in range(25):
            trade_date = today - timedelta(days=day_offset)
            for _ in range(2):
                session.add(
                    Position(
                        opening_intent_id=intent_id,
                        strategy_name="orb",
                        instrument_mode="equity_intraday",
                        tradingsymbol=SYMBOL,
                        exchange="NSE",
                        direction="LONG",
                        quantity=1,
                        mode="paper",
                        entry_price=100.0,
                        entry_time=datetime.combine(trade_date, datetime.min.time()),
                        exit_price=110.0,
                        exit_time=datetime.combine(trade_date, datetime.min.time()),
                        status="CLOSED",
                        gross_pnl=10.0,
                        costs=0.0,
                        net_pnl=10.0,
                    )
                )
        session.commit()

    result = run_daily_selection(as_of=today)
    assert result["switched"] is True

    with db_module.get_session() as session:
        still_open = session.exec(
            select(Position).where(Position.strategy_name == "ema_crossover", Position.status == "OPEN")
        ).all()
    assert len(still_open) == 1  # untouched by the switch


# -- engine-level regression --------------------------------------------


def _tick(price, minute, volume):
    from app.ingestion.candles import Tick

    return Tick(instrument_token=TOKEN, last_price=price, timestamp=datetime(2026, 7, 31, 9, 15) + timedelta(minutes=minute), volume_traded=volume)


def test_engine_writes_no_shadow_positions_when_adaptive_mode_is_off():
    from app.engine import TradingEngine
    from app.persistence import db as db_module
    from app.persistence.models import ShadowPosition
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from app.strategy.orb import OpeningRangeBreakoutStrategy
    from sqlmodel import select

    db_module.init_db()  # adaptive_mode defaults to False
    engine = TradingEngine(
        instrument_token=TOKEN,
        tradingsymbol=SYMBOL,
        exchange="NSE",
        timeframe=ONE_MIN,
        strategies={
            "ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2),
            "orb": OpeningRangeBreakoutStrategy(),
        },
    )
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, i, 1000 * (i + 1)))
    engine.on_tick(_tick(90, len(closes), 1000))

    with db_module.get_session() as session:
        shadow_rows = session.exec(select(ShadowPosition)).all()
    assert shadow_rows == []


def test_engine_writes_shadow_positions_only_for_non_active_strategy_when_adaptive_mode_is_on():
    from app.engine import TradingEngine
    from app.persistence import db as db_module
    from app.persistence.models import ShadowPosition
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from app.strategy.orb import OpeningRangeBreakoutStrategy
    from sqlmodel import select

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.adaptive_mode = True
        config.active_strategy = "ema_crossover"
        session.add(config)
        session.commit()

    engine = TradingEngine(
        instrument_token=TOKEN,
        tradingsymbol=SYMBOL,
        exchange="NSE",
        timeframe=ONE_MIN,
        strategies={
            "ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2),
            "orb": OpeningRangeBreakoutStrategy(),
        },
    )
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(price, i, 1000 * (i + 1)))
    engine.on_tick(_tick(90, len(closes), 1000))

    with db_module.get_session() as session:
        shadow_rows = session.exec(select(ShadowPosition)).all()

    assert all(row.strategy_name == "orb" for row in shadow_rows)
    assert not any(row.strategy_name == "ema_crossover" for row in shadow_rows)
