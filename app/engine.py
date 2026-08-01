"""Ties ingestion, strategies, the Risk Gate, and the Order Executor
together for ONE instrument. Each closed candle triggers one decision pass.

Position ownership rule (per the plan): every strategy with an open
position gets consulted every bar (to decide whether to exit) regardless of
which strategy is currently "active." When RuntimeConfig.auto_select_enabled
is False (the default, legacy single-instrument mode), only the
currently-active strategy is ever asked about a brand-new entry — this is
what lets the user switch strategies at any time without abandoning, or
force-flattening, whatever is already open. When auto_select_enabled is
True (see app/selection/), ANY strategy may open a brand-new entry on this
instrument — whichever fires first owns the resulting position, same
ownership rule as before, just no longer gated to one "active" strategy.

Multiple instruments are handled by running one TradingEngine per
instrument (each its own asyncio task) inside app/runner.py's EnginePool,
sharing the same DB and a single shared RiskGate/rate-limiter — the Risk
Gate's global checks (total capital allocated, max concurrent positions)
naturally stay correct across engines because they're computed from the DB,
not from in-memory state private to one engine. The daily-loss circuit
breaker is deliberately NOT computed here — see
app/execution/circuit_breaker.py, which checks the whole portfolio (every
open position across every instrument) rather than just this engine's own,
since RuntimeConfig.circuit_breaker_tripped is a single shared flag.
"""

from __future__ import annotations

import logging
from datetime import timedelta
from typing import Optional

from sqlmodel import select

from app.adaptive.shadow import ShadowTracker
from app.alerts.telegram import alert_trade_entry, alert_trade_exit
from app.execution import circuit_breaker
from app.execution.order_executor import OrderExecutor, OrderRequest
from app.execution.risk_manager import OpenPositionInfo, RiskGate, RiskLimits
from app.ingestion.candles import CandleStore, Tick
from app.persistence.db import get_runtime_config, get_session
from app.persistence.models import Position, RuntimeConfig
from app.strategy.base import OpenPosition, SignalAction, Strategy
from app.strategy.evaluate import build_snapshot, compute_entry_signal
from app.strategy.indicators import IndicatorEngine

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

            self._update_last_price(session, current_price)
            circuit_breaker.check_and_enforce(session, config, latest.start_time)

            if config.adaptive_mode:
                self.shadow_tracker.reconcile_active_strategy(
                    session, self.tradingsymbol, config.active_strategy, config.instrument_mode, current_price, latest.end_time
                )

            for name, strategy in self.strategies.items():
                position_row = self._open_position_for(session, name)
                # Legacy single-instrument mode only lets the active strategy
                # open new entries; auto-select mode lets any of them try.
                eligible_for_new_entry = config.auto_select_enabled or name == config.active_strategy
                if position_row is None and not eligible_for_new_entry:
                    if config.adaptive_mode:
                        snapshot = build_snapshot(
                            self.indicator_engine, strategy, self.instrument_token, self.tradingsymbol, self.timeframe, candles
                        )
                        self.shadow_tracker.run_bar(
                            session, name, strategy, snapshot, config, self.exchange, self.lot_size, current_price, latest.end_time
                        )
                    continue

                open_position = _to_open_position(position_row) if position_row else None
                signal = compute_entry_signal(
                    self.indicator_engine, strategy, self.instrument_token, self.tradingsymbol, self.timeframe, candles, open_position
                )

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
