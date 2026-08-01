"""The production wiring: builds a MarketDataIngestor + TradingEngine pair
from RuntimeConfig, feeds live ticks into the engine, runs startup and
periodic broker reconciliation, and survives crashes.

Per the plan: TradingEngine/MarketDataIngestor were previously only ever
constructed in tests. run_forever() is the ONE place, wired into
app.main.lifespan(), where that actually happens in production.

Structure: run_forever() creates one asyncio.Event (_auth_refreshed_event)
and hands control to run_supervised(), which repeatedly calls
_pipeline_cycle() — wait for auth, build the pipeline, run it until either a
fresh login arrives (normal return -> rebuild) or an exception propagates
(classified as connectivity vs internal, see classify_error()).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

logger = logging.getLogger(__name__)

AUTH_POLL_SECONDS = 30.0
RECONCILIATION_POLL_SECONDS = 5.0
INTERNAL_FAILURE_LIMIT = 3
MAX_BACKOFF_SECONDS = 60

_TIMEFRAME_TO_INTERVAL = {
    timedelta(minutes=1): "minute",
    timedelta(minutes=3): "3minute",
    timedelta(minutes=5): "5minute",
    timedelta(minutes=15): "15minute",
    timedelta(minutes=30): "30minute",
    timedelta(minutes=60): "60minute",
}


class ConnectivityError(RuntimeError):
    """Raised internally when the ticker's feed_down_event fires — classified
    distinctly from a bug in our own code, so the supervisor retries this
    unboundedly instead of giving up after a few attempts."""


@dataclass
class RunnerHealth:
    state: str = "not_started"
    connected: bool = False
    last_tick_at: Optional[datetime] = None
    last_error: Optional[str] = None


RUNNER_HEALTH = RunnerHealth()

_loop: Optional[asyncio.AbstractEventLoop] = None
_auth_refreshed_event: Optional[asyncio.Event] = None
_last_mismatch_signature: Optional[tuple] = None


def health() -> dict:
    return {
        "state": RUNNER_HEALTH.state,
        "connected": RUNNER_HEALTH.connected,
        "last_tick_at": RUNNER_HEALTH.last_tick_at,
        "last_error": RUNNER_HEALTH.last_error,
    }


def notify_auth_refreshed() -> None:
    """Thread-safe: callable from the headless-login scheduler job (a
    foreign thread) or the dashboard's /auth/exchange handler (the event
    loop thread) after a fresh access token is persisted, to wake the
    runner and rebuild its pipeline with it."""
    if _loop is not None and _auth_refreshed_event is not None:
        _loop.call_soon_threadsafe(_auth_refreshed_event.set)


def resolve_instrument_token(kite, tradingsymbol: str, exchange: str) -> int:
    """One lightweight kite.ltp() call rather than downloading the full
    kite.instruments() dump just to read one instrument_token."""
    key = f"{exchange}:{tradingsymbol}"
    quote = kite.ltp(key)
    if key not in quote:
        raise RuntimeError(f"Kite returned no data for {key} — check tradingsymbol/exchange in RuntimeConfig")
    return quote[key]["instrument_token"]


def classify_error(exc: BaseException) -> str:
    return "connectivity" if isinstance(exc, ConnectivityError) else "internal"


def _refill_history(engine, kite) -> None:
    """Best-effort, never raises: seeds engine.candle_store with today's
    historical candles from kite.historical_data() so indicators aren't
    computed off only the first few live bars after a cold start or
    reconnect. Wired as both MarketDataIngestor's on_reconnect_callback and
    an explicit cold-start call in _build_pipeline()."""
    from app.ingestion.candles import Candle

    interval = _TIMEFRAME_TO_INTERVAL.get(engine.timeframe)
    if interval is None:
        logger.warning("No historical-data interval for timeframe %s — skipping history refill", engine.timeframe)
        return
    try:
        now = datetime.utcnow()
        from_dt = now.replace(hour=3, minute=45, second=0, microsecond=0)  # 09:15 IST == 03:45 UTC
        rows = kite.historical_data(engine.instrument_token, from_dt, now, interval)
        candles = [
            Candle(
                instrument_token=engine.instrument_token,
                timeframe=engine.timeframe,
                start_time=row["date"],
                end_time=row["date"] + engine.timeframe,
                open=row["open"],
                high=row["high"],
                low=row["low"],
                close=row["close"],
                volume=row.get("volume", 0),
            )
            for row in rows
        ]
        engine.candle_store.seed_history(engine.instrument_token, engine.timeframe, candles)
        logger.info("Refilled %d historical candles for %s", len(candles), engine.tradingsymbol)
    except Exception:
        logger.exception("History refill failed — continuing with live-only data")


async def _wait_for_auth(is_authenticated, event: asyncio.Event, poll_seconds: float = AUTH_POLL_SECONDS) -> None:
    logged = False
    while not is_authenticated():
        if not logged:
            logger.info("Runner: waiting for Kite authentication")
            RUNNER_HEALTH.state = "waiting_for_auth"
            logged = True
        event.clear()
        try:
            await asyncio.wait_for(event.wait(), timeout=poll_seconds)
        except asyncio.TimeoutError:
            pass
    event.clear()


def _periodic_reconciliation_poll() -> None:
    global _last_mismatch_signature
    from app.alerts.telegram import alert_reconciliation_mismatch
    from app.broker.kite_client import get_kite
    from app.config import TradingMode
    from app.execution.reconciliation import apply_reconciliation_halt, check_reconciliation
    from app.persistence.db import get_runtime_config, get_session

    with get_session() as session:
        config = get_runtime_config(session)
        if config.trading_mode != TradingMode.LIVE or config.reconciliation_halted:
            _last_mismatch_signature = None
            return
        try:
            kite = get_kite()
            result = check_reconciliation(session, kite)
        except Exception:
            logger.exception("Periodic reconciliation poll failed")
            return

        if not result.mismatches:
            _last_mismatch_signature = None
            return

        signature = tuple(sorted(str(m) for m in result.mismatches))
        if _last_mismatch_signature == signature:
            apply_reconciliation_halt(session, result, source="periodic_poll")
            _last_mismatch_signature = None
        else:
            _last_mismatch_signature = signature
            alert_reconciliation_mismatch(result.mismatches, urgent=False)


async def _build_pipeline(ticker_cls=None):
    from app.broker.auth import load_access_token
    from app.broker.kite_client import get_kite
    from app.config import settings
    from app.engine import TradingEngine
    from app.execution.reconciliation import run_startup_reconciliation
    from app.ingestion.ticker import MarketDataIngestor
    from app.persistence.db import get_runtime_config, get_session
    from app.strategy.registry import build_default_strategies

    kite = get_kite()
    with get_session() as session:
        config = get_runtime_config(session)
        run_startup_reconciliation(session, config)
        instrument_token = resolve_instrument_token(kite, config.tradingsymbol, config.exchange)
        engine = TradingEngine(
            instrument_token=instrument_token,
            tradingsymbol=config.tradingsymbol,
            exchange=config.exchange,
            timeframe=timedelta(minutes=config.bar_timeframe_minutes),
            strategies=build_default_strategies(),
            lot_size=config.lot_size,
        )

    ingestor_kwargs = dict(
        api_key=settings.kite_api_key,
        access_token=load_access_token(),
        instrument_tokens=[instrument_token],
        on_reconnect_callback=lambda: _refill_history(engine, kite),
    )
    if ticker_cls is not None:
        ingestor_kwargs["ticker_cls"] = ticker_cls
    ingestor = MarketDataIngestor(**ingestor_kwargs)
    await ingestor.start()
    _refill_history(engine, kite)  # cold-start refill — the ticker's own callback contract is reconnect-only

    RUNNER_HEALTH.state = "running"
    RUNNER_HEALTH.connected = True
    return engine, ingestor


async def _run_pipeline(engine, ingestor) -> None:
    """Consumes ticks until either a fresh login arrives (returns normally,
    signalling the caller to rebuild) or a connectivity/internal failure is
    raised. Also runs the ~5s reconciliation backstop poll on the same
    loop iteration — one task covers all of it, matching this deployment's
    single/dual-instrument scope."""
    loop = asyncio.get_running_loop()
    last_poll = loop.time()

    while True:
        if _auth_refreshed_event.is_set():
            _auth_refreshed_event.clear()
            return
        if ingestor.feed_down_event.is_set():
            raise ConnectivityError("KiteTicker feed is down — gave up reconnecting")

        try:
            tick = await asyncio.wait_for(ingestor.queue.get(), timeout=1.0)
        except asyncio.TimeoutError:
            tick = None

        if tick is not None:
            RUNNER_HEALTH.last_tick_at = datetime.utcnow()
            RUNNER_HEALTH.connected = True
            engine.on_tick(tick)

        now = loop.time()
        if now - last_poll >= RECONCILIATION_POLL_SECONDS:
            last_poll = now
            _periodic_reconciliation_poll()


async def _pipeline_cycle(build_pipeline=_build_pipeline, run_pipeline=_run_pipeline) -> None:
    from app.broker.kite_client import is_authenticated

    await _wait_for_auth(is_authenticated, _auth_refreshed_event)
    engine, ingestor = await build_pipeline()
    try:
        await run_pipeline(engine, ingestor)
    finally:
        ingestor.stop()
        RUNNER_HEALTH.connected = False


def _give_up_internal(exc: BaseException) -> None:
    from app.alerts.telegram import send_alert
    from app.persistence.db import get_runtime_config, get_session
    from app.persistence.models import EventLog

    RUNNER_HEALTH.state = "halted_internal_error"
    RUNNER_HEALTH.last_error = str(exc)
    try:
        with get_session() as session:
            config = get_runtime_config(session)
            config.reconciliation_halted = True
            session.add(config)
            session.add(
                EventLog(
                    event_type="RUNNER_HALT_INTERNAL_ERROR",
                    message=f"Runner gave up after {INTERNAL_FAILURE_LIMIT} repeated internal errors: {exc}",
                )
            )
            session.commit()
    except Exception:
        logger.exception("Failed to persist runner halt state")
    send_alert(f"🛑 Trading runner halted after repeated internal errors: {exc}")


async def run_supervised(coro_factory, sleep_fn=asyncio.sleep) -> None:
    """Runs coro_factory() repeatedly. A CancelledError always propagates
    immediately, uncounted. Anything else is classified via classify_error():
    'connectivity' retries unboundedly with capped exponential backoff;
    'internal' retries up to INTERNAL_FAILURE_LIMIT times, then gives up
    (deliberately without an automated square-off — see _give_up_internal)."""
    connectivity_failures = 0
    internal_failures = 0
    while True:
        try:
            await coro_factory()
            connectivity_failures = 0
            internal_failures = 0
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            kind = classify_error(exc)
            if kind == "connectivity":
                connectivity_failures += 1
                internal_failures = 0
                logger.exception("Runner: connectivity failure (#%d)", connectivity_failures)
                RUNNER_HEALTH.state = "feed_down"
                RUNNER_HEALTH.last_error = str(exc)
                if connectivity_failures == 1 or connectivity_failures % 5 == 0:
                    from app.alerts.telegram import send_alert

                    send_alert(f"⚠️ Trading runner: market data feed down (attempt #{connectivity_failures}), retrying")
                backoff = min(MAX_BACKOFF_SECONDS, 2**min(connectivity_failures, 6))
                await sleep_fn(backoff)
            else:
                internal_failures += 1
                connectivity_failures = 0
                logger.exception("Runner: internal failure (#%d)", internal_failures)
                if internal_failures >= INTERNAL_FAILURE_LIMIT:
                    _give_up_internal(exc)
                    return
                backoff = min(MAX_BACKOFF_SECONDS, 2**min(internal_failures, 6))
                await sleep_fn(backoff)


async def run_forever() -> None:
    """Entry point: created as a fire-and-forget asyncio task from
    app.main.lifespan(). Must never be awaited inline there — see
    app/main.py's comment on why (every existing test's TestClient runs
    lifespan(), so this must be cleanly and instantly cancellable)."""
    global _loop, _auth_refreshed_event
    _loop = asyncio.get_running_loop()
    _auth_refreshed_event = asyncio.Event()
    try:
        await run_supervised(_pipeline_cycle)
    except asyncio.CancelledError:
        RUNNER_HEALTH.state = "stopped"
        raise
