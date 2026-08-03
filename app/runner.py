"""The production wiring: builds an EnginePool (one TradingEngine per
instrument, sharing one MarketDataIngestor and one RiskGate) from
RuntimeConfig, feeds live ticks into it, runs startup and periodic broker
reconciliation plus periodic instrument selection, and survives crashes.

Per the plan: TradingEngine/MarketDataIngestor were previously only ever
constructed in tests. run_forever() is the ONE place, wired into
app.main.lifespan(), where that actually happens in production.

Structure: run_forever() creates one asyncio.Event (_auth_refreshed_event)
and hands control to run_supervised(), which repeatedly calls
_pipeline_cycle() — wait for auth, build the pipeline, run it until either a
fresh login arrives (normal return -> rebuild) or an exception propagates
(classified as connectivity vs internal, see classify_error()).

Legacy single-instrument mode (RuntimeConfig.auto_select_enabled=False, the
default) builds a pool of exactly one engine from config.tradingsymbol —
byte-identical to the bot's original behavior. Auto-select mode
(app/selection/) instead seeds the pool from ActiveInstrument rows and lets
_periodic_selection_poll() add/remove engines while running.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from app.broker.kite_client import resolve_instrument_token  # re-exported for existing callers/tests

logger = logging.getLogger(__name__)

AUTH_POLL_SECONDS = 30.0
RECONCILIATION_POLL_SECONDS = 5.0
INTERNAL_FAILURE_LIMIT = 3
MAX_BACKOFF_SECONDS = 60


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
_last_selection_run_monotonic: Optional[float] = None
_background_tasks: set = set()  # keeps fire-and-forget tasks alive until done — see asyncio docs on task GC


class EnginePool:
    """Pure wiring glue: one shared MarketDataIngestor, one shared RiskGate
    (so SEBI's 10-orders/sec ceiling is enforced across every instrument
    combined, not reset per-engine — each TradingEngine defaults to its own
    RiskGate if none is given, which would be wrong here), and one
    TradingEngine per instrument_token."""

    def __init__(self, ingestor, risk_gate):
        self.ingestor = ingestor
        self.risk_gate = risk_gate
        self.engines: dict[int, object] = {}

    def add_engine(self, engine) -> None:
        self.engines[engine.instrument_token] = engine
        self.ingestor.subscribe([engine.instrument_token])

    def remove_engine(self, instrument_token: int) -> None:
        self.engines.pop(instrument_token, None)
        self.ingestor.unsubscribe([instrument_token])

    def dispatch(self, tick) -> None:
        engine = self.engines.get(tick.instrument_token)
        if engine is None:
            logger.debug("Ignoring tick for unknown instrument_token %s", tick.instrument_token)
            return
        engine.on_tick(tick)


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


def classify_error(exc: BaseException) -> str:
    return "connectivity" if isinstance(exc, ConnectivityError) else "internal"


def _refill_history(engine, kite) -> None:
    """Best-effort, never raises: seeds engine.candle_store with today's
    historical candles from kite.historical_data() so indicators aren't
    computed off only the first few live bars after a cold start or
    reconnect. Wired as both MarketDataIngestor's on_reconnect_callback and
    an explicit cold-start call in _build_pipeline()."""
    from app.ingestion.kite_history import fetch_candles

    try:
        candles = fetch_candles(kite, engine.instrument_token, engine.timeframe)
        engine.candle_store.seed_history(engine.instrument_token, engine.timeframe, candles)
        logger.info("Refilled %d historical candles for %s", len(candles), engine.tradingsymbol)
    except Exception:
        logger.exception("History refill failed — continuing with live-only data")


def _refill_pool(pool, kite) -> None:
    for engine in pool.engines.values():
        _refill_history(engine, kite)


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


_selection_cycle_in_progress = False


async def _periodic_selection_poll(pool) -> None:
    """No-op unless auto_select_enabled, and even then only actually
    re-screens once config.screening_interval_seconds has elapsed since the
    last run — called every RECONCILIATION_POLL_SECONDS tick from
    _run_pipeline, same as the reconciliation poll, but with its own slower
    internal cadence read fresh from the DB each time so a dashboard change
    takes effect on the very next check, no restart needed.

    The actual screening (evaluate_watchlist) makes many sequential
    kite.historical_data()/kite.ltp() calls — potentially slow, and subject
    to Kite's rate limits. It runs via asyncio.to_thread() so a slow or
    rate-limited Kite response can never freeze the event loop (dashboard,
    WebSocket, tick processing all keep working while it waits/backs off).
    _selection_cycle_in_progress guards against a cycle still running (e.g.
    mid-backoff) when the next one would otherwise be due — two cycles must
    never run concurrently, since evaluate_watchlist mutates DB rows and
    the applied decision mutates the shared EnginePool."""
    global _last_selection_run_monotonic, _selection_cycle_in_progress
    from app.persistence.db import get_runtime_config, get_session

    if _selection_cycle_in_progress:
        return

    with get_session() as session:
        config = get_runtime_config(session)
        if not config.auto_select_enabled:
            return

        now = time.monotonic()
        if (
            _last_selection_run_monotonic is not None
            and now - _last_selection_run_monotonic < config.screening_interval_seconds
        ):
            return
        _last_selection_run_monotonic = now

    active_tokens = set(pool.engines.keys())  # snapshot on the main thread before handing off

    _selection_cycle_in_progress = True
    try:
        result = await asyncio.to_thread(_run_selection_cycle, active_tokens)
    finally:
        _selection_cycle_in_progress = False

    if result is None:
        return
    decision, lot_size, bar_timeframe_minutes = result
    _apply_selection_decision(pool, decision, lot_size, bar_timeframe_minutes)


def _run_selection_cycle(active_tokens: set[int]):
    """Runs entirely in a worker thread (via asyncio.to_thread) — opens its
    own DB session rather than sharing one across threads (SQLite
    connections aren't safe to use from a thread other than the one that
    created them)."""
    from app.broker.kite_client import get_kite
    from app.persistence.db import get_runtime_config, get_session
    from app.selection.selector import evaluate_watchlist

    try:
        kite = get_kite()
    except Exception:
        logger.exception("Selection poll: could not get a Kite client")
        return None

    with get_session() as session:
        config = get_runtime_config(session)
        if not config.auto_select_enabled:  # could have flipped off since the gating check
            return None
        try:
            decision = evaluate_watchlist(session, kite, config, active_tokens)
        except Exception:
            logger.exception("Selection poll failed")
            return None
        return decision, config.lot_size, config.bar_timeframe_minutes


def _apply_selection_decision(pool, decision, lot_size: int, bar_timeframe_minutes: int) -> None:
    from app.engine import TradingEngine
    from app.strategy.registry import build_default_strategies

    for token in decision.demote:
        if token in pool.engines:
            pool.remove_engine(token)
            logger.info("Selection: demoted instrument_token %s", token)

    for candidate in decision.promote:
        engine = TradingEngine(
            instrument_token=candidate.instrument_token,
            tradingsymbol=candidate.tradingsymbol,
            exchange=candidate.exchange,
            timeframe=timedelta(minutes=bar_timeframe_minutes),
            strategies=build_default_strategies(),
            lot_size=lot_size,
            risk_gate=pool.risk_gate,
        )
        engine.candle_store.seed_history(candidate.instrument_token, engine.timeframe, candidate.candles)
        pool.add_engine(engine)
        logger.info("Selection: promoted %s (strategy=%s)", candidate.tradingsymbol, candidate.strategy_name)
        # Act on the just-fired signal immediately rather than waiting for
        # the next live tick, which could be a full bar-timeframe away.
        engine.on_bar_close()


async def _build_pipeline(ticker_cls=None) -> EnginePool:
    from sqlmodel import select

    from app.broker.auth import load_access_token
    from app.broker.kite_client import get_kite
    from app.config import settings
    from app.engine import TradingEngine
    from app.execution.reconciliation import run_startup_reconciliation
    from app.execution.risk_manager import RiskGate
    from app.ingestion.ticker import MarketDataIngestor
    from app.persistence.db import get_runtime_config, get_session
    from app.persistence.models import ActiveInstrument, Position
    from app.strategy.registry import build_default_strategies

    kite = get_kite()
    risk_gate = RiskGate()  # ONE shared instance across every engine in the pool — see EnginePool's docstring

    with get_session() as session:
        config = get_runtime_config(session)
        run_startup_reconciliation(session, config)
        timeframe = timedelta(minutes=config.bar_timeframe_minutes)

        seed_specs: list[tuple[int, str, str]] = []
        if config.auto_select_enabled:
            # Restart recovery: never trust ActiveInstrument alone — union
            # with any token that has an OPEN Position, since Position
            # (reconciled against the broker) is ground truth.
            active_by_token: dict[int, tuple[str, str]] = {
                row.instrument_token: (row.tradingsymbol, row.exchange)
                for row in session.exec(select(ActiveInstrument)).all()
            }
            open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
            for position in open_positions:
                token = resolve_instrument_token(kite, position.tradingsymbol, position.exchange)
                if token not in active_by_token:
                    active_by_token[token] = (position.tradingsymbol, position.exchange)
                    session.add(
                        ActiveInstrument(
                            instrument_token=token,
                            tradingsymbol=position.tradingsymbol,
                            exchange=position.exchange,
                            promoted_by_strategy=position.strategy_name,
                        )
                    )
            session.commit()
            seed_specs = [(token, symbol, exchange) for token, (symbol, exchange) in active_by_token.items()]
        else:
            token = resolve_instrument_token(kite, config.tradingsymbol, config.exchange)
            seed_specs.append((token, config.tradingsymbol, config.exchange))

        engines = {}
        for token, symbol, exchange in seed_specs:
            engines[token] = TradingEngine(
                instrument_token=token,
                tradingsymbol=symbol,
                exchange=exchange,
                timeframe=timeframe,
                strategies=build_default_strategies(),
                lot_size=config.lot_size,
                risk_gate=risk_gate,
            )

    pool = None  # closed over by the lambda below; assigned before it can ever actually be invoked

    ingestor_kwargs = dict(
        api_key=settings.kite_api_key,
        access_token=load_access_token(),
        instrument_tokens=list(engines.keys()),
        on_reconnect_callback=lambda: _refill_pool(pool, kite),
    )
    if ticker_cls is not None:
        ingestor_kwargs["ticker_cls"] = ticker_cls
    ingestor = MarketDataIngestor(**ingestor_kwargs)

    pool = EnginePool(ingestor, risk_gate)
    pool.engines = engines

    await ingestor.start()
    _refill_pool(pool, kite)  # cold-start refill — the ticker's own callback contract is reconnect-only

    RUNNER_HEALTH.state = "running"
    RUNNER_HEALTH.connected = True
    return pool


async def _run_pipeline(pool: EnginePool) -> None:
    """Consumes ticks until either a fresh login arrives (returns normally,
    signalling the caller to rebuild) or a connectivity/internal failure is
    raised. Also runs the ~5s reconciliation backstop poll and the
    auto-select instrument screening poll on the same loop iteration — one
    task covers all of it, matching this deployment's small-instrument-count
    scope."""
    loop = asyncio.get_running_loop()
    last_poll = loop.time()

    while True:
        if _auth_refreshed_event.is_set():
            _auth_refreshed_event.clear()
            return
        if pool.ingestor.feed_down_event.is_set():
            raise ConnectivityError("KiteTicker feed is down — gave up reconnecting")

        try:
            tick = await asyncio.wait_for(pool.ingestor.queue.get(), timeout=1.0)
        except asyncio.TimeoutError:
            tick = None

        if tick is not None:
            RUNNER_HEALTH.last_tick_at = datetime.utcnow()
            RUNNER_HEALTH.connected = True
            pool.dispatch(tick)

        now = loop.time()
        if now - last_poll >= RECONCILIATION_POLL_SECONDS:
            last_poll = now
            _periodic_reconciliation_poll()
            # Scheduled as an independent task rather than awaited here —
            # otherwise this loop's own tick dispatch would stall for the
            # duration of a slow/backing-off screening cycle. The
            # in-progress guard inside _periodic_selection_poll still
            # prevents two cycles from ever overlapping.
            task = asyncio.create_task(_periodic_selection_poll(pool))
            _background_tasks.add(task)
            task.add_done_callback(_background_tasks.discard)


async def _pipeline_cycle(build_pipeline=_build_pipeline, run_pipeline=_run_pipeline) -> None:
    from app.broker.kite_client import is_authenticated

    await _wait_for_auth(is_authenticated, _auth_refreshed_event)
    pool = await build_pipeline()
    try:
        await run_pipeline(pool)
    finally:
        pool.ingestor.stop()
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
