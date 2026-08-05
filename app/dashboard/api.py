"""Dashboard API routes: Kite login (manual request_token fallback), health,
and the runtime status/positions/P&L/config endpoints the dashboard page
and its WebSocket push both read from.
"""

import asyncio
import json
import math
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from fastapi.responses import Response
from pydantic import BaseModel
from sqlmodel import select

from app.adaptive.scoring import compute_all_scores
from app.broker import auth, kite_client
from app.config import InstrumentMode, TradingMode
from app.engine import _to_risk_limits, risk_pool_scope
from app.instruments.profile import INSTRUMENT_PROFILES
from app.persistence.db import get_runtime_config, get_session
from app.persistence.models import (
    ActiveInstrument,
    AnalysisRun,
    EventLog,
    FuturesIndexWatchlist,
    OptionsIndexWatchlist,
    Position,
    Recommendation,
    RuntimeConfig,
    WatchlistInstrument,
)
from app.selection.default_watchlist import NIFTY50_SYMBOLS
from app.strategy.registry import AVAILABLE_STRATEGIES
from paper_trading.cost_model import CostModel
from paper_trading.simulator import PaperPosition, PaperTradingSimulator

router = APIRouter()
_simulator = PaperTradingSimulator()
_cost_model = CostModel()


@router.get("/health")
def health() -> dict:
    return {"status": "ok", "kite_authenticated": kite_client.is_authenticated()}


@router.get("/auth/login-url")
def login_url() -> dict:
    try:
        return {"login_url": auth.get_login_url()}
    except auth.AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


class ExchangeRequest(BaseModel):
    request_token: str


@router.post("/auth/exchange")
def exchange(body: ExchangeRequest) -> dict:
    try:
        auth.exchange_request_token(body.request_token)
    except auth.AuthError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    kite_client.reset_client()

    from app.runner import notify_auth_refreshed

    notify_auth_refreshed()  # a manual paste gets the same pipeline-rebuild handshake as an automated login
    return {"status": "authenticated"}


@router.get("/api/status")
def get_status() -> RuntimeConfig:
    with get_session() as session:
        return get_runtime_config(session)


class ConfigUpdate(BaseModel):
    trading_mode: Optional[TradingMode] = None
    instrument_mode: Optional[InstrumentMode] = None
    active_strategy: Optional[str] = None
    adaptive_mode: Optional[bool] = None
    max_capital_allocated: Optional[float] = None
    max_capital_per_trade: Optional[float] = None
    max_concurrent_positions: Optional[int] = None
    daily_loss_limit: Optional[float] = None
    risk_per_trade_pct: Optional[float] = None
    tradingsymbol: Optional[str] = None
    exchange: Optional[str] = None
    lot_size: Optional[int] = None
    bar_timeframe_minutes: Optional[int] = None
    auto_select_enabled: Optional[bool] = None
    max_concurrent_instruments: Optional[int] = None
    screening_interval_seconds: Optional[int] = None
    watchlist_min_avg_volume: Optional[float] = None
    watchlist_min_atr_pct: Optional[float] = None
    watchlist_liquidity_lookback_days: Optional[int] = None
    watchlist_atr_period: Optional[int] = None
    stale_loss_exit_enabled: Optional[bool] = None
    stale_loss_minutes: Optional[int] = None
    futures_enabled: Optional[bool] = None
    futures_rollover_days_before_expiry: Optional[int] = None
    options_enabled: Optional[bool] = None
    options_strike_selection: Optional[str] = None
    options_strike_offset: Optional[int] = None
    options_expiry_preference: Optional[str] = None
    options_rollover_days_before_expiry: Optional[int] = None
    futures_max_capital_allocated: Optional[float] = None
    futures_max_concurrent_positions: Optional[int] = None
    options_max_capital_allocated: Optional[float] = None
    options_max_concurrent_positions: Optional[int] = None
    futures_max_holding_minutes: Optional[int] = None
    options_max_holding_minutes: Optional[int] = None
    futures_risk_per_trade_pct: Optional[float] = None
    options_risk_per_trade_pct: Optional[float] = None
    options_target_delta: Optional[float] = None


def _validate_instrument_consistency(instrument_mode: InstrumentMode, exchange: str, lot_size: int) -> None:
    """Cross-field guard the per-field checks below can't catch: an
    exchange/lot_size that's individually valid but nonsensical for the
    given instrument_mode (e.g. NSE — the cash/equity segment — paired with
    'futures', or lot_size=1 for an F&O contract whose exchange-published
    lot size is essentially never 1). Only enforced when a request actually
    touches instrument_mode/exchange/lot_size (see call site) so an
    unrelated config edit is never blocked by an old, already-saved
    mismatch it isn't even trying to change."""
    valid_exchanges = INSTRUMENT_PROFILES[instrument_mode].exchanges
    if exchange.strip().upper() not in valid_exchanges:
        raise HTTPException(
            status_code=400,
            detail=f"exchange must be one of {sorted(valid_exchanges)} for instrument_mode '{instrument_mode.value}'",
        )
    if instrument_mode == InstrumentMode.EQUITY_INTRADAY and lot_size != 1:
        raise HTTPException(status_code=400, detail="lot_size must be 1 for instrument_mode 'equity_intraday'")
    if instrument_mode != InstrumentMode.EQUITY_INTRADAY and lot_size == 1:
        raise HTTPException(
            status_code=400,
            detail=f"lot_size cannot be 1 for instrument_mode '{instrument_mode.value}' — set it to the contract's published lot size",
        )


