import time
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest


class _FakeEngine:
    def __init__(self, token):
        self.instrument_token = token
        self.ticks = []

    def on_tick(self, tick):
        self.ticks.append(tick)


class _FakeIngestor:
    def __init__(self):
        self.subscribed = []
        self.unsubscribed = []

    def subscribe(self, tokens):
        self.subscribed.extend(tokens)

    def unsubscribe(self, tokens):
        self.unsubscribed.extend(tokens)


def test_dispatch_routes_tick_to_the_correct_engine_and_ignores_unknown_tokens():
    from app.ingestion.candles import Tick
    from app.runner import EnginePool

    pool = EnginePool(_FakeIngestor(), risk_gate=object())
    engine_a = _FakeEngine(111)
    engine_b = _FakeEngine(222)
    pool.add_engine(engine_a)
    pool.add_engine(engine_b)

    tick_a = Tick(instrument_token=111, last_price=100, timestamp=datetime(2026, 7, 31, 9, 15))
    tick_unknown = Tick(instrument_token=999, last_price=1, timestamp=datetime(2026, 7, 31, 9, 15))

    pool.dispatch(tick_a)
    pool.dispatch(tick_unknown)  # must not raise

    assert engine_a.ticks == [tick_a]
    assert engine_b.ticks == []


def test_add_engine_subscribes_and_remove_engine_unsubscribes():
    from app.runner import EnginePool

    ingestor = _FakeIngestor()
    pool = EnginePool(ingestor, risk_gate=object())
    engine = _FakeEngine(111)

    pool.add_engine(engine)
    assert ingestor.subscribed == [111]
    assert 111 in pool.engines

    pool.remove_engine(111)
    assert ingestor.unsubscribed == [111]
    assert 111 not in pool.engines


def test_shared_risk_gate_caps_total_approvals_across_multiple_engines_combined():
    """The direct regression test for the SEBI-rate-limit bug found in
    research: each TradingEngine defaults to its own private RiskGate/
    TokenBucket, so N per-instrument engines each getting their own would
    allow N x 10 orders/sec in aggregate. EnginePool must wire ONE shared
    instance instead."""
    from app.execution.risk_manager import RiskGate, RiskLimits, TokenBucket
    from app.strategy.base import Signal, SignalAction

    shared_gate = RiskGate(rate_limiter=TokenBucket(capacity=10, refill_per_second=0.0))
    limits = RiskLimits(
        max_capital_allocated=10_000_000,
        max_capital_per_trade=10_000_000,
        max_concurrent_positions=1000,
        circuit_breaker_tripped=False,
    )

    approvals = 0
    for _ in range(3):  # simulating 3 engines sharing the same gate
        for _ in range(10):
            decision = shared_gate.evaluate(
                Signal(SignalAction.BUY, quantity=1), price=100, limits=limits, open_positions=[]
            )
            if decision.approved:
                approvals += 1

    assert approvals == 10  # capped at the bucket's capacity, not 30


@pytest.mark.asyncio
async def test_build_pipeline_wires_one_shared_risk_gate_across_auto_select_engines():
    import app.runner as runner_module
    from app.broker import auth as auth_module
    from app.broker import kite_client
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument
    from tests.test_ticker import FakeKiteTicker

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.auto_select_enabled = True
        session.add(config)
        session.add(
            ActiveInstrument(
                instrument_token=111, tradingsymbol="RELIANCE", exchange="NSE", promoted_by_strategy="ema_crossover"
            )
        )
        session.add(
            ActiveInstrument(
                instrument_token=222, tradingsymbol="TCS", exchange="NSE", promoted_by_strategy="ema_crossover"
            )
        )
        session.commit()

    with patch("app.broker.auth.KiteConnect") as mock_auth_kite_cls:
        mock_auth_kite = MagicMock()
        mock_auth_kite.generate_session.return_value = {"access_token": "tok"}
        mock_auth_kite_cls.return_value = mock_auth_kite
        auth_module.exchange_request_token("req-token")

    kite_patch = patch("app.broker.kite_client.KiteConnect")
    mock_kite_cls = kite_patch.start()
    mock_kite = MagicMock()
    mock_kite.historical_data.return_value = []
    mock_kite_cls.return_value = mock_kite
    kite_client.reset_client()

    try:
        pool = await runner_module._build_pipeline(ticker_cls=FakeKiteTicker)
    finally:
        kite_patch.stop()

    assert set(pool.engines.keys()) == {111, 222}
    assert pool.engines[111].risk_gate is pool.risk_gate
    assert pool.engines[222].risk_gate is pool.risk_gate


