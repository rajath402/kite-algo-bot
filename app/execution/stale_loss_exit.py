"""Per-position risk rule, independent of any strategy's own stop-loss or
exit logic: if a position has been continuously underwater (unrealized P&L
< 0) for RuntimeConfig.stale_loss_minutes without yet hitting its stop-loss,
force-close it rather than let it drift indefinitely waiting for either the
stop-loss or the strategy's own exit signal.

Mirrors app/execution/circuit_breaker.py's shape — a portfolio-wide check
called once per bar close, using each Position's own already-fresh
last_price rather than a passed-in current price — but this is a
per-position rule (only the offending positions get closed) rather than a
whole-book trip. Reuses app/scheduling/squareoff.py's close_open_position()
for the actual close, so live-mode broker-quantity reconciliation ("the
broker is ground truth") is identical to every other forced-close path in
this app.

Called from TradingEngine.on_bar_close() BEFORE the per-strategy
exit-signal loop, so a position closed here is already gone (status
CLOSED) by the time that loop looks for it this same bar — no double-exit
races.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from sqlmodel import select

from app.alerts.telegram import alert_trade_exit
from app.persistence.models import EventLog, Position, RuntimeConfig
from app.scheduling.squareoff import close_open_position
from paper_trading.simulator import PaperPosition, PaperTradingSimulator

logger = logging.getLogger(__name__)
_simulator = PaperTradingSimulator()


def _to_paper_position(row: Position) -> PaperPosition:
    return PaperPosition(
        strategy_name=row.strategy_name,
        tradingsymbol=row.tradingsymbol,
        direction=row.direction,
        quantity=row.quantity,
        entry_price=row.entry_price,
        entry_time=row.entry_time,
        stop_loss=row.stop_loss,
        target=row.target,
    )


def check_and_enforce(session, config: RuntimeConfig, as_of: datetime) -> None:
    threshold = timedelta(minutes=config.stale_loss_minutes)

    for position in session.exec(select(Position).where(Position.status == "OPEN")).all():
        if position.last_price is None:
            continue  # never ticked yet — nothing to judge

        unrealized = _simulator.mark_to_market(_to_paper_position(position), position.last_price)

        if unrealized >= 0:
            if position.loss_since is not None:
                position.loss_since = None
                session.add(position)
                session.commit()
            continue

        if position.loss_since is None:
            # Just went underwater — start the clock. Not itself an exit
            # decision, so this update happens regardless of
            # stale_loss_exit_enabled (flipping the toggle mid-loss must not
            # let a stale, pre-toggle timestamp silently trigger an exit).
            position.loss_since = as_of
            session.add(position)
            session.commit()
            continue

        if not config.stale_loss_exit_enabled or as_of - position.loss_since < threshold:
            continue

        _force_exit(session, position, unrealized, as_of - position.loss_since)


def _force_exit(session, position: Position, unrealized: float, underwater_for: timedelta) -> None:
    outcome, closed = close_open_position(session, position, reason="stale-loss exit")

    if outcome == "failed":
        logger.warning("Stale-loss exit: could not close %s — will retry next bar", position.tradingsymbol)
        return

    if outcome == "closed":
        session.add(
            EventLog(
                event_type="STALE_LOSS_EXIT",
                message=(
                    f"{position.tradingsymbol}: closed after {underwater_for} underwater "
                    f"(unrealized {unrealized:.2f}) without hitting its stop-loss"
                ),
            )
        )
        session.commit()
        alert_trade_exit(closed.strategy_name, closed.tradingsymbol, closed.net_pnl or 0.0)
    else:  # "already_flat"
        session.add(
            EventLog(
                event_type="SQUAREOFF_ALREADY_FLAT_AT_BROKER",
                message=f"{position.tradingsymbol}: stale-loss exit found it already flat at the broker",
            )
        )
        session.commit()
