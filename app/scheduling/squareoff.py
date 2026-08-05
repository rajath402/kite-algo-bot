"""Hardcoded safety net, always active regardless of config: closes every
OPEN position (any strategy, any instrument) ahead of the broker's forced
intraday cutoff. Distinct from and independent of the daily-loss circuit
breaker's own square-off in app/engine.py, which is P&L-triggered rather
than time-triggered.

Runs in BOTH paper and live mode. An unclosed paper position at day-end
never gets a net_pnl, which would silently starve Phase 3's adaptive
scoring (app/adaptive/scoring.py) of that day's data — this protects a
real downstream consumer, it isn't cosmetic.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Optional

from sqlmodel import select

from app.alerts.telegram import alert_trade_exit
from app.config import TradingMode
from app.execution.order_executor import OrderExecutor, OrderRequest
from app.persistence.db import get_session
from app.persistence.models import EventLog, Position

logger = logging.getLogger(__name__)


def _broker_net_quantity(kite, tradingsymbol: str, exchange: str) -> int:
    try:
        for p in kite.positions()["net"]:
            if p["tradingsymbol"] == tradingsymbol and p["exchange"] == exchange:
                return abs(p["quantity"])
    except Exception:
        logger.exception("Auto square-off: failed to fetch broker position for %s", tradingsymbol)
    return 0


def close_open_position(
    session, position: Position, executor: Optional[OrderExecutor] = None, reason: str = "squareoff"
) -> tuple[str, Optional[Position]]:
    """Closes a single OPEN position via the OrderExecutor, honoring the same
    "broker is ground truth" rule as the automated end-of-day sweep below: in
    live mode, if the broker already shows flat, marks CLOSED locally without
    placing a redundant order. Returns (outcome, position):
    - "closed": order went through; position is the updated, CLOSED row.
    - "already_flat": broker was already flat; position is the updated row.
    - "failed": the closing order did not go through; position is None and
      the row is left OPEN, untouched.

    Shared by run_auto_squareoff() (the hardcoded end-of-day safety net) and
    the dashboard's manual close-position actions — both need identical
    broker-safety handling, just triggered differently (time vs a click).
    """
    executor = executor or OrderExecutor()
    quantity = position.quantity

    if position.mode == TradingMode.LIVE:
        from app.broker.kite_client import get_kite

        broker_quantity = _broker_net_quantity(get_kite(), position.tradingsymbol, position.exchange)
        if broker_quantity == 0:
            position.status = "CLOSED"
            position.exit_time = datetime.utcnow()
            position.exit_price = position.last_price or position.entry_price
            position.exit_reason = reason
            session.add(position)
            session.commit()
            return "already_flat", position
        quantity = min(quantity, broker_quantity)

    exit_price = position.last_price if position.last_price is not None else position.entry_price
    exit_transaction_type = "SELL" if position.direction == "LONG" else "BUY"
    request = OrderRequest(
        strategy_name=position.strategy_name,
        instrument_mode=position.instrument_mode,
        tradingsymbol=position.tradingsymbol,
        exchange=position.exchange,
        transaction_type=exit_transaction_type,
        quantity=quantity,
        product="MIS",
    )
    closed = executor.close_position(
        session, position, request, mode=position.mode, exit_price=exit_price, exit_time=datetime.utcnow(), reason=reason
    )
    if closed is None:
        return "failed", None
    return "closed", closed


def run_auto_squareoff() -> dict:
    executor = OrderExecutor()
    closed_count = 0
    already_flat_count = 0

    with get_session() as session:
        open_positions = session.exec(select(Position).where(Position.status == "OPEN")).all()
        if not open_positions:
            return {"closed": 0, "already_flat": 0, "attempted": 0}

        for position in open_positions:
            outcome, result = close_open_position(session, position, executor, reason="EOD squareoff")

            if outcome == "already_flat":
                session.add(
                    EventLog(
                        event_type="SQUAREOFF_ALREADY_FLAT_AT_BROKER",
                        message=f"{position.tradingsymbol}: local OPEN position but broker already flat — closed locally without an order",
                    )
                )
                session.commit()
                already_flat_count += 1
            elif outcome == "closed":
                closed_count += 1
                alert_trade_exit(position.strategy_name, position.tradingsymbol, result.net_pnl or 0.0)

        session.add(
            EventLog(
                event_type="AUTO_SQUAREOFF",
                message=f"Squared off {closed_count} position(s), {already_flat_count} already flat at broker, ahead of intraday cutoff",
            )
        )
        session.commit()

    return {"closed": closed_count, "already_flat": already_flat_count, "attempted": len(open_positions)}
