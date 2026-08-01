"""Ties ingestion, strategies, the Risk Gate, and the Order Executor
together for ONE instrument. Each closed candle triggers one decision pass.

Position ownership rule (per the plan): every strategy with an open
position gets consulted every bar (to decide whether to exit) regardless of
which strategy is currently "active." Only the currently-active strategy is
ever asked about a brand-new entry. This is what lets the user switch
strategies at any time without abandoning — or force-flattening — whatever
is already open.

Multiple instruments are handled by running one TradingEngine per
instrument (each its own asyncio task) sharing the same DB — the Risk
Gate's global checks (total capital allocated, max concurrent positions)
naturally stay correct across engines because they're computed from the DB,
not from in-memory state private to one engine. The one thing this doesn't
handle yet is folding another instrument's unrealized P&L into this
engine's circuit-breaker check — fine for the Phase 1 MVP's single/dual
large-cap-stock scope, but worth revisiting before running many instruments
at once.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlmodel import select

from app.adaptive.shadow import ShadowTracker
from app.alerts.telegram import alert_circuit_breaker_triggered, alert_trade_entry, alert_trade_exit
from app.execution.order_executor import OrderExecutor, OrderRequest
from app.execution.risk_manager import OpenPositionInfo, RiskGate, RiskLimits
from app.ingestion.candles import CandleStore, Tick
from app.persistence.db import get_runtime_config, get_session
from app.persistence.models import EventLog, Position, RuntimeConfig
from app.strategy.base import MarketSnapshot, OpenPosition, SignalAction, Strategy
from app.strategy.indicators import IndicatorEngine
from paper_trading.simulator import PaperPosition, PaperTradingSimulator

logger = logging.getLogger(__name__)


def _to_open_position(row: Position) -> OpenPosition:
    return OpenPosition(
        direction=row.direction,
        quantity=row.quantity,
        entry_price=row.entry_price,
        stop_loss=row.stop_loss,
        target=row.target,
    )


def _to_risk_limits(config: RuntimeConfig) -> RiskLimits:
    return RiskLimits(
        max_capital_allocated=config.max_capital_allocated,
        max_capital_per_trade=config.max_capital_per_trade,
        max_concurrent_positions=config.max_concurrent_positions,
        circuit_breaker_tripped=config.circuit_breaker_tripped,
        reconciliation_halted=config.reconciliation_halted,
    )


class TradingEngine:
    def __init__(
        self,
        instrument_token: int,
        tradingsymbol: str,
        exchange: str,
        timeframe: timedelta,
        strategies: dict[str, Strategy],
        lot_size: int = 1,
        risk_gate: Optional[RiskGate] = None,
        order_executor: Optional[OrderExecutor] = None,
        shadow_tracker: Optional[ShadowTracker] = None,
    ):
        self.instrument_token = instrument_token
        self.tradingsymbol = tradingsymbol
        self.exchange = exchange
        self.timeframe = timeframe
        self.strategies = strategies
        self.lot_size = lot_size
        self.candle_store = CandleStore()
        self.indicator_engine = IndicatorEngine()
        self.risk_gate = risk_gate or RiskGate()
        self.order_executor = order_executor or OrderExecutor()
        self.shadow_tracker = shadow_tracker or ShadowTracker()
        self.simulator = PaperTradingSimulator()

    def on_tick(self, tick: Tick) -> None:
        closed_candles = self.candle_store.on_tick(tick, [self.timeframe])
        for _ in closed_candles:
            self.on_bar_close()

    def on_bar_close(self) -> None:
        candles = self.candle_store.history(self.instrument_token, self.timeframe)
        if not candles:
            return
        latest = candles[-1]
        current_price = latest.close

        with get_session() as session:
            config = get_runtime_config(session)

            self._check_circuit_breaker(session, config, current_price, latest.start_time)
            self._update_last_price(session, current_price)

            if config.adaptive_mode:
                self.shadow_tracker.reconcile_active_strategy(
                    session, self.tradingsymbol, config.active_strategy, config.instrument_mode, current_price, latest.end_time
                )

            for name, strategy in self.strategies.items():
                position_row = self._open_position_for(session, name)
                if position_row is None and name != config.active_strategy:
                    if config.adaptive_mode:
                        indicators = self.indicator_engine.compute(
                            self.instrument_token, self.timeframe, candles, strategy.required_indicators
                        )
                        snapshot = MarketSnapshot(
                            self.instrument_token, self.tradingsymbol, self.timeframe, candles, indicators
                        )
                        self.shadow_tracker.run_bar(
                            session, name, strategy, snapshot, config, self.exchange, self.lot_size, current_price, latest.end_time
                        )
                    continue  # only the active strategy considers new entries

                open_position = _to_open_position(position_row) if position_row else None
                indicators = self.indicator_engine.compute(
                    self.instrument_token, self.timeframe, candles, strategy.required_indicators
                )
                snapshot = MarketSnapshot(self.instrument_token, self.tradingsymbol, self.timeframe, candles, indicators)
                signal = strategy.on_bar(snapshot, open_position)

                if signal.action == SignalAction.HOLD:
                    continue

                self._handle_signal(session, config, name, signal, position_row, current_price, latest.end_time)

    def _handle_signal(self, session, config, strategy_name, signal, position_row, price, timestamp) -> None:
        global_open_positions = self._all_open_positions(session)

        if signal.action in (SignalAction.BUY, SignalAction.SELL) and position_row is None:
            decision = self.risk_gate.evaluate(
                signal, price, _to_risk_limits(config), global_open_positions, lot_size=self.lot_size
            )
            if not decision.approved:
                logger.info("Signal rejected for %s: %s", strategy_name, decision.reason)
                return

            request = OrderRequest(
                strategy_name=strategy_name,
                instrument_mode=config.instrument_mode,
                tradingsymbol=self.tradingsymbol,
                exchange=self.exchange,
                transaction_type=signal.action.value,
                quantity=decision.quantity,
                product="MIS",
            )
            opened = self.order_executor.open_position(
                session,
                request,
                mode=config.trading_mode,
                fill_price=price,
                fill_time=timestamp,
                stop_loss=signal.stop_loss,
                target=signal.target,
            )
            if opened is not None:
                alert_trade_entry(strategy_name, self.tradingsymbol, signal.action.value, decision.quantity, price)

        elif signal.action == SignalAction.EXIT and position_row is not None:
            decision = self.risk_gate.evaluate(
                signal, price, _to_risk_limits(config), global_open_positions, lot_size=self.lot_size
            )
            if not decision.approved:
                logger.info("Exit rejected for %s: %s", strategy_name, decision.reason)
                return

            exit_transaction_type = "SELL" if position_row.direction == "LONG" else "BUY"
            request = OrderRequest(
                strategy_name=strategy_name,
                instrument_mode=config.instrument_mode,
                tradingsymbol=self.tradingsymbol,
                exchange=self.exchange,
                transaction_type=exit_transaction_type,
                quantity=position_row.quantity,
                product="MIS",
            )
            closed = self.order_executor.close_position(
                session, position_row, request, mode=config.trading_mode, exit_price=price, exit_time=timestamp
            )
            if closed is not None:
                alert_trade_exit(strategy_name, self.tradingsymbol, closed.net_pnl or 0.0)

    def _check_circuit_breaker(self, session, config: RuntimeConfig, current_price: float, as_of: datetime) -> None:
        today = as_of.date().isoformat()
        if config.circuit_breaker_tripped and config.circuit_breaker_tripped_on == today:
            return  # already tripped today, nothing new to do
        if config.circuit_breaker_tripped and config.circuit_breaker_tripped_on != today:
            self._reset_circuit_breaker(session, config)  # new trading day

        open_positions = self._all_open_positions_for_instrument(session)
        realized_today = self._realized_pnl_today(session, today)
        unrealized = sum(
            self.simulator.mark_to_market(_to_paper_position(p), current_price) for p in open_positions
        )
        total_pnl_today = realized_today + unrealized

        if total_pnl_today <= -abs(config.daily_loss_limit):
            self._trip_circuit_breaker(session, config, total_pnl_today, open_positions, current_price, as_of)

    def _trip_circuit_breaker(self, session, config, total_pnl_today, open_positions, current_price, as_of) -> None:
        config.circuit_breaker_tripped = True
        config.circuit_breaker_tripped_on = as_of.date().isoformat()
        session.add(config)
        session.add(
            EventLog(
                event_type="CIRCUIT_BREAKER_TRIGGERED",
                message=f"Daily loss limit breached: {total_pnl_today:.2f} <= -{config.daily_loss_limit}",
                payload=str({"total_pnl_today": total_pnl_today, "open_positions": len(open_positions)}),
            )
        )
        session.commit()
        logger.warning("CIRCUIT BREAKER TRIPPED — squaring off %d open position(s)", len(open_positions))
        alert_circuit_breaker_triggered(total_pnl_today, len(open_positions))

        for position_row in open_positions:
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
            closed = self.order_executor.close_position(
                session, position_row, request, mode=config.trading_mode, exit_price=current_price, exit_time=as_of
            )
            if closed is not None:
                alert_trade_exit(position_row.strategy_name, position_row.tradingsymbol, closed.net_pnl or 0.0)

    def _reset_circuit_breaker(self, session, config: RuntimeConfig) -> None:
        config.circuit_breaker_tripped = False
        config.circuit_breaker_tripped_on = None
        session.add(config)
        session.commit()

    def _update_last_price(self, session, current_price: float) -> None:
        open_positions = self._all_open_positions_for_instrument(session)
        for position_row in open_positions:
            position_row.last_price = current_price
            session.add(position_row)
        if open_positions:
            session.commit()

    def _open_position_for(self, session, strategy_name: str) -> Optional[Position]:
        return session.exec(
            select(Position).where(
                Position.tradingsymbol == self.tradingsymbol,
                Position.strategy_name == strategy_name,
                Position.status == "OPEN",
            )
        ).first()

    def _all_open_positions_for_instrument(self, session) -> list[Position]:
        return list(
            session.exec(
                select(Position).where(Position.tradingsymbol == self.tradingsymbol, Position.status == "OPEN")
            ).all()
        )

    def _all_open_positions(self, session) -> list[OpenPositionInfo]:
        rows = session.exec(select(Position).where(Position.status == "OPEN")).all()
        return [OpenPositionInfo(capital_deployed=row.entry_price * row.quantity) for row in rows]

    def _realized_pnl_today(self, session, today: str) -> float:
        closed = session.exec(select(Position).where(Position.status == "CLOSED")).all()
        return sum(p.net_pnl or 0.0 for p in closed if p.exit_time and p.exit_time.date().isoformat() == today)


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
