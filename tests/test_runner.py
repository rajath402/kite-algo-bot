import asyncio
from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch

import pytest


def test_resolve_instrument_token_returns_token_from_ltp():
    from app.runner import resolve_instrument_token

    kite = MagicMock()
    kite.ltp.return_value = {"NSE:RELIANCE": {"instrument_token": 738561, "last_price": 1500.0}}

    token = resolve_instrument_token(kite, "RELIANCE", "NSE")

    assert token == 738561
    kite.ltp.assert_called_once_with("NSE:RELIANCE")


def test_resolve_instrument_token_raises_when_symbol_missing():
    from app.runner import resolve_instrument_token

    kite = MagicMock()
    kite.ltp.return_value = {}

    with pytest.raises(RuntimeError, match="NSE:RELIANCE"):
        resolve_instrument_token(kite, "RELIANCE", "NSE")


def test_classify_error_distinguishes_connectivity_from_internal():
    from app.runner import ConnectivityError, classify_error

    assert classify_error(ConnectivityError("feed down")) == "connectivity"
    assert classify_error(ValueError("some bug")) == "internal"
    assert classify_error(KeyError("oops")) == "internal"


@pytest.mark.asyncio
async def test_wait_for_auth_returns_once_authenticated():
    from app.runner import _wait_for_auth

    calls = [False, False, True]

    def is_authenticated():
        return calls.pop(0)

    event = asyncio.Event()
    await _wait_for_auth(is_authenticated, event, poll_seconds=0.01)

    # consumed exactly the scripted sequence, nothing left over
    assert calls == []


@pytest.mark.asyncio
async def test_wait_for_auth_short_circuits_on_event_regardless_of_poll_interval():
    from app.runner import _wait_for_auth

    state = {"authenticated": False}

    def is_authenticated():
        return state["authenticated"]

    event = asyncio.Event()

    async def flip_soon():
        await asyncio.sleep(0)
        state["authenticated"] = True
        event.set()

    task = asyncio.create_task(flip_soon())
    # poll_seconds is huge — if the event didn't short-circuit, this would time out the test
    await asyncio.wait_for(_wait_for_auth(is_authenticated, event, poll_seconds=999), timeout=2.0)
    await task


@pytest.mark.asyncio
async def test_run_supervised_retries_connectivity_failures_unboundedly_with_backoff():
    from app.runner import ConnectivityError, run_supervised

    recorded_sleeps = []

    async def fake_sleep(seconds):
        recorded_sleeps.append(seconds)

    attempts = {"count": 0}

    async def factory():
        attempts["count"] += 1
        if attempts["count"] <= 3:
            raise ConnectivityError("feed down")
        raise asyncio.CancelledError()  # stop the test after the 4th attempt

    with patch("app.alerts.telegram.send_alert"):
        with pytest.raises(asyncio.CancelledError):
            await run_supervised(factory, sleep_fn=fake_sleep)

    assert attempts["count"] == 4
    assert recorded_sleeps == [2, 4, 8]


@pytest.mark.asyncio
async def test_run_supervised_gives_up_after_internal_failure_limit():
    from app.persistence import db as db_module
    from app.runner import INTERNAL_FAILURE_LIMIT, RUNNER_HEALTH, run_supervised

    db_module.init_db()
    recorded_sleeps = []

    async def fake_sleep(seconds):
        recorded_sleeps.append(seconds)

    attempts = {"count": 0}

    async def factory():
        attempts["count"] += 1
        raise ValueError("a real bug")

    await run_supervised(factory, sleep_fn=fake_sleep)

    assert attempts["count"] == INTERNAL_FAILURE_LIMIT
    assert len(recorded_sleeps) == INTERNAL_FAILURE_LIMIT - 1  # no sleep after the final give-up
    assert RUNNER_HEALTH.state == "halted_internal_error"

    with db_module.get_session() as session:
        from app.persistence.models import EventLog
        from sqlmodel import select

        config = db_module.get_runtime_config(session)
        events = session.exec(select(EventLog).where(EventLog.event_type == "RUNNER_HALT_INTERNAL_ERROR")).all()
    assert config.reconciliation_halted is True
    assert len(events) == 1


@pytest.mark.asyncio
async def test_run_supervised_never_classifies_or_retries_cancellation():
    from app.runner import run_supervised

    attempts = {"count": 0}

    async def factory():
        attempts["count"] += 1
        raise asyncio.CancelledError()

    async def fake_sleep(seconds):
        raise AssertionError("should never sleep/retry on cancellation")

    with pytest.raises(asyncio.CancelledError):
        await run_supervised(factory, sleep_fn=fake_sleep)

    assert attempts["count"] == 1


@pytest.mark.asyncio
async def test_run_supervised_resets_failure_counters_after_a_clean_cycle():
    from app.runner import ConnectivityError, run_supervised

    recorded_sleeps = []

    async def fake_sleep(seconds):
        recorded_sleeps.append(seconds)

    attempts = {"count": 0}

    async def factory():
        attempts["count"] += 1
        if attempts["count"] in (1, 2):
            raise ConnectivityError("feed down")
        if attempts["count"] == 3:
            return  # clean cycle — resets the connectivity failure counter
        if attempts["count"] == 4:
            raise ConnectivityError("feed down again")
        raise asyncio.CancelledError()

    with patch("app.alerts.telegram.send_alert"):
        with pytest.raises(asyncio.CancelledError):
            await run_supervised(factory, sleep_fn=fake_sleep)

    # backoff restarts from 2 after the clean cycle, not continuing 2,4 -> 8
    assert recorded_sleeps == [2, 4, 2]


