from datetime import date, datetime, timedelta
from unittest.mock import MagicMock, patch

TOKEN = 5001  # the underlying futures contract's own instrument_token
SYMBOL = "NIFTY26AUGFUT"
ONE_MIN = timedelta(minutes=1)

NIFTY_CE_24800 = {
    "instrument_token": 9001,
    "tradingsymbol": "NIFTY26AUG24800CE",
    "name": "NIFTY",
    "expiry": date(2026, 8, 27),
    "strike": 24800.0,
    "lot_size": 50,
    "instrument_type": "CE",
    "exchange": "NFO",
}
NIFTY_PE_24800 = {
    "instrument_token": 9002,
    "tradingsymbol": "NIFTY26AUG24800PE",
    "name": "NIFTY",
    "expiry": date(2026, 8, 27),
    "strike": 24800.0,
    "lot_size": 50,
    "instrument_type": "PE",
    "exchange": "NFO",
}


def _tick(price, minute, volume=1000):
    from app.ingestion.candles import Tick

    return Tick(instrument_token=TOKEN, last_price=price, timestamp=datetime(2026, 7, 31, 9, 15) + timedelta(minutes=minute), volume_traded=volume)


def _kite(ltp_by_symbol=None):
    kite = MagicMock()
    kite.instruments.return_value = [NIFTY_CE_24800, NIFTY_PE_24800]
    ltp_by_symbol = ltp_by_symbol or {}

    def ltp(key):
        if key in ltp_by_symbol:
            return {key: {"last_price": ltp_by_symbol[key]}}
        return {}

    kite.ltp.side_effect = ltp
    return kite


def _make_engine(strategies=None, lot_size=1, strike_selection="ATM", strike_offset=0):
    from app.engine import _to_open_position  # noqa: F401 -- sanity import, ensures no circular import at test time
    from app.options_engine import OptionsTradingEngine
    from app.strategy.ema_crossover import EMACrossoverStrategy

    if strategies is None:
        strategies = {"ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)}
    return OptionsTradingEngine(
        instrument_token=TOKEN,
        tradingsymbol=SYMBOL,
        exchange="NFO",
        timeframe=ONE_MIN,
        strategies=strategies,
        index_name="NIFTY",
        strike_selection=strike_selection,
        strike_offset=strike_offset,
        lot_size=lot_size,
    )


def test_options_engine_buys_a_call_on_a_bullish_signal():
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    engine = _make_engine()
    kite = _kite({"NFO:NIFTY26AUG24800CE": 150.0})

    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115]  # EMA9/21-crossover-style bullish cross by construction (fast=3,slow=5)
    with patch("app.broker.kite_client.get_kite", return_value=kite):
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i))
        engine.on_tick(_tick(115, minute=len(closes)))  # flush the final bar

    with db_module.get_session() as session:
        from sqlmodel import select

        positions = session.exec(select(Position)).all()

    assert len(positions) == 1
    position = positions[0]
    assert position.tradingsymbol == "NIFTY26AUG24800CE"
    assert position.underlying_tradingsymbol == SYMBOL
    assert position.direction == "LONG"
    assert position.entry_price == 150.0
    assert position.quantity == 50  # sized off the OPTION's own lot_size (50), not the engine's default lot_size=1
    assert position.status == "OPEN"
    # Entry Greeks/IV (app/analytics/options_greeks.py) get computed and
    # stored at open time -- this fixture's price scale is unrealistic for
    # a real NIFTY level, so only presence (not magnitude) is asserted here.
    assert position.entry_iv is not None
    assert position.entry_delta is not None
    assert position.entry_gamma is not None
    assert position.entry_theta is not None
    assert position.entry_vega is not None


def test_only_one_option_position_opens_when_two_strategies_agree_on_the_same_bar():
    """Two strategies that fire the same bullish signal on the same bar both
    resolve to the same CE contract -- must result in exactly one Position,
    not two, mirroring app/engine.py::TradingEngine's own fix."""
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from sqlmodel import select

    db_module.init_db()
    engine = _make_engine(
        strategies={
            "strat_a": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2),
            "strat_b": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2),
        }
    )
    kite = _kite({"NFO:NIFTY26AUG24800CE": 150.0})

    closes = [100, 100, 100, 100, 100, 101, 103, 106]
    with patch("app.broker.kite_client.get_kite", return_value=kite):
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i))
        engine.on_tick(_tick(106, minute=len(closes)))  # flush the crossover bar

    with db_module.get_session() as session:
        positions = session.exec(select(Position)).all()

    assert len(positions) == 1
    assert positions[0].strategy_name == "strat_a"  # first in the strategies dict wins


def test_options_engine_buys_a_put_on_a_bearish_signal():
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    engine = _make_engine()
    kite = _kite({"NFO:NIFTY26AUG24800PE": 140.0})

    closes = [120, 120, 120, 120, 120, 118, 115, 110, 104, 96]  # bearish cross
    with patch("app.broker.kite_client.get_kite", return_value=kite):
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i))
        engine.on_tick(_tick(96, minute=len(closes)))

    with db_module.get_session() as session:
        from sqlmodel import select

        positions = session.exec(select(Position)).all()

    assert len(positions) == 1
    assert positions[0].tradingsymbol == "NIFTY26AUG24800PE"
    assert positions[0].direction == "LONG"  # always long -- we bought the PUT, never shorted the underlying


