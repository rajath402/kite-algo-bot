from datetime import datetime, timedelta


def _config(**overrides):
    from app.persistence.models import RuntimeConfig

    defaults = dict(
        max_capital_allocated=100_000,
        max_capital_per_trade=10_000,
        max_concurrent_positions=2,
        circuit_breaker_tripped=False,
        reconciliation_halted=False,
    )
    defaults.update(overrides)
    return RuntimeConfig(**defaults)


def test_risk_pool_scope_is_none_by_default_for_every_mode():
    from app.config import InstrumentMode
    from app.engine import risk_pool_scope

    config = _config()
    assert risk_pool_scope(config, InstrumentMode.EQUITY_INTRADAY) is None
    assert risk_pool_scope(config, InstrumentMode.FUTURES) is None
    assert risk_pool_scope(config, InstrumentMode.INDEX_OPTIONS) is None


def test_risk_pool_scope_isolates_once_either_override_field_is_set():
    from app.config import InstrumentMode
    from app.engine import risk_pool_scope

    futures_capital_only = _config(futures_max_capital_allocated=20_000)
    assert risk_pool_scope(futures_capital_only, InstrumentMode.FUTURES) == InstrumentMode.FUTURES

    options_positions_only = _config(options_max_concurrent_positions=1)
    assert risk_pool_scope(options_positions_only, InstrumentMode.INDEX_OPTIONS) == InstrumentMode.INDEX_OPTIONS

    # Equity never isolates -- no equity_max_* fields exist, it's always the shared default pool.
    equity_like_overrides = _config(futures_max_capital_allocated=20_000)
    assert risk_pool_scope(equity_like_overrides, InstrumentMode.EQUITY_INTRADAY) is None


def test_to_risk_limits_falls_back_to_global_pool_when_scope_is_none():
    from app.engine import _to_risk_limits

    config = _config(futures_max_capital_allocated=20_000, futures_max_concurrent_positions=1)
    limits = _to_risk_limits(config, scope=None)

    assert limits.max_capital_allocated == 100_000
    assert limits.max_concurrent_positions == 2


def test_to_risk_limits_uses_the_mode_override_when_isolated():
    from app.config import InstrumentMode
    from app.engine import _to_risk_limits

    config = _config(futures_max_capital_allocated=20_000, futures_max_concurrent_positions=1)
    limits = _to_risk_limits(config, scope=InstrumentMode.FUTURES)

    assert limits.max_capital_allocated == 20_000
    assert limits.max_concurrent_positions == 1
    assert limits.max_capital_per_trade == config.max_capital_per_trade  # unaffected, no per-mode override exists for it


def test_to_risk_limits_partial_override_falls_back_per_field_to_the_global_value():
    from app.config import InstrumentMode
    from app.engine import _to_risk_limits

    config = _config(options_max_capital_allocated=15_000)  # positions override left unset
    limits = _to_risk_limits(config, scope=InstrumentMode.INDEX_OPTIONS)

    assert limits.max_capital_allocated == 15_000
    assert limits.max_concurrent_positions == config.max_concurrent_positions


def test_all_open_positions_info_is_unfiltered_when_scope_is_none():
    from app.persistence import db as db_module
    from app.persistence.models import OrderIntent, Position

    db_module.init_db()
    with db_module.get_session() as session:
        from app.config import InstrumentMode, TradingMode
        from app.engine import all_open_positions_info

        for intent_id, mode, symbol, exchange in (
            ("i1", InstrumentMode.EQUITY_INTRADAY, "RELIANCE", "NSE"),
            ("i2", InstrumentMode.FUTURES, "NIFTYFUT", "NFO"),
        ):
            session.add(
                OrderIntent(
                    id=intent_id, strategy_name="s", instrument_mode=mode, tradingsymbol=symbol, exchange=exchange,
                    transaction_type="BUY", quantity=1, order_type="MARKET", product="MIS", mode=TradingMode.PAPER,
                    status="CONFIRMED",
                )
            )
        session.commit()

        session.add(
            Position(
                opening_intent_id="i1", strategy_name="s", instrument_mode=InstrumentMode.EQUITY_INTRADAY,
                tradingsymbol="RELIANCE", exchange="NSE", direction="LONG", quantity=1, mode="paper",
                entry_price=100.0, status="OPEN",
            )
        )
        session.add(
            Position(
                opening_intent_id="i2", strategy_name="s", instrument_mode=InstrumentMode.FUTURES,
                tradingsymbol="NIFTYFUT", exchange="NFO", direction="LONG", quantity=50, mode="paper",
                entry_price=200.0, status="OPEN",
            )
        )
        session.commit()

        assert len(all_open_positions_info(session, scope=None)) == 2
        assert len(all_open_positions_info(session, scope=InstrumentMode.FUTURES)) == 1
        assert len(all_open_positions_info(session, scope=InstrumentMode.EQUITY_INTRADAY)) == 1
        assert len(all_open_positions_info(session, scope=InstrumentMode.INDEX_OPTIONS)) == 0


