"""Simulated fills from live tick prices, with realistic net P&L.

This is the paper-mode counterpart to whatever eventually places real orders
in live mode: it takes the same entry/exit price a live order would have
gotten (the current tick), and nets out the same charges a live trade would
have paid, so the number on the dashboard is a fair preview of live
performance rather than an optimistic raw price delta.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from app.config import InstrumentMode
from paper_trading.cost_model import CostModel


@dataclass
class PaperPosition:
    strategy_name: str
    tradingsymbol: str
    direction: str  # LONG | SHORT
    quantity: int
    entry_price: float
    entry_time: datetime
    stop_loss: Optional[float] = None
    target: Optional[float] = None

    status: str = "OPEN"  # OPEN | CLOSED
    exit_price: Optional[float] = None
    exit_time: Optional[datetime] = None
    gross_pnl: Optional[float] = None
    costs: Optional[float] = None
    net_pnl: Optional[float] = None


class PaperTradingSimulator:
    def __init__(self, cost_model: CostModel | None = None):
        self.cost_model = cost_model or CostModel()

    def open_position(
        self,
        strategy_name: str,
        tradingsymbol: str,
        direction: str,
        quantity: int,
        entry_price: float,
        entry_time: datetime,
        stop_loss: Optional[float] = None,
        target: Optional[float] = None,
    ) -> PaperPosition:
        return PaperPosition(
            strategy_name=strategy_name,
            tradingsymbol=tradingsymbol,
            direction=direction,
            quantity=quantity,
            entry_price=entry_price,
            entry_time=entry_time,
            stop_loss=stop_loss,
            target=target,
        )

    def close_position(
        self,
        position: PaperPosition,
        exit_price: float,
        exit_time: datetime,
        instrument_mode: InstrumentMode = InstrumentMode.EQUITY_INTRADAY,
    ) -> PaperPosition:
        if position.status == "CLOSED":
            raise ValueError("position is already closed")

        buy_value, sell_value = self._leg_values(position, exit_price)
        charges = self.cost_model.compute(buy_value, sell_value, instrument_mode=instrument_mode)

        if position.direction == "LONG":
            gross_pnl = (exit_price - position.entry_price) * position.quantity
        else:
            gross_pnl = (position.entry_price - exit_price) * position.quantity

        position.exit_price = exit_price
        position.exit_time = exit_time
        position.status = "CLOSED"
        position.gross_pnl = gross_pnl
        position.costs = charges.total
        position.net_pnl = gross_pnl - charges.total
        return position

    def mark_to_market(self, position: PaperPosition, last_price: float) -> float:
        """Unrealized gross P&L for an OPEN position at the current tick —
        used for the dashboard's live P&L display, not a real close."""
        if position.direction == "LONG":
            return (last_price - position.entry_price) * position.quantity
        return (position.entry_price - last_price) * position.quantity

    @staticmethod
    def _leg_values(position: PaperPosition, exit_price: float) -> tuple[float, float]:
        entry_value = position.entry_price * position.quantity
        exit_value = exit_price * position.quantity
        if position.direction == "LONG":
            return entry_value, exit_value  # buy to open, sell to close
        return exit_value, entry_value  # sell to open (short), buy to cover