@pytest.mark.asyncio
async def test_build_pipeline_recovers_open_position_with_no_active_instrument_row():
    """Restart-recovery hard invariant: never trust ActiveInstrument alone —
    an OPEN Position (broker-reconciled ground truth) must always get an
    engine, even if its ActiveInstrument breadcrumb is missing."""
    import app.runner as runner_module
    from app.broker import auth as auth_module
    from app.broker import kite_client
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument
    from tests.test_circuit_breaker import _open_position
    from tests.test_ticker import FakeKiteTicker

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.auto_select_enabled = True
        session.add(config)
        session.commit()
        _open_position(session, "RELIANCE", entry_price=100, quantity=5, last_price=100)

    with patch("app.broker.auth.KiteConnect") as mock_auth_kite_cls:
        mock_auth_kite = MagicMock()
        mock_auth_kite.generate_session.return_value = {"access_token": "tok"}
        mock_auth_kite_cls.return_value = mock_auth_kite
        auth_module.exchange_request_token("req-token")

    kite_patch = patch("app.broker.kite_client.KiteConnect")
    mock_kite_cls = kite_patch.start()
    mock_kite = MagicMock()
    mock_kite.ltp.return_value = {"NSE:RELIANCE": {"instrument_token": 111}}
    mock_kite.historical_data.return_value = []
    mock_kite_cls.return_value = mock_kite
    kite_client.reset_client()

    try:
        pool = await runner_module._build_pipeline(ticker_cls=FakeKiteTicker)
    finally:
        kite_patch.stop()

    assert 111 in pool.engines
    with db_module.get_session() as session:
        assert session.get(ActiveInstrument, 111) is not None  # backfilled for next cycle's screening


def test_apply_selection_decision_promotes_and_acts_immediately_without_waiting_for_a_tick():
    from app.execution.risk_manager import RiskGate
    from app.runner import EnginePool, _apply_selection_decision
    from app.selection.selector import PromotionCandidate, SelectionDecision

    pool = EnginePool(_FakeIngestor(), RiskGate())
    candidate = PromotionCandidate(
        instrument_token=111,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        strategy_name="ema_crossover",
        candles=[],
        avg_volume=1_000_000,
        atr_pct=2.0,
    )
    decision = SelectionDecision(promote=[candidate], demote=[])

    with patch("app.engine.TradingEngine.on_bar_close") as mock_on_bar_close:
        _apply_selection_decision(pool, decision, lot_size=1, bar_timeframe_minutes=5)

    assert 111 in pool.engines
    assert pool.ingestor.subscribed == [111]
    mock_on_bar_close.assert_called_once()  # acts immediately, doesn't wait for a live tick


def test_apply_selection_decision_demotes_by_removing_the_engine():
    from app.runner import EnginePool, _apply_selection_decision
    from app.selection.selector import SelectionDecision

    pool = EnginePool(_FakeIngestor(), risk_gate=object())
    pool.add_engine(_FakeEngine(111))

    decision = SelectionDecision(promote=[], demote=[111])
    _apply_selection_decision(pool, decision, lot_size=1, bar_timeframe_minutes=5)

    assert 111 not in pool.engines
    assert pool.ingestor.unsubscribed == [111]


# --- _periodic_selection_poll / _run_selection_cycle -----------------------