@router.post("/api/config")
def update_config(body: ConfigUpdate) -> RuntimeConfig:
    if body.active_strategy is not None and body.active_strategy not in AVAILABLE_STRATEGIES:
        raise HTTPException(status_code=400, detail=f"Unknown strategy '{body.active_strategy}'")
    for field_name in ("max_capital_allocated", "max_capital_per_trade", "daily_loss_limit"):
        value = getattr(body, field_name)
        if value is not None and value <= 0:
            raise HTTPException(status_code=400, detail=f"{field_name} must be positive")
    if body.max_concurrent_positions is not None and body.max_concurrent_positions <= 0:
        raise HTTPException(status_code=400, detail="max_concurrent_positions must be positive")
    if body.lot_size is not None and body.lot_size <= 0:
        raise HTTPException(status_code=400, detail="lot_size must be positive")
    if body.bar_timeframe_minutes is not None and body.bar_timeframe_minutes <= 0:
        raise HTTPException(status_code=400, detail="bar_timeframe_minutes must be positive")
    if body.tradingsymbol is not None and not body.tradingsymbol.strip():
        raise HTTPException(status_code=400, detail="tradingsymbol cannot be blank")
    if body.exchange is not None and not body.exchange.strip():
        raise HTTPException(status_code=400, detail="exchange cannot be blank")
    if body.max_concurrent_instruments is not None and body.max_concurrent_instruments <= 0:
        raise HTTPException(status_code=400, detail="max_concurrent_instruments must be positive")
    if body.screening_interval_seconds is not None and body.screening_interval_seconds <= 0:
        raise HTTPException(status_code=400, detail="screening_interval_seconds must be positive")
    if body.watchlist_min_avg_volume is not None and body.watchlist_min_avg_volume < 0:
        raise HTTPException(status_code=400, detail="watchlist_min_avg_volume cannot be negative")
    if body.watchlist_min_atr_pct is not None and body.watchlist_min_atr_pct < 0:
        raise HTTPException(status_code=400, detail="watchlist_min_atr_pct cannot be negative")
    if body.watchlist_liquidity_lookback_days is not None and body.watchlist_liquidity_lookback_days <= 0:
        raise HTTPException(status_code=400, detail="watchlist_liquidity_lookback_days must be positive")
    if body.watchlist_atr_period is not None and body.watchlist_atr_period <= 0:
        raise HTTPException(status_code=400, detail="watchlist_atr_period must be positive")
    if body.stale_loss_minutes is not None and body.stale_loss_minutes <= 0:
        raise HTTPException(status_code=400, detail="stale_loss_minutes must be positive")
    if body.futures_rollover_days_before_expiry is not None and body.futures_rollover_days_before_expiry < 0:
        raise HTTPException(status_code=400, detail="futures_rollover_days_before_expiry cannot be negative")
    if body.options_strike_selection is not None and body.options_strike_selection.upper() not in ("ATM", "ITM", "OTM", "DELTA"):
        raise HTTPException(status_code=400, detail="options_strike_selection must be one of ATM, ITM, OTM, DELTA")
    if body.options_strike_offset is not None and body.options_strike_offset < 0:
        raise HTTPException(status_code=400, detail="options_strike_offset cannot be negative")
    if body.options_target_delta is not None and not (0 < body.options_target_delta < 1):
        raise HTTPException(status_code=400, detail="options_target_delta must be between 0 and 1")
    if body.options_expiry_preference is not None and body.options_expiry_preference.lower() not in ("weekly", "monthly"):
        raise HTTPException(status_code=400, detail="options_expiry_preference must be 'weekly' or 'monthly'")
    if body.options_rollover_days_before_expiry is not None and body.options_rollover_days_before_expiry < 0:
        raise HTTPException(status_code=400, detail="options_rollover_days_before_expiry cannot be negative")
    for field_name in ("futures_max_capital_allocated", "options_max_capital_allocated"):
        value = getattr(body, field_name)
        if value is not None and value <= 0:
            raise HTTPException(status_code=400, detail=f"{field_name} must be positive")
    for field_name in ("futures_max_concurrent_positions", "options_max_concurrent_positions", "futures_max_holding_minutes", "options_max_holding_minutes"):
        value = getattr(body, field_name)
        if value is not None and value <= 0:
            raise HTTPException(status_code=400, detail=f"{field_name} must be positive")
    for field_name in ("risk_per_trade_pct", "futures_risk_per_trade_pct", "options_risk_per_trade_pct"):
        value = getattr(body, field_name)
        if value is not None and not (0 < value <= 1):
            raise HTTPException(status_code=400, detail=f"{field_name} must be between 0 and 1 (a fraction of allocated capital)")

    with get_session() as session:
        config = get_runtime_config(session)

        touched = {"instrument_mode", "exchange", "lot_size"} & body.model_fields_set
        if touched:
            effective_instrument_mode = body.instrument_mode if body.instrument_mode is not None else config.instrument_mode
            effective_exchange = body.exchange if body.exchange is not None else config.exchange
            effective_lot_size = body.lot_size if body.lot_size is not None else config.lot_size
            _validate_instrument_consistency(effective_instrument_mode, effective_exchange, effective_lot_size)

        updates = body.model_dump(exclude_unset=True)
        for field_name, value in updates.items():
            setattr(config, field_name, value)
        config.updated_at = datetime.utcnow()
        session.add(config)
        session.commit()
        session.refresh(config)
        return config