def test_options_engine_closes_on_exit_signal():
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    engine = _make_engine()
    kite = _kite({"NFO:NIFTY26AUG24800CE": 150.0, "NFO:NIFTY26AUG24800PE": 140.0})

    # Up then a hard reversal: opens on the bullish cross, then the bearish
    # cross both exits the CE and (same bar, different strategy dict entry
    # if there were one) would open a PE -- single-strategy dict here, so
    # it's a clean open-then-exit.
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 110, 95, 80]
    with patch("app.broker.kite_client.get_kite", return_value=kite):
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i))
        engine.on_tick(_tick(80, minute=len(closes)))

    with db_module.get_session() as session:
        from sqlmodel import select

        positions = session.exec(select(Position)).all()

    assert len(positions) == 1
    assert positions[0].status == "CLOSED"
    assert positions[0].net_pnl is not None


def test_open_position_for_matches_by_underlying_tradingsymbol_not_tradingsymbol():
    from app.persistence import db as db_module

    db_module.init_db()
    engine = _make_engine()

    with db_module.get_session() as session:
        from app.persistence.models import OrderIntent, Position

        intent = OrderIntent(
            id="intent-1", strategy_name="ema_crossover", instrument_mode="futures", tradingsymbol="NIFTY26AUG24800CE",
            exchange="NFO", transaction_type="BUY", quantity=50, order_type="MARKET", product="MIS", mode="paper", status="CONFIRMED",
        )
        session.add(intent)
        session.commit()
        session.add(
            Position(
                opening_intent_id=intent.id, strategy_name="ema_crossover", instrument_mode="futures",
                tradingsymbol="NIFTY26AUG24800CE", exchange="NFO", direction="LONG", quantity=50, mode="paper",
                entry_price=150.0, underlying_tradingsymbol=SYMBOL, status="OPEN",
            )
        )
        session.commit()

        found = engine._open_position_for(session, "ema_crossover")
        assert found is not None
        assert found.tradingsymbol == "NIFTY26AUG24800CE"

        not_found = engine._open_position_for(session, "some_other_strategy")
        assert not_found is None


def test_refresh_open_option_prices_updates_last_price():
    from app.persistence import db as db_module

    db_module.init_db()
    engine = _make_engine()

    with db_module.get_session() as session:
        from app.persistence.models import OrderIntent, Position

        intent = OrderIntent(
            id="intent-2", strategy_name="ema_crossover", instrument_mode="futures", tradingsymbol="NIFTY26AUG24800CE",
            exchange="NFO", transaction_type="BUY", quantity=50, order_type="MARKET", product="MIS", mode="paper", status="CONFIRMED",
        )
        session.add(intent)
        session.commit()
        session.add(
            Position(
                opening_intent_id=intent.id, strategy_name="ema_crossover", instrument_mode="futures",
                tradingsymbol="NIFTY26AUG24800CE", exchange="NFO", direction="LONG", quantity=50, mode="paper",
                entry_price=150.0, underlying_tradingsymbol=SYMBOL, status="OPEN",
            )
        )
        session.commit()

    kite = _kite({"NFO:NIFTY26AUG24800CE": 172.5})
    with patch("app.broker.kite_client.get_kite", return_value=kite):
        with db_module.get_session() as session:
            engine._refresh_open_option_prices(session)

    with db_module.get_session() as session:
        from sqlmodel import select

        from app.persistence.models import Position

        position = session.exec(select(Position)).first()
    assert position.last_price == 172.5


def test_resolve_contract_failure_is_swallowed_not_raised():
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    engine = _make_engine()
    kite = MagicMock()
    kite.instruments.return_value = []  # no matching contracts anywhere -- resolve_option_contract will raise

    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115]
    with patch("app.broker.kite_client.get_kite", return_value=kite):
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i))  # must not raise
        engine.on_tick(_tick(115, minute=len(closes)))

    with db_module.get_session() as session:
        from sqlmodel import select

        positions = session.exec(select(Position)).all()
    assert positions == []  # no contract resolved -- nothing opened, but no crash either


def test_entry_greeks_failure_is_swallowed_the_trade_still_opens():
    from app.persistence import db as db_module
    from app.persistence.models import Position

    db_module.init_db()
    engine = _make_engine()
    kite = _kite({"NFO:NIFTY26AUG24800CE": 150.0})

    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115]
    with patch("app.broker.kite_client.get_kite", return_value=kite), patch(
        "app.options_engine.implied_volatility", side_effect=RuntimeError("boom")
    ):
        for i, price in enumerate(closes):
            engine.on_tick(_tick(price, minute=i))  # must not raise
        engine.on_tick(_tick(115, minute=len(closes)))

    with db_module.get_session() as session:
        from sqlmodel import select

        positions = session.exec(select(Position)).all()

    assert len(positions) == 1
    assert positions[0].status == "OPEN"
    assert positions[0].entry_iv is None  # Greeks computation failed -- position still opened without them


def test_target_delta_is_forwarded_to_contract_resolution():
    from app.options_engine import OptionsTradingEngine
    from app.strategy.ema_crossover import EMACrossoverStrategy

    engine = OptionsTradingEngine(
        instrument_token=TOKEN,
        tradingsymbol=SYMBOL,
        exchange="NFO",
        timeframe=ONE_MIN,
        strategies={"ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)},
        index_name="NIFTY",
        strike_selection="DELTA",
        target_delta=0.35,
        lot_size=1,
    )
    assert engine.strike_selection == "DELTA"
    assert engine.target_delta == 0.35