def _reset_selection_poll_state():
    import app.runner as runner_module

    runner_module._last_selection_run_monotonic = None
    runner_module._selection_cycle_in_progress = False


@pytest.mark.asyncio
async def test_periodic_selection_poll_is_a_noop_when_auto_select_disabled():
    import app.runner as runner_module
    from app.persistence import db as db_module

    db_module.init_db()  # auto_select_enabled defaults to False
    _reset_selection_poll_state()

    with patch("app.runner._run_selection_cycle") as mock_cycle:
        await runner_module._periodic_selection_poll(pool=object())

    mock_cycle.assert_not_called()


@pytest.mark.asyncio
async def test_periodic_selection_poll_skips_if_the_screening_interval_has_not_elapsed():
    import app.runner as runner_module
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.auto_select_enabled = True
        config.screening_interval_seconds = 999999  # effectively "not yet"
        session.add(config)
        session.commit()

    _reset_selection_poll_state()
    runner_module._last_selection_run_monotonic = time.monotonic()

    with patch("app.runner._run_selection_cycle") as mock_cycle:
        await runner_module._periodic_selection_poll(pool=object())

    mock_cycle.assert_not_called()
    _reset_selection_poll_state()


@pytest.mark.asyncio
async def test_periodic_selection_poll_guards_against_overlapping_cycles():
    import app.runner as runner_module
    from app.persistence import db as db_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.auto_select_enabled = True
        session.add(config)
        session.commit()

    _reset_selection_poll_state()
    runner_module._selection_cycle_in_progress = True  # simulate a cycle already running

    with patch("app.runner._run_selection_cycle") as mock_cycle:
        await runner_module._periodic_selection_poll(pool=object())

    mock_cycle.assert_not_called()
    _reset_selection_poll_state()


@pytest.mark.asyncio
async def test_periodic_selection_poll_runs_the_cycle_off_the_event_loop_and_applies_the_result():
    import app.runner as runner_module
    from app.persistence import db as db_module
    from app.runner import EnginePool
    from app.selection.selector import SelectionDecision

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.auto_select_enabled = True
        config.screening_interval_seconds = 1
        session.add(config)
        session.commit()

    _reset_selection_poll_state()
    pool = EnginePool(_FakeIngestor(), risk_gate=object())

    with (
        patch("app.runner._run_selection_cycle", return_value=(SelectionDecision(), 1, 5)) as mock_cycle,
        patch("app.runner._apply_selection_decision") as mock_apply,
    ):
        await runner_module._periodic_selection_poll(pool)

    mock_cycle.assert_called_once()
    mock_apply.assert_called_once()
    assert runner_module._selection_cycle_in_progress is False  # guard released after completion
    _reset_selection_poll_state()


def test_run_selection_cycle_returns_none_when_kite_unavailable():
    from app.persistence import db as db_module
    from app.runner import _run_selection_cycle

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.auto_select_enabled = True
        session.add(config)
        session.commit()

    with patch("app.broker.kite_client.get_kite", side_effect=Exception("not authenticated")):
        result = _run_selection_cycle(active_tokens=set())

    assert result is None


def test_run_selection_cycle_returns_decision_and_config_snapshot():
    from app.persistence import db as db_module
    from app.runner import _run_selection_cycle
    from app.selection.selector import SelectionDecision

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.auto_select_enabled = True
        config.lot_size = 5
        config.bar_timeframe_minutes = 10
        session.add(config)
        session.commit()

    with (
        patch("app.broker.kite_client.get_kite", return_value=MagicMock()),
        patch("app.selection.selector.evaluate_watchlist", return_value=SelectionDecision()) as mock_evaluate,
    ):
        result = _run_selection_cycle(active_tokens={111})

    assert result is not None
    decision, lot_size, bar_timeframe_minutes = result
    assert decision == SelectionDecision()
    assert lot_size == 5
    assert bar_timeframe_minutes == 10
    mock_evaluate.assert_called_once()
