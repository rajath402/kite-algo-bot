"""Portfolio-wide daily-loss circuit breaker.

Previously lived as private methods on TradingEngine, scoped to that
engine's own instrument's unrealized P&L (see git history / the old
engine.py docstring) — which the engine's own comments already flagged as
wrong once more than one TradingEngine runs concurrently (app/runner.py's
EnginePool), since RuntimeConfig.circuit_breaker_tripped is a single shared
flag: an instrument-scoped trip decision could miss a portfolio-wide loss,
and a trip would only square off the triggering engine's own instrument.

check_and_enforce() fixes both: it looks at every OPEN Position across every
instrument, and on trip, closes all of them. It takes no `current_price`
parameter — unrealized P&L is computed from each Position's own
already-fresh `last_price` column (set independently by every engine's own
_update_last_price on its own bar closes, exactly the pattern
app/dashboard/api.py::_unrealized_pnl already uses for the dashboard) — so
it's safe to call from any engine's bar close regardless of which
instrument just ticked. asyncio is single-threaded and each bar-close runs
to completion before the next tick is processed, so no locking is needed
even though several engines all call into this same function.
"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlmodel import select

from app.alerts.telegram import alert_circuit_breaker_triggered, alert_trade_exit
from app.execution.order_executor import OrderExecutor, OrderRequest
from app.persistence.models import EventLog, Position, RuntimeConfig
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
    today = as_of.date().isoformat()
    if config.circuit_breaker_tripped and config.circuit_breaker_tripped_on == today:
        return  # already tripped today, nothing new to do
    if config.circuit_breaker_tripped and config.circuit_breaker_tripped_on != today:
        _reset(session, config)  # new trading day

    open_positions = list(session.exec(select(Position).where(Position.status == "OPEN")).all())
    realized_today = _realized_pnl_today(session, today)

    unrealized = 0.0
    stale_position_count = 0
    for position in open_positions:
        if position.last_price is None:
            # Just-promoted/never-ticked position — excluded rather than
            # guessed at, mirroring /api/pnl's stale_unrealized_count.
            stale_position_count += 1
            continue
        unrealized += _simulator.mark_to_market(_to_paper_position(position), position.last_price)

    total_pnl_today = realized_today + unrealized

    if total_pnl_today <= -abs(config.daily_loss_limit):
        _trip(session, config, total_pnl_today, open_positions, stale_position_count, as_of)


def _trip(session, config, total_pnl_today, open_positions, stale_position_count, as_of) -> None:
    config.circuit_breaker_tripped = True
    config.circuit_breaker_tripped_on = as_of.date().isoformat()
    session.add(config)
    session.add(
        EventLog(
            event_type="CIRCUIT_BREAKER_TRIGGERED",
            message=f"Daily loss limit breached: {total_pnl_today:.2f} <= -{config.daily_loss_limit}",
            payload=str(
                {
                    "total_pnl_today": total_pnl_today,
                    "open_positions": len(open_positions),
                    "stale_positions_excluded": stale_position_count,
                }
            ),
        )
    )
    session.commit()
    logger.warning(
        "CIRCUIT BREAKER TRIPPED — squaring off %d open position(s) across all instruments", len(open_positions)
    )
    alert_circuit_breaker_triggered(total_pnl_today, len(open_positions))

    executor = OrderExecutor()
    for position_row in open_positions:
        exit_price = position_row.last_price if position_row.last_price is not None else position_row.entry_price
        exit_transaction_type = "SELL" if position_row.direction == "LONG" else "BUY"
        request = OrderRequest(
            strategy_name=position_row.strategy_name,
            instrument_mode=position_row.instrument_mode,
            tradingsymbol=position_row.tradingsymbol,
            exchange=position_row.exchange,
            transaction_type=exit_transaction_type,
            quantity=position_row.quantity,
            product="MIS",
        )
        closed = executor.close_position(
            session, position_row, request, mode=config.trading_mode, exit_price=exit_price, exit_time=as_of,
            reason="circuit breaker tripped",
        )
        if closed is not None:
            alert_trade_exit(position_row.strategy_name, position_row.tradingsymbol, closed.net_pnl or 0.0)


def _reset(session, config: RuntimeConfig) -> None:
    config.circuit_breaker_tripped = False
    config.circuit_breaker_tripped_on = None
    session.add(config)
    session.commit()


def _realized_pnl_today(session, today: str) -> float:
    closed = session.exec(select(Position).where(Position.status == "CLOSED")).all()
    return sum(p.net_pnl or 0.0 for p in closed if p.exit_time and p.exit_time.date().isoformat() == today)
