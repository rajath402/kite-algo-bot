"""Runs non-active strategies in shadow/paper mode so they build a track
record even while not actively trading — the raw material scoring.py needs
to eventually judge them (see app/adaptive/scoring.py, selector.py).

Deliberately does NOT go through RiskGate.evaluate(): the rate limiter in
there must only meter real broker attempts, and a shadow strategy shouldn't
compete with the real active strategy for one account-wide capital pool.
Sizing here uses only max_capital_per_trade + lot-size rounding instead.
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from app.config import InstrumentMode
from app.persistence.models import RuntimeConfig, ShadowPosition
from app.strategy.base import MarketSnapshot, OpenPosition, SignalAction, Strategy
from paper_trading.simulator import PaperPosition, PaperTradingSimulator


def _to_open_position(row: ShadowPosition) -> OpenPosition:
    return OpenPosition(
        direction=row.direction,
        quantity=row.quantity,
        entry_price=row.entry_price,
        stop_loss=row.stop_loss,
        target=row.target,
    )


class ShadowTracker:
    def __init__(self, simulator: Optional[PaperTradingSimulator] = None):
        self.simulator = simulator or PaperTradingSimulator()
        self._last_active_strategy: dict[str, Optional[str]] = {}

    def run_bar(
        self,
        session: Session,
        strategy_name: str,
        strategy: Strategy,
        snapshot: MarketSnapshot,
        config: RuntimeConfig,
        exchange: str,
        lot_size: int,
        current_price: float,
        timestamp: datetime,
    ) -> None:
        position_row = self._open_position_for(session, strategy_name, snapshot.tradingsymbol)
        open_position = _to_open_position(position_row) if position_row else None
        signal = strategy.on_bar(snapshot, open_position)

        if signal.action == SignalAction.HOLD:
            return

        if signal.action in (SignalAction.BUY, SignalAction.SELL) and position_row is None:
            self._open(session, strategy_name, snapshot.tradingsymbol, config, exchange, lot_size, signal, current_price, timestamp)
        elif signal.action == SignalAction.EXIT and position_row is not None:
            self._close(session, position_row, config.instrument_mode, current_price, timestamp)

    def reconcile_active_strategy(
        self,
        session: Session,
        tradingsymbol: str,
        active_strategy: str,
        instrument_mode: InstrumentMode,
        current_price: float,
        timestamp: datetime,
    ) -> None:
        """A strategy going shadow->active shouldn't leave an orphaned shadow
        position sitting open forever — force-close it the moment it
        activates, since from here on the engine tracks it as a real
        position instead."""
        last = self._last_active_strategy.get(tradingsymbol)
        self._last_active_strategy[tradingsymbol] = active_strategy
        if last is None or last == active_strategy:
            return

        open_position = self._open_position_for(session, active_strategy, tradingsymbol)
        if open_position is not None:
            self._close(session, open_position, instrument_mode, current_price, timestamp)

    def _open(
        self,
        session: Session,
        strategy_name: str,
        tradingsymbol: str,
        config: RuntimeConfig,
        exchange: str,
        lot_size: int,
        signal,
        price: float,
        timestamp: datetime,
    ) -> None:
        if price <= 0 or signal.quantity <= 0:
            return
        quantity = min(signal.quantity, int(config.max_capital_per_trade // price))
        quantity = (quantity // lot_size) * lot_size
        if quantity <= 0:
            return

        direction = "LONG" if signal.action == SignalAction.BUY else "SHORT"
        position = ShadowPosition(
            strategy_name=strategy_name,
            instrument_mode=config.instrument_mode,
            tradingsymbol=tradingsymbol,
            exchange=exchange,
            direction=direction,
            quantity=quantity,
            entry_price=price,
            entry_time=timestamp,
            stop_loss=signal.stop_loss,
            target=signal.target,
        )
        session.add(position)
        session.commit()

    def _close(
        self,
        session: Session,
        position_row: ShadowPosition,
        instrument_mode: InstrumentMode,
        price: float,
        timestamp: datetime,
    ) -> None:
        paper_position = PaperPosition(
            strategy_name=position_row.strategy_name,
            tradingsymbol=position_row.tradingsymbol,
            direction=position_row.direction,
            quantity=position_row.quantity,
            entry_price=position_row.entry_price,
            entry_time=position_row.entry_time,
            stop_loss=position_row.stop_loss,
            target=position_row.target,
        )
        closed = self.simulator.close_position(paper_position, price, timestamp, instrument_mode=instrument_mode)

        position_row.exit_price = closed.exit_price
        position_row.exit_time = closed.exit_time
        position_row.status = "CLOSED"
        position_row.gross_pnl = closed.gross_pnl
        position_row.costs = closed.costs
        position_row.net_pnl = closed.net_pnl
        session.add(position_row)
        session.commit()

    def _open_position_for(self, session: Session, strategy_name: str, tradingsymbol: str) -> Optional[ShadowPosition]:
        return session.exec(
            select(ShadowPosition).where(
                ShadowPosition.tradingsymbol == tradingsymbol,
                ShadowPosition.strategy_name == strategy_name,
                ShadowPosition.status == "OPEN",
            )
        ).first()