@router.post("/api/circuit-breaker/reset")
def reset_circuit_breaker() -> RuntimeConfig:
    """A deliberate, separate action from the general config update — an
    active safety trip shouldn't be clearable by accident."""
    with get_session() as session:
        config = get_runtime_config(session)
        config.circuit_breaker_tripped = False
        config.circuit_breaker_tripped_on = None
        session.add(config)
        session.add(EventLog(event_type="CIRCUIT_BREAKER_RESET", message="Manually reset from the dashboard"))
        session.commit()
        session.refresh(config)
        return config


@router.post("/api/reconciliation/reset")
def reset_reconciliation_halt() -> RuntimeConfig:
    """Deliberate, separate action from the general config update — mirrors
    /api/circuit-breaker/reset exactly, since a reconciliation halt
    shouldn't be clearable by accident any more than a circuit-breaker trip
    is."""
    with get_session() as session:
        config = get_runtime_config(session)
        config.reconciliation_halted = False
        session.add(config)
        session.add(EventLog(event_type="RECONCILIATION_RESET", message="Manually reset from the dashboard"))
        session.commit()
        session.refresh(config)
        return config


@router.get("/api/runner-health")
def get_runner_health() -> dict:
    from app.runner import health

    return health()


def _to_paper_position(position: Position) -> PaperPosition:
    return PaperPosition(
        strategy_name=position.strategy_name,
        tradingsymbol=position.tradingsymbol,
        direction=position.direction,
        quantity=position.quantity,
        entry_price=position.entry_price,
        entry_time=position.entry_time,
        stop_loss=position.stop_loss,
        target=position.target,
    )


def _unrealized_pnl(position: Position) -> Optional[float]:
    if position.last_price is None:
        return None
    return _simulator.mark_to_market(_to_paper_position(position), position.last_price)


def _estimated_close_if_now(position: Position) -> Optional[dict]:
    """What closing this OPEN position right now, at its last known price,
    would actually net -- the same CostModel every real close already uses
    (app/execution/order_executor.py), applied to a hypothetical exit at
    last_price instead of a real fill. None until the position has a
    last_price (no tick yet)."""
    if position.last_price is None:
        return None
    paper_position = _to_paper_position(position)
    gross_pnl = _simulator.mark_to_market(paper_position, position.last_price)
    buy_value, sell_value = PaperTradingSimulator._leg_values(paper_position, position.last_price)
    estimated_cost = _cost_model.compute(buy_value, sell_value, instrument_mode=position.instrument_mode).total
    return {
        "gross_pnl": gross_pnl,
        "estimated_cost": estimated_cost,
        "estimated_net_pnl": gross_pnl - estimated_cost,
    }


@router.get("/api/positions")
def get_positions() -> dict:
    from app.execution.holding_period_exit import _max_holding_minutes

    with get_session() as session:
        config = get_runtime_config(session)
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
        closed_positions = session.exec(
            select(Position).where(Position.status == "CLOSED").order_by(Position.exit_time.desc()).limit(50)
        ).all()

        def _open_position_view(p: Position) -> dict:
            estimate = _estimated_close_if_now(p)
            return {
                **p.model_dump(),
                "unrealized_pnl": estimate["gross_pnl"] if estimate else None,
                "estimated_close_cost": estimate["estimated_cost"] if estimate else None,
                "estimated_net_pnl_if_closed": estimate["estimated_net_pnl"] if estimate else None,
                # Reuses the exact same resolver holding_period_exit.py enforces
                # with (config override, else InstrumentProfile default) so the
                # dashboard's countdown can never drift from what the engine
                # will actually do. None = no cap for this position's mode.
                "effective_holding_cap_minutes": _max_holding_minutes(config, p.instrument_mode),
            }

        return {
            "open": [_open_position_view(p) for p in open_positions],
            "closed": [p.model_dump() for p in closed_positions],
        }