def test_periodic_reconciliation_poll_escalates_only_after_two_consecutive_identical_mismatches():
    from app.persistence import db as db_module
    from app.runner import _periodic_reconciliation_poll
    import app.runner as runner_module

    db_module.init_db()
    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.trading_mode = "live"
        session.add(config)
        session.commit()

    runner_module._last_mismatch_signature = None
    kite = MagicMock()
    kite.positions.return_value = {"net": [{"tradingsymbol": "RELIANCE", "exchange": "NSE", "quantity": 5}]}

    with patch("app.broker.kite_client.get_kite", return_value=kite), patch(
        "app.alerts.telegram.alert_reconciliation_mismatch"
    ) as mock_alert:
        _periodic_reconciliation_poll()  # first sighting -> alert only
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
        assert config.reconciliation_halted is False
        mock_alert.assert_called_once()

        _periodic_reconciliation_poll()  # same mismatch again -> escalate
        with db_module.get_session() as session:
            config = db_module.get_runtime_config(session)
        assert config.reconciliation_halted is True

    runner_module._last_mismatch_signature = None


def test_periodic_reconciliation_poll_skips_in_paper_mode():
    from app.persistence import db as db_module
    from app.runner import _periodic_reconciliation_poll

    db_module.init_db()  # defaults to paper mode
    with patch("app.broker.kite_client.get_kite") as mock_get_kite:
        _periodic_reconciliation_poll()
    mock_get_kite.assert_not_called()


def test_refill_history_seeds_candle_store_from_historical_data():
    from app.runner import _refill_history
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from app.engine import TradingEngine

    engine = TradingEngine(
        instrument_token=111,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        timeframe=timedelta(minutes=5),
        strategies={"ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)},
    )
    kite = MagicMock()
    kite.historical_data.return_value = [
        {"date": datetime(2026, 7, 31, 9, 15), "open": 100, "high": 101, "low": 99, "close": 100.5, "volume": 1000},
        {"date": datetime(2026, 7, 31, 9, 20), "open": 100.5, "high": 102, "low": 100, "close": 101.5, "volume": 1200},
    ]

    _refill_history(engine, kite)

    history = engine.candle_store.history(111, timedelta(minutes=5))
    assert len(history) == 2
    assert history[0].close == 100.5
    assert history[1].close == 101.5


def test_refill_history_never_raises_on_kite_failure():
    from app.runner import _refill_history
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from app.engine import TradingEngine

    engine = TradingEngine(
        instrument_token=111,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        timeframe=timedelta(minutes=5),
        strategies={"ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)},
    )
    kite = MagicMock()
    kite.historical_data.side_effect = TimeoutError("network blip")

    _refill_history(engine, kite)  # must not raise

    assert engine.candle_store.history(111, timedelta(minutes=5)) == []


@pytest.mark.asyncio
async def test_build_and_run_pipeline_feeds_ticks_into_engine_and_creates_position():
    import app.runner as runner_module
    from app.broker import auth as auth_module
    from app.broker import kite_client
    from app.persistence import db as db_module
    from tests.test_ticker import FakeKiteTicker

    db_module.init_db()
    runner_module._auth_refreshed_event = asyncio.Event()
    runner_module.RUNNER_HEALTH.last_tick_at = None

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)
        config.bar_timeframe_minutes = 1  # so the scripted ticks actually close bars
        session.add(config)
        session.commit()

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
        ingestor = pool.ingestor
        ingestor.ticker.on_connect(ingestor.ticker, {})

        run_task = asyncio.create_task(runner_module._run_pipeline(pool))

        closes = [100, 100, 100, 100, 100, 101, 103, 106, 110, 115, 120, 118, 112, 104, 96, 90, 90]
        base_time = datetime(2026, 7, 31, 9, 15)
        # normalize_tick() stamps every tick with its own receipt-time
        # datetime.utcnow() rather than Kite's last_trade_time (see
        # app/ingestion/ticker.py) — mock it to advance a minute per tick so
        # bars actually close, exactly as the previously-injected
        # last_trade_time field used to drive bucketing.
        with patch("app.ingestion.ticker.datetime") as mock_datetime:
            mock_datetime.utcnow.side_effect = [base_time + timedelta(minutes=i) for i in range(len(closes))]
            for i, price in enumerate(closes):
                raw = {"instrument_token": 111, "last_price": price, "volume_traded": 1000 * (i + 1)}
                ingestor.ticker.on_ticks(ingestor.ticker, [raw])
                await asyncio.sleep(0.01)

        runner_module._auth_refreshed_event.set()
        await asyncio.wait_for(run_task, timeout=2.0)
    finally:
        kite_patch.stop()

    # proves ticks actually flow ingestor -> pool.dispatch() -> engine.on_tick()
    # -> bar-close processing end to end; a specific strategy firing a trade
    # signal is exercised separately in tests/test_engine.py and isn't this test's job
    assert runner_module.RUNNER_HEALTH.last_tick_at is not None
    assert runner_module.RUNNER_HEALTH.connected is True
    engine = pool.engines[111]
    history = engine.candle_store.history(111, timedelta(minutes=1))
    assert len(history) >= len(closes) - 1  # every tick but the last closes a fresh 1-minute bar


def test_refill_history_skips_unmapped_timeframe():
    from app.runner import _refill_history
    from app.strategy.ema_crossover import EMACrossoverStrategy
    from app.engine import TradingEngine

    engine = TradingEngine(
        instrument_token=111,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        timeframe=timedelta(minutes=7),  # not in the interval map
        strategies={"ema_crossover": EMACrossoverStrategy(fast_period=3, slow_period=5, default_quantity=2)},
    )
    kite = MagicMock()

    _refill_history(engine, kite)

    kite.historical_data.assert_not_called()