def _tick(token, price, minute):
    from app.ingestion.candles import Tick

    return Tick(instrument_token=token, last_price=price, timestamp=datetime(2026, 7, 31, 9, 15) + timedelta(minutes=minute), volume_traded=1000)


def test_resolve_risk_per_trade_pct_is_none_by_default_for_every_mode():
    from app.config import InstrumentMode
    from app.engine import resolve_risk_per_trade_pct

    config = _config()
    assert resolve_risk_per_trade_pct(config, InstrumentMode.EQUITY_INTRADAY) is None
    assert resolve_risk_per_trade_pct(config, InstrumentMode.FUTURES) is None
    assert resolve_risk_per_trade_pct(config, InstrumentMode.INDEX_OPTIONS) is None


def test_resolve_risk_per_trade_pct_uses_the_per_mode_override_when_set():
    from app.config import InstrumentMode
    from app.engine import resolve_risk_per_trade_pct

    config = _config(futures_risk_per_trade_pct=0.02, options_risk_per_trade_pct=0.01, risk_per_trade_pct=0.01)
    assert resolve_risk_per_trade_pct(config, InstrumentMode.FUTURES) == 0.02
    assert resolve_risk_per_trade_pct(config, InstrumentMode.INDEX_OPTIONS) == 0.01
    assert resolve_risk_per_trade_pct(config, InstrumentMode.EQUITY_INTRADAY) == 0.01  # equity's own override, not isolated-pool-only


def test_resolve_risk_per_trade_pct_equity_defaults_to_none_until_configured():
    from app.config import InstrumentMode
    from app.engine import resolve_risk_per_trade_pct

    config = _config()  # risk_per_trade_pct left unset
    assert resolve_risk_per_trade_pct(config, InstrumentMode.EQUITY_INTRADAY) is None


def test_engine_tags_opened_positions_with_its_own_instrument_mode_not_the_global_config_field():
    """Regression test for the bug found while building risk-pool isolation:
    OrderRequest.instrument_mode used to come from the single global
    config.instrument_mode field, which has no relationship to which module
    (equity / Futures / Options) actually built a given engine — a
    Futures-flavored TradingEngine could tag its own Position as
    equity_intraday if the user never separately flipped the legacy
    selector, silently picking the wrong CostModel charge-rate preset."""
    from app.config import InstrumentMode
    from app.engine import TradingEngine
    from app.persistence import db as db_module
    from app.persistence.models import Position
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from sqlmodel import select

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        assert config.instrument_mode == InstrumentMode.EQUITY_INTRADAY  # the global field stays at its default

    token = 999
    engine = TradingEngine(
        instrument_token=token,
        tradingsymbol="NIFTYFUT",
        exchange="NFO",
        timeframe=timedelta(minutes=1),
        strategies={"futures_orb": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=1)},
        lot_size=50,
        strategies_always_eligible=True,
        instrument_mode=InstrumentMode.FUTURES,  # what app/runner.py's _make_engine now passes for an NFO/BFO engine
    )
    closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120]
    for i, price in enumerate(closes):
        engine.on_tick(_tick(token, price, i))

    with db_module.get_session() as session:
        positions = session.exec(select(Position).where(Position.tradingsymbol == "NIFTYFUT")).all()

    assert len(positions) >= 1
    assert all(p.instrument_mode == InstrumentMode.FUTURES for p in positions)
