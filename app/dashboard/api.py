"""Dashboard API routes: Kite login (manual request_token fallback), health,
and the runtime status/positions/P&L/config endpoints the dashboard page
and its WebSocket push both read from.
"""

import asyncio
import math
from datetime import datetime
from typing import Optional

from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel
from sqlmodel import select

from app.adaptive.scoring import compute_all_scores
from app.broker import auth, kite_client
from app.config import InstrumentMode, TradingMode
from app.persistence.db import get_runtime_config, get_session
from app.persistence.models import ActiveInstrument, EventLog, Position, RuntimeConfig, WatchlistInstrument
from app.selection.default_watchlist import NIFTY50_SYMBOLS
from app.strategy.registry import AVAILABLE_STRATEGIES
from paper_trading.simulator import PaperPosition, PaperTradingSimulator

router = APIRouter()
_simulator = PaperTradingSimulator()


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


_VALID_EXCHANGES_BY_INSTRUMENT_MODE = {
    InstrumentMode.EQUITY_INTRADAY: {"NSE", "BSE"},
    InstrumentMode.INDEX_OPTIONS: {"NFO", "BFO"},
    InstrumentMode.FUTURES: {"NFO", "BFO"},
}


def _validate_instrument_consistency(instrument_mode: InstrumentMode, exchange: str, lot_size: int) -> None:
    """Cross-field guard the per-field checks below can't catch: an
    exchange/lot_size that's individually valid but nonsensical for the
    given instrument_mode (e.g. NSE — the cash/equity segment — paired with
    'futures', or lot_size=1 for an F&O contract whose exchange-published
    lot size is essentially never 1). Only enforced when a request actually
    touches instrument_mode/exchange/lot_size (see call site) so an
    unrelated config edit is never blocked by an old, already-saved
    mismatch it isn't even trying to change."""
    valid_exchanges = _VALID_EXCHANGES_BY_INSTRUMENT_MODE[instrument_mode]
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


def _unrealized_pnl(position: Position) -> Optional[float]:
    if position.last_price is None:
        return None
    paper_position = PaperPosition(
        strategy_name=position.strategy_name,
        tradingsymbol=position.tradingsymbol,
        direction=position.direction,
        quantity=position.quantity,
        entry_price=position.entry_price,
        entry_time=position.entry_time,
        stop_loss=position.stop_loss,
        target=position.target,
    )
    return _simulator.mark_to_market(paper_position, position.last_price)


@router.get("/api/positions")
def get_positions() -> dict:
    with get_session() as session:
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
        closed_positions = session.exec(
            select(Position).where(Position.status == "CLOSED").order_by(Position.exit_time.desc()).limit(50)
        ).all()

        return {
            "open": [{**p.model_dump(), "unrealized_pnl": _unrealized_pnl(p)} for p in open_positions],
            "closed": [p.model_dump() for p in closed_positions],
        }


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
        return {
            "watchlist": [
                {**row.model_dump(), "active": row.instrument_token in active_tokens}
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
        row.enabled = not row.enabled
        session.add(row)
        session.commit()
        session.refresh(row)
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
                detail=f"{row.tradingsymbol} is currently active — wait for it to be demoted (or disable auto-select) before removing it",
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