@router.post("/api/positions/{position_id}/close")
def close_position(position_id: int) -> dict:
    """Manual override: closes one OPEN position right now, regardless of
    what the engine/strategy would otherwise decide. Reuses the exact same
    broker-safety handling as the automated end-of-day sweep (see
    app/scheduling/squareoff.py::close_open_position) — in live mode, if
    the broker already shows flat, marks it CLOSED locally without placing
    a redundant order."""
    from app.scheduling.squareoff import close_open_position

    with get_session() as session:
        position = session.get(Position, position_id)
        if position is None:
            raise HTTPException(status_code=404, detail="Position not found")
        if position.status != "OPEN":
            raise HTTPException(status_code=400, detail=f"Position {position_id} is already {position.status}")

        outcome, result = close_open_position(session, position, reason="manual close")
        if outcome == "failed":
            raise HTTPException(status_code=502, detail="Closing order did not go through — position left open")

        session.add(
            EventLog(
                event_type="MANUAL_POSITION_CLOSE",
                message=f"{position.tradingsymbol}: manually closed from the dashboard"
                + (" (broker already flat)" if outcome == "already_flat" else ""),
            )
        )
        session.commit()

        if outcome == "closed":
            from app.alerts.telegram import alert_trade_exit

            alert_trade_exit(result.strategy_name, result.tradingsymbol, result.net_pnl or 0.0)

        return {"outcome": outcome, "position": result.model_dump()}


@router.post("/api/positions/close-all")
def close_all_positions() -> dict:
    """Manual override: closes every OPEN position across every instrument,
    then asks the runner to re-run auto-selection screening on its very
    next check instead of waiting out the rest of screening_interval_seconds
    — so the concurrency slots this just freed up get re-filled with the
    best-ranked candidates right away. The immediate-rescreen request is a
    no-op if auto-selection is off or the runner isn't running (e.g. no
    Kite auth yet)."""
    from app.alerts.telegram import alert_trade_exit
    from app.scheduling.squareoff import close_open_position

    closed_count = 0
    already_flat_count = 0
    failed_count = 0

    with get_session() as session:
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
        for position in open_positions:
            outcome, result = close_open_position(session, position, reason="manual close-all")
            if outcome == "closed":
                closed_count += 1
                alert_trade_exit(result.strategy_name, result.tradingsymbol, result.net_pnl or 0.0)
            elif outcome == "already_flat":
                already_flat_count += 1
            else:
                failed_count += 1

        session.add(
            EventLog(
                event_type="MANUAL_CLOSE_ALL_POSITIONS",
                message=(
                    f"Manually closed {closed_count} position(s) from the dashboard "
                    f"({already_flat_count} already flat at broker, {failed_count} failed), "
                    "requesting an immediate re-selection cycle"
                ),
            )
        )
        session.commit()

    from app.runner import request_immediate_futures_cycle, request_immediate_options_cycle, request_immediate_selection_cycle

    request_immediate_selection_cycle()
    request_immediate_futures_cycle()
    request_immediate_options_cycle()

    return {
        "closed": closed_count,
        "already_flat": already_flat_count,
        "failed": failed_count,
        "attempted": len(open_positions),
    }


def _capital_utilization(session, open_positions: list[Position]) -> dict:
    """Section 8's "capital utilization" ask: deployed capital vs. each
    pool's own ceiling. Overall utilization is always against the single
    shared max_capital_allocated (today's only pool unless a mode has
    opted into its own — see app/engine.py::risk_pool_scope); a
    per-instrument-mode utilization figure is only reported once that
    mode actually HAS an isolated pool, since otherwise "this mode's
    utilization" would just be a confusing re-statement of the overall
    number."""
    config = get_runtime_config(session)
    deployed_by_mode = {mode.value: 0.0 for mode in InstrumentMode}
    for p in open_positions:
        deployed_by_mode[p.instrument_mode.value] += p.entry_price * p.quantity
    total_deployed = sum(deployed_by_mode.values())

    result = {
        "total_deployed": total_deployed,
        "max_capital_allocated": config.max_capital_allocated,
        "utilization_pct": (total_deployed / config.max_capital_allocated) if config.max_capital_allocated else None,
        "deployed_by_instrument_mode": deployed_by_mode,
    }
    for mode in (InstrumentMode.FUTURES, InstrumentMode.INDEX_OPTIONS):
        scope = risk_pool_scope(config, mode)
        if scope is None:
            continue  # this mode shares the overall pool above -- nothing separate to report
        limits = _to_risk_limits(config, scope)
        deployed = deployed_by_mode[mode.value]
        result[f"{mode.value}_pool_max_capital_allocated"] = limits.max_capital_allocated
        result[f"{mode.value}_pool_utilization_pct"] = (deployed / limits.max_capital_allocated) if limits.max_capital_allocated else None
    return result


@router.get("/api/pnl")
def get_pnl() -> dict:
    today = datetime.utcnow().date().isoformat()
    with get_session() as session:
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
        closed_today = [
            p
            for p in session.exec(select(Position).where(Position.status == "CLOSED")).all()
            if p.exit_time and p.exit_time.date().isoformat() == today
        ]

        realized_today = sum(p.net_pnl or 0.0 for p in closed_today)
        unrealized_values = [_unrealized_pnl(p) for p in open_positions]
        unrealized_today = sum(v for v in unrealized_values if v is not None)
        stale_positions = sum(1 for v in unrealized_values if v is None)

        return {
            "realized_today": realized_today,
            "unrealized": unrealized_today,
            "total_today": realized_today + unrealized_today,
            "open_position_count": len(open_positions),
            "stale_unrealized_count": stale_positions,  # open positions with no engine-fed price yet
            "capital_utilization": _capital_utilization(session, open_positions),
        }


