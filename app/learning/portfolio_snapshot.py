"""Point-in-time portfolio/risk context, bundled alongside the trade CSV
when sending a dataset to the AI (app/learning/pipeline.py) and backing the
dashboard's Learning tab context panel. Deliberately built entirely from
data structures that already exist elsewhere in the app -- open positions
(Position), strategy rankings (WatchlistInstrument/ActiveInstrument's own
last_decision* fields, already written every screening cycle by
app/selection/selector.py), order-book stats (Order/OrderIntent), and
risk-gate rejections/broker latency (EventLog/OrderIntent.broker_latency_ms,
both populated by the small Trade Recorder hooks in app/engine.py,
app/options_engine.py, app/execution/order_executor.py). No new capture
happens here -- this module only aggregates.
"""

from __future__ import annotations

from datetime import datetime, timedelta

from sqlmodel import Session, select

from app.persistence.db import get_runtime_config
from app.persistence.models import ActiveInstrument, EventLog, Order, OrderIntent, Position, WatchlistInstrument


def _regime_label(atr_pct: float | None) -> str:
    if atr_pct is None:
        return "unknown"
    if atr_pct < 1.0:
        return "low_volatility_ranging"
    if atr_pct > 3.0:
        return "high_volatility"
    return "normal_trending"


def _open_positions_section(session: Session) -> dict:
    config = get_runtime_config(session)
    open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
    capital_deployed = sum(p.entry_price * p.quantity for p in open_positions)
    return {
        "count": len(open_positions),
        "capital_deployed": capital_deployed,
        "max_capital_allocated": config.max_capital_allocated,
        "capital_utilization_pct": round(100 * capital_deployed / config.max_capital_allocated, 2)
        if config.max_capital_allocated
        else None,
        "max_concurrent_positions": config.max_concurrent_positions,
        "positions": [
            {
                "strategy_name": p.strategy_name,
                "tradingsymbol": p.tradingsymbol,
                "direction": p.direction,
                "quantity": p.quantity,
                "entry_price": p.entry_price,
                "last_price": p.last_price,
                "mae": p.mae,
                "mfe": p.mfe,
            }
            for p in open_positions
        ],
    }


def _strategy_rankings_section(session: Session) -> list[dict]:
    active = session.exec(select(ActiveInstrument)).all()
    watchlist = session.exec(select(WatchlistInstrument).where(WatchlistInstrument.enabled == True)).all()  # noqa: E712
    rankings = [
        {
            "tradingsymbol": row.tradingsymbol,
            "status": "active",
            "promoted_by_strategy": row.promoted_by_strategy,
            "decision": row.last_decision,
            "decision_detail": row.last_decision_detail,
            "regime": _regime_label(row.last_atr_pct),
        }
        for row in active
    ]
    rankings.extend(
        {
            "tradingsymbol": row.tradingsymbol,
            "status": "watchlist",
            "promoted_by_strategy": None,
            "decision": row.last_decision,
            "decision_detail": row.last_decision_detail,
            "regime": _regime_label(row.last_atr_pct),
        }
        for row in watchlist
    )
    return rankings


def _order_book_section(session: Session, since: datetime) -> dict:
    orders = session.exec(select(Order).where(Order.order_timestamp >= since)).all()
    intents = session.exec(select(OrderIntent).where(OrderIntent.created_at >= since)).all()
    status_counts: dict[str, int] = {}
    for intent in intents:
        status_counts[intent.status] = status_counts.get(intent.status, 0) + 1
    latencies = [i.broker_latency_ms for i in intents if i.broker_latency_ms is not None]
    return {
        "orders_confirmed": len(orders),
        "intent_status_counts": status_counts,
        "broker_latency_ms_avg": round(sum(latencies) / len(latencies), 2) if latencies else None,
        "broker_latency_ms_max": max(latencies) if latencies else None,
    }


def _risk_gate_section(session: Session, since: datetime) -> dict:
    rejections = session.exec(
        select(EventLog).where(EventLog.event_type == "SIGNAL_REJECTED", EventLog.created_at >= since)
    ).all()
    reason_counts: dict[str, int] = {}
    for event in rejections:
        reason_counts[event.message] = reason_counts.get(event.message, 0) + 1
    return {"total_rejections": len(rejections), "rejections_by_reason": reason_counts}


def build_portfolio_snapshot(session: Session, lookback: timedelta = timedelta(days=1)) -> dict:
    since = datetime.utcnow() - lookback
    return {
        "generated_at": datetime.utcnow().isoformat(),
        "lookback_hours": lookback.total_seconds() / 3600,
        "open_positions": _open_positions_section(session),
        "strategy_rankings": _strategy_rankings_section(session),
        "order_book": _order_book_section(session, since),
        "risk_gate": _risk_gate_section(session, since),
    }
