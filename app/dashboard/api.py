"""Dashboard API routes: Kite login (manual request_token fallback), health,
and the runtime status/positions/P&L/config endpoints the dashboard page
and its WebSocket push both read from.
"""

import asyncio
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
from app.persistence.models import EventLog, Position, RuntimeConfig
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

    with get_session() as session:
        config = get_runtime_config(session)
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
                    "score": card.score,
                }
                for name, card in scores.items()
            },
            "recent_switches": [
                {"created_at": event.created_at, "message": event.message} for event in recent_switches
            ],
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