@router.get("/api/adaptive")
def get_adaptive() -> dict:
    with get_session() as session:
        config = get_runtime_config(session)
        scores = compute_all_scores(session, list(AVAILABLE_STRATEGIES.keys()), config)
        recent_switches = session.exec(
            select(EventLog)
            .where(EventLog.event_type == "ADAPTIVE_STRATEGY_SWITCH")
            .order_by(EventLog.created_at.desc())
            .limit(10)
        ).all()

        return {
            "adaptive_mode": config.adaptive_mode,
            "active_strategy": config.active_strategy,
            "scores": {
                name: {
                    "trade_count": card.trade_count,
                    "distinct_trading_days": card.distinct_trading_days,
                    "eligible": card.eligible,
                    "mean_daily_pnl": card.mean_daily_pnl,
                    "stdev_daily_pnl": card.stdev_daily_pnl,
                    "max_drawdown": card.max_drawdown,
                    "score": card.score if math.isfinite(card.score) else None,
                }
                for name, card in scores.items()
            },
            "recent_switches": [
                {"created_at": event.created_at, "message": event.message} for event in recent_switches
            ],
        }


@router.get("/api/strategies/stop-loss")
def get_strategy_stop_loss_config() -> dict:
    """Read-only introspection of each built-in strategy's configured
    StopLossManager (app/strategy/stop_loss.py) — which stop-loss kind
    (fixed/atr/swing/supertrend/chandelier) a strategy trails with is a
    Python constructor default set per strategy class, not a RuntimeConfig
    field, so there's nothing here to edit, only to see. A strategy with no
    manager configured (the default for most) reports kind="fixed" — a
    static stop/target set at entry, never adjusted."""
    from app.strategy.registry import (
        build_default_futures_strategies,
        build_default_options_strategies,
        build_default_strategies,
    )

    def _describe(instance) -> dict:
        manager = getattr(instance, "_stop_loss_manager", None)
        if manager is None:
            return {"kind": "fixed"}
        cfg = manager.config
        return {
            "kind": cfg.kind,
            "atr_period": cfg.atr_period,
            "atr_multiplier": cfg.atr_multiplier,
            "swing_lookback_bars": cfg.swing_lookback_bars,
            "supertrend_period": cfg.supertrend_period,
            "supertrend_multiplier": cfg.supertrend_multiplier,
        }

    result: dict[str, dict] = {}
    for builder, module in (
        (build_default_strategies, "equity"),
        (build_default_futures_strategies, "futures"),
        (build_default_options_strategies, "options"),
    ):
        for name, instance in builder().items():
            result[name] = {"module": module, **_describe(instance)}
    return result


class WatchlistAdd(BaseModel):
    tradingsymbol: str
    exchange: str = "NSE"
    notes: Optional[str] = None


@router.get("/api/watchlist")
def get_watchlist() -> dict:
    with get_session() as session:
        config = get_runtime_config(session)
        rows = session.exec(select(WatchlistInstrument)).all()
        active_tokens = {row.instrument_token for row in session.exec(select(ActiveInstrument)).all()}
        open_position_symbols = {
            (p.tradingsymbol, p.exchange)
            for p in session.exec(select(Position).where(Position.status == "OPEN")).all()
        }
        return {
            "watchlist": [
                {
                    **row.model_dump(),
                    "active": row.instrument_token in active_tokens,
                    "has_open_position": (row.tradingsymbol, row.exchange) in open_position_symbols,
                }
                for row in rows
            ],
            # Current thresholds, so the dashboard's per-symbol "Details"
            # panel can render "320,450 < 500,000" without a second fetch.
            "thresholds": {
                "min_avg_volume": config.watchlist_min_avg_volume,
                "min_atr_pct": config.watchlist_min_atr_pct,
                "liquidity_lookback_days": config.watchlist_liquidity_lookback_days,
                "atr_period": config.watchlist_atr_period,
            },
        }


@router.post("/api/watchlist")
def add_watchlist_instrument(body: WatchlistAdd) -> WatchlistInstrument:
    tradingsymbol = body.tradingsymbol.strip().upper()
    if not tradingsymbol:
        raise HTTPException(status_code=400, detail="tradingsymbol cannot be blank")
    exchange = (body.exchange or "NSE").strip().upper()
    with get_session() as session:
        existing = session.exec(
            select(WatchlistInstrument).where(WatchlistInstrument.tradingsymbol == tradingsymbol)
        ).first()
        if existing is not None:
            raise HTTPException(status_code=400, detail=f"{tradingsymbol} is already on the watchlist")
        row = WatchlistInstrument(tradingsymbol=tradingsymbol, exchange=exchange, notes=body.notes, source="manual")
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


@router.post("/api/watchlist/{watchlist_id}/toggle")
def toggle_watchlist_instrument(watchlist_id: int) -> WatchlistInstrument:
    with get_session() as session:
        row = session.get(WatchlistInstrument, watchlist_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Watchlist entry not found")
        was_enabled = row.enabled
        row.enabled = not row.enabled
        session.add(row)
        session.commit()
        session.refresh(row)

        currently_active = row.instrument_token is not None and session.get(ActiveInstrument, row.instrument_token) is not None

    # Disabling an already-active symbol won't stop it until the next
    # screening cycle demotes it (see app/selection/selector.py) — nudge the
    # runner to run that cycle right away instead of waiting out the rest of
    # screening_interval_seconds, same as close_position/close-all already do.
    if was_enabled and not row.enabled and currently_active:
        from app.runner import request_immediate_selection_cycle

        request_immediate_selection_cycle()

    return row


@router.delete("/api/watchlist/{watchlist_id}")
def delete_watchlist_instrument(watchlist_id: int) -> dict:
    with get_session() as session:
        row = session.get(WatchlistInstrument, watchlist_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Watchlist entry not found")
        if row.instrument_token is not None and session.get(ActiveInstrument, row.instrument_token) is not None:
            raise HTTPException(
                status_code=400,
                detail=f"{row.tradingsymbol} is currently active — disable it first (stops trading within a few seconds) before removing it",
            )
        session.delete(row)
        session.commit()
        return {"deleted": True}


@router.delete("/api/watchlist")
def delete_all_watchlist_instruments() -> dict:
    """Bulk remove — skips (never deletes) any symbol that's currently
    active, same guardrail as the single-row delete above, just applied in
    bulk rather than failing the whole request over one active symbol."""
    with get_session() as session:
        active_tokens = {row.instrument_token for row in session.exec(select(ActiveInstrument)).all()}
        rows = session.exec(select(WatchlistInstrument)).all()
        deleted = 0
        skipped_active = 0
        for row in rows:
            if row.instrument_token is not None and row.instrument_token in active_tokens:
                skipped_active += 1
                continue
            session.delete(row)
            deleted += 1
        session.commit()
        return {"deleted": deleted, "skipped_active": skipped_active}


@router.post("/api/watchlist/populate-defaults")
def populate_default_watchlist() -> dict:
    """Seeds the watchlist with a convenience Nifty50-style starter list —
    skips anything already present, so it's safe to click repeatedly."""
    with get_session() as session:
        existing = {row.tradingsymbol for row in session.exec(select(WatchlistInstrument)).all()}
        added = []
        for symbol in NIFTY50_SYMBOLS:
            if symbol in existing:
                continue
            session.add(WatchlistInstrument(tradingsymbol=symbol, exchange="NSE", source="default_populate"))
            added.append(symbol)
        session.commit()
        return {"added": added, "skipped": len(NIFTY50_SYMBOLS) - len(added)}


@router.get("/api/futures")
def get_futures_watchlist() -> dict:
    """Lazily seeds a row for each of the module's known indices
    (app.selection.contracts.KNOWN_INDICES) the first time this is called
    — there's no free-form "add a symbol" flow like equity's watchlist,
    since the Futures module only ever supports this fixed index list."""
    from app.selection.contracts import KNOWN_INDICES

    with get_session() as session:
        config = get_runtime_config(session)
        existing_names = {row.index_name for row in session.exec(select(FuturesIndexWatchlist)).all()}
        for index_name in KNOWN_INDICES:
            if index_name not in existing_names:
                session.add(FuturesIndexWatchlist(index_name=index_name))
        session.commit()

        # Re-query rather than reuse the objects above — commit() expires
        # every attribute on every object the session is tracking (SQLAlchemy's
        # default expire_on_commit), and model_dump() below doesn't trigger
        # SQLModel's lazy-reload, so a fresh select() after commit is what
        # actually returns populated rows.
        by_name = {row.index_name: row for row in session.exec(select(FuturesIndexWatchlist)).all()}
        active_tokens = {row.instrument_token for row in session.exec(select(ActiveInstrument)).all()}
        open_position_symbols = {
            (p.tradingsymbol, p.exchange)
            for p in session.exec(select(Position).where(Position.status == "OPEN")).all()
        }
        rows = [by_name[name] for name in KNOWN_INDICES]
        return {
            "futures_enabled": config.futures_enabled,
            "futures_rollover_days_before_expiry": config.futures_rollover_days_before_expiry,
            "indices": [
                {
                    **row.model_dump(),
                    "active": row.instrument_token in active_tokens,
                    "has_open_position": (row.tradingsymbol, "NFO") in open_position_symbols if row.tradingsymbol else False,
                }
                for row in rows
            ],
        }


@router.post("/api/futures/{index_name}/toggle")
def toggle_futures_index(index_name: str) -> FuturesIndexWatchlist:
    with get_session() as session:
        row = session.get(FuturesIndexWatchlist, index_name)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Unknown index {index_name!r}")
        row.enabled = not row.enabled
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


def _options_index_aggregates(positions: list[dict]) -> dict:
    """Portfolio-level Greeks/premium stats for one index's open option
    positions (section 8's "Greeks exposure / average premium paid /
    average IV at entry" ask) — None for a field entirely once no position
    has it populated (e.g. every position opened before entry Greeks
    existed), rather than a misleading 0.0."""
    ivs = [p["entry_iv"] for p in positions if p["entry_iv"] is not None]
    deltas = [(p["entry_delta"], p["quantity"]) for p in positions if p["entry_delta"] is not None]
    return {
        "avg_entry_premium": (sum(p["entry_price"] for p in positions) / len(positions)) if positions else None,
        "avg_entry_iv": (sum(ivs) / len(ivs)) if ivs else None,
        "portfolio_delta_exposure": (sum(delta * qty for delta, qty in deltas)) if deltas else None,
    }


@router.get("/api/options")
def get_options_watchlist() -> dict:
    """Same lazy-seeding convention as /api/futures. has_open_position/
    open_positions are keyed off Position.underlying_tradingsymbol, not
    tradingsymbol — an option position's own tradingsymbol is the CE/PE
    contract actually bought, not the index's signal instrument, and
    unlike Futures/equity an index can have several option positions open
    at once (one per strategy that fired)."""
    from app.selection.contracts import KNOWN_INDICES

    with get_session() as session:
        config = get_runtime_config(session)
        existing_names = {row.index_name for row in session.exec(select(OptionsIndexWatchlist)).all()}
        for index_name in KNOWN_INDICES:
            if index_name not in existing_names:
                session.add(OptionsIndexWatchlist(index_name=index_name))
        session.commit()

        by_name = {row.index_name: row for row in session.exec(select(OptionsIndexWatchlist)).all()}
        active_tokens = {row.instrument_token for row in session.exec(select(ActiveInstrument)).all()}
        open_by_signal: dict[str, list[dict]] = {}
        for p in session.exec(select(Position).where(Position.status == "OPEN")).all():
            if p.underlying_tradingsymbol:
                open_by_signal.setdefault(p.underlying_tradingsymbol, []).append(
                    {
                        "tradingsymbol": p.tradingsymbol,
                        "strategy_name": p.strategy_name,
                        "direction": p.direction,
                        "quantity": p.quantity,
                        "entry_price": p.entry_price,
                        "entry_iv": p.entry_iv,
                        "entry_delta": p.entry_delta,
                        "entry_gamma": p.entry_gamma,
                        "entry_theta": p.entry_theta,
                        "entry_vega": p.entry_vega,
                    }
                )

        rows = [by_name[name] for name in KNOWN_INDICES]
        indices = []
        for row in rows:
            positions = open_by_signal.get(row.signal_tradingsymbol, []) if row.signal_tradingsymbol else []
            indices.append(
                {
                    **row.model_dump(),
                    "active": row.signal_instrument_token in active_tokens if row.signal_instrument_token else False,
                    "open_positions": positions,
                    **_options_index_aggregates(positions),
                }
            )

        return {
            "options_enabled": config.options_enabled,
            "options_strike_selection": config.options_strike_selection,
            "options_strike_offset": config.options_strike_offset,
            "options_expiry_preference": config.options_expiry_preference,
            "options_rollover_days_before_expiry": config.options_rollover_days_before_expiry,
            "options_target_delta": config.options_target_delta,
            "indices": indices,
        }


@router.post("/api/options/{index_name}/toggle")
def toggle_options_index(index_name: str) -> OptionsIndexWatchlist:
    with get_session() as session:
        row = session.get(OptionsIndexWatchlist, index_name)
        if row is None:
            raise HTTPException(status_code=404, detail=f"Unknown index {index_name!r}")
        row.enabled = not row.enabled
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


@router.get("/api/selection/status")
def get_selection_status() -> dict:
    with get_session() as session:
        config = get_runtime_config(session)
        watchlist_rows = session.exec(select(WatchlistInstrument)).all()
        enabled_count = sum(1 for row in watchlist_rows if row.enabled)
        active_rows = session.exec(select(ActiveInstrument)).all()

        active = []
        for row in active_rows:
            has_open_position = (
                session.exec(
                    select(Position).where(
                        Position.tradingsymbol == row.tradingsymbol,
                        Position.exchange == row.exchange,
                        Position.status == "OPEN",
                    )
                ).first()
                is not None
            )
            active.append(
                {
                    "tradingsymbol": row.tradingsymbol,
                    "exchange": row.exchange,
                    "promoted_at": row.promoted_at,
                    "promoted_by_strategy": row.promoted_by_strategy,
                    "last_screened_at": row.last_screened_at,
                    "last_avg_volume": row.last_avg_volume,
                    "last_atr_pct": row.last_atr_pct,
                    "has_open_position": has_open_position,
                    "last_decision": row.last_decision,
                    "last_decision_detail": row.last_decision_detail,
                }
            )

        last_summary = session.exec(
            select(EventLog)
            .where(EventLog.event_type == "SELECTION_CYCLE_SUMMARY")
            .order_by(EventLog.created_at.desc())
        ).first()

        return {
            "auto_select_enabled": config.auto_select_enabled,
            "watchlist_count": len(watchlist_rows),
            "watchlist_enabled_count": enabled_count,
            "max_concurrent_instruments": config.max_concurrent_instruments,
            "available_slots": max(0, config.max_concurrent_instruments - len(active_rows)),
            "active": active,
            "last_cycle": (
                {"created_at": last_summary.created_at, "message": last_summary.message} if last_summary else None
            ),
        }


@router.get("/api/learning/export.csv")
def export_trade_dataset() -> Response:
    from app.learning.trade_export import build_trade_csv

    with get_session() as session:
        csv_text, filename = build_trade_csv(session)
    return Response(
        content=csv_text,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@router.post("/api/learning/analyze-now")
def run_ai_analysis_now() -> dict:
    from app.learning.pipeline import run_analysis

    with get_session() as session:
        run = run_analysis(session, trigger="manual")
        return {
            "run_id": run.id,
            "status": run.status,
            "provider_used": run.provider_used,
            "model_used": run.model_used,
            "recommendations_created": run.recommendations_created,
            "error": run.error,
        }


@router.get("/api/learning/runs")
def get_analysis_runs(limit: int = 20) -> list[AnalysisRun]:
    with get_session() as session:
        return session.exec(select(AnalysisRun).order_by(AnalysisRun.started_at.desc()).limit(limit)).all()


@router.get("/api/learning/recommendations")
def get_recommendations(
    status: Optional[str] = None,
    category: Optional[str] = None,
    priority: Optional[str] = None,
    sort: str = "created_at_desc",
    limit: int = 100,
) -> list[Recommendation]:
    with get_session() as session:
        query = select(Recommendation)
        if status is not None:
            query = query.where(Recommendation.status == status)
        if category is not None:
            query = query.where(Recommendation.category == category)
        if priority is not None:
            query = query.where(Recommendation.priority == priority)

        from sqlalchemy import case

        priority_rank = case((Recommendation.priority == "High", 0), (Recommendation.priority == "Medium", 1), else_=2)
        sort_columns = {
            "created_at_desc": Recommendation.created_at.desc(),
            "created_at_asc": Recommendation.created_at.asc(),
            "confidence_desc": Recommendation.confidence.desc(),
            "priority_desc": priority_rank.asc(),
        }
        query = query.order_by(sort_columns.get(sort, Recommendation.created_at.desc())).limit(limit)
        return session.exec(query).all()


class RecommendationStatusUpdate(BaseModel):
    status: str
    notes: Optional[str] = None


@router.post("/api/learning/recommendations/{recommendation_id}/status")
def update_recommendation_status(recommendation_id: int, body: RecommendationStatusUpdate) -> Recommendation:
    if body.status not in {"new", "approved", "rejected", "implemented", "archived"}:
        raise HTTPException(status_code=400, detail=f"Unknown status '{body.status}'")
    with get_session() as session:
        row = session.get(Recommendation, recommendation_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Recommendation not found")
        row.status = body.status
        if body.notes is not None:
            row.notes = body.notes
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


class RecommendationPromptUpdate(BaseModel):
    markdown_prompt: str
    note: Optional[str] = None


@router.post("/api/learning/recommendations/{recommendation_id}/prompt")
def update_recommendation_prompt(recommendation_id: int, body: RecommendationPromptUpdate) -> Recommendation:
    with get_session() as session:
        row = session.get(Recommendation, recommendation_id)
        if row is None:
            raise HTTPException(status_code=404, detail="Recommendation not found")
        revisions = json.loads(row.prompt_revisions) if row.prompt_revisions else []
        revisions.append({"edited_at": datetime.utcnow().isoformat(), "text": row.markdown_prompt, "note": body.note})
        row.prompt_revisions = json.dumps(revisions)
        row.markdown_prompt = body.markdown_prompt
        session.add(row)
        session.commit()
        session.refresh(row)
        return row


class LearningCredentialsUpdate(BaseModel):
    openrouter_api_key: Optional[str] = None
    groq_api_key: Optional[str] = None
    gemini_api_key: Optional[str] = None


@router.get("/api/learning/credentials")
def get_learning_credentials_status() -> dict:
    from app.learning.secrets import configured_status

    with get_session() as session:
        return configured_status(session)


@router.post("/api/learning/credentials")
def update_learning_credentials(body: LearningCredentialsUpdate) -> dict:
    from app.learning.secrets import SecretsError, configured_status, set_provider_key

    updates = {
        "openrouter": body.openrouter_api_key,
        "groq": body.groq_api_key,
        "gemini": body.gemini_api_key,
    }
    with get_session() as session:
        try:
            for provider, raw_key in updates.items():
                if raw_key is not None:  # omitted field == leave this provider's key untouched
                    set_provider_key(session, provider, raw_key)
        except SecretsError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return configured_status(session)


def _dashboard_snapshot() -> dict:
    return jsonable_encoder(
        {
            "status": get_status(),
            "positions": get_positions(),
            "pnl": get_pnl(),
            "adaptive": get_adaptive(),
            "runner": get_runner_health(),
        }
    )


@router.websocket("/ws")
async def dashboard_ws(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        while True:
            await websocket.send_json(_dashboard_snapshot())
            await asyncio.sleep(2)
    except WebSocketDisconnect:
        pass
