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

import json
import logging
from datetime import timedelta
from typing import Optional

from sqlmodel import select

from app.adaptive.shadow import ShadowTracker
from app.alerts.telegram import alert_trade_entry, alert_trade_exit
from app.config import InstrumentMode
from app.execution import circuit_breaker, holding_period_exit, stale_loss_exit
from app.execution.order_executor import OrderExecutor, OrderRequest
from app.execution.risk_manager import OpenPositionInfo, RiskGate, RiskLimits
from app.ingestion.candles import CandleStore, Tick
from app.instruments.profile import INSTRUMENT_PROFILES
from app.learning.context import serialize_indicators
from app.persistence.db import get_runtime_config, get_session
from app.persistence.models import EventLog, Position, RuntimeConfig
from app.strategy.base import OpenPosition, SignalAction, Strategy
from app.strategy.evaluate import build_snapshot, compute_entry_signal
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
        entry_time=row.entry_time,
    )


def _to_paper_position(row: Position) -> PaperPosition:
    """Minimal PaperPosition for mark_to_market() — only direction/entry_price/
    quantity are actually read, but built fully to match the convention every
    other close_position()-adjacent call site already uses."""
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


def risk_pool_scope(config: RuntimeConfig, instrument_mode: InstrumentMode) -> Optional[InstrumentMode]:
    """Whether `instrument_mode` has its own isolated risk pool right now.

    Returns None ("no isolation — use the single portfolio-wide pool,"
    exactly today's behavior) unless that mode's own
    futures_max_*/options_max_* override is set on RuntimeConfig, in which
    case it returns instrument_mode itself. Callers pass this same
    resolved value into BOTH _to_risk_limits() (to pick override vs. global
    limits) and all_open_positions_info() (to filter which positions count
    against that pool) — keeping the two in lockstep is what makes an
    isolated pool's accounting self-consistent."""
    if instrument_mode == InstrumentMode.FUTURES:
        isolated = config.futures_max_capital_allocated is not None or config.futures_max_concurrent_positions is not None
    elif instrument_mode == InstrumentMode.INDEX_OPTIONS:
        isolated = config.options_max_capital_allocated is not None or config.options_max_concurrent_positions is not None
    else:
        isolated = False
    return instrument_mode if isolated else None


def _to_risk_limits(config: RuntimeConfig, scope: Optional[InstrumentMode] = None) -> RiskLimits:
    if scope == InstrumentMode.FUTURES:
        max_capital_allocated = (
            config.futures_max_capital_allocated if config.futures_max_capital_allocated is not None else config.max_capital_allocated
        )
        max_concurrent_positions = (
            config.futures_max_concurrent_positions
            if config.futures_max_concurrent_positions is not None
            else config.max_concurrent_positions
        )
    elif scope == InstrumentMode.INDEX_OPTIONS:
        max_capital_allocated = (
            config.options_max_capital_allocated if config.options_max_capital_allocated is not None else config.max_capital_allocated
        )
        max_concurrent_positions = (
            config.options_max_concurrent_positions
            if config.options_max_concurrent_positions is not None
            else config.max_concurrent_positions
        )
    else:
        max_capital_allocated, max_concurrent_positions = config.max_capital_allocated, config.max_concurrent_positions

    return RiskLimits(
        max_capital_allocated=max_capital_allocated,
        max_capital_per_trade=config.max_capital_per_trade,
        max_concurrent_positions=max_concurrent_positions,
        circuit_breaker_tripped=config.circuit_breaker_tripped,
        reconciliation_halted=config.reconciliation_halted,
    )


def resolve_risk_per_trade_pct(config: RuntimeConfig, instrument_mode: InstrumentMode) -> Optional[float]:
    """None means "no risk-based sizing for this mode — capital-cap-only
    sizing, exactly today's behavior" (see RiskGate.evaluate). Falls back
    to InstrumentProfile.default_risk_per_trade_pct (None for every mode
    today) once RuntimeConfig's own risk_per_trade_pct/futures_risk_per_trade_pct/
    options_risk_per_trade_pct override is unset."""
    if instrument_mode == InstrumentMode.FUTURES:
        override = config.futures_risk_per_trade_pct
    elif instrument_mode == InstrumentMode.INDEX_OPTIONS:
        override = config.options_risk_per_trade_pct
    else:
        override = config.risk_per_trade_pct
    if override is not None:
        return override
    return INSTRUMENT_PROFILES[instrument_mode].default_risk_per_trade_pct


def apply_trailing_stop_update(session, position_row: Position, new_stop: float) -> None:
    """A HOLD signal carrying a non-None stop_loss (see
    app/strategy/trailing_stop.py) means "trail this position's stop to
    this value" — not a trade, so no RiskGate or OrderExecutor involvement,
    just a DB update. Shared by TradingEngine and OptionsTradingEngine so
    both apply it identically."""
    position_row.stop_loss = new_stop
    session.add(position_row)
    session.commit()


def all_open_positions_info(session, scope: Optional[InstrumentMode] = None) -> list[OpenPositionInfo]:
    """Capital-deployed snapshot for RiskGate — every OPEN Position by
    default (scope=None: RiskGate's caps are shared across the whole
    account, today's exact behavior), or only OPEN Positions of `scope`'s
    own instrument_mode once that mode has an isolated pool (see
    risk_pool_scope above). Instrument-agnostic in terms of what it reads
    off each row (Position rows carry their own entry_price/quantity in
    whatever terms they were actually traded in — premium×contracts for an
    options position, price×shares for equity), so app/options_engine.py
    reuses this directly rather than re-deriving it."""
    query = select(Position).where(Position.status == "OPEN")
    if scope is not None:
        query = query.where(Position.instrument_mode == scope)
    rows = session.exec(query).all()
    return [OpenPositionInfo(capital_deployed=row.entry_price * row.quantity) for row in rows]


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
        strategies_always_eligible: bool = False,
        instrument_mode: InstrumentMode = InstrumentMode.EQUITY_INTRADAY,
    ):
        self.instrument_token = instrument_token
        self.tradingsymbol = tradingsymbol
        self.exchange = exchange
        self.timeframe = timeframe
        self.strategies = strategies
        self.lot_size = lot_size
        # This engine's OWN instrument mode — NOT necessarily
        # config.instrument_mode, which is a single global field for the
        # legacy single-instrument selector and has no relationship to
        # which module (equity auto-select / Futures / Options) actually
        # built THIS engine. Used to tag every Position this engine opens
        # (so CostModel picks the right charge-rate preset) and to resolve
        # this engine's risk-pool scope (see risk_pool_scope above). Set by
        # whichever module builds this engine (app/runner.py's
        # _make_engine); defaulting to EQUITY_INTRADAY reproduces the
        # legacy/equity-auto-select behavior exactly for every existing caller.
        self.instrument_mode = instrument_mode
        # Legacy single-instrument mode gates new entries to config.active_strategy
        # (equity's own toggle) or config.auto_select_enabled — neither means
        # anything for an engine built by the Futures/Options modules, whose
        # own enable flags already decided this engine should exist and every
        # one of its strategies should be free to compete for entries. Set by
        # whichever module builds this engine (see app/runner.py's
        # _apply_futures_decision and the equivalent for Options); False
        # preserves the original equity/legacy behavior exactly.
        self.strategies_always_eligible = strategies_always_eligible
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
            stale_loss_exit.check_and_enforce(session, config, latest.start_time)
            holding_period_exit.check_and_enforce(session, config, latest.start_time)

            if config.adaptive_mode:
                self.shadow_tracker.reconcile_active_strategy(
                    session, self.tradingsymbol, config.active_strategy, config.instrument_mode, current_price, latest.end_time
                )

            entry_candidates = []  # (name, signal, snapshot) for strategies wanting a fresh entry this bar
            for name, strategy in self.strategies.items():
                position_row = self._open_position_for(session, name)
                # Legacy single-instrument mode only lets the active strategy
                # open new entries; auto-select mode (or a Futures/Options
                # engine, via strategies_always_eligible) lets any of them try.
                eligible_for_new_entry = (
                    self.strategies_always_eligible or config.auto_select_enabled or name == config.active_strategy
                )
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
                signal, snapshot = compute_entry_signal(
                    self.indicator_engine, strategy, self.instrument_token, self.tradingsymbol, self.timeframe, candles, open_position
                )

                if signal.action == SignalAction.HOLD:
                    if position_row is not None and signal.stop_loss is not None:
                        apply_trailing_stop_update(session, position_row, signal.stop_loss)
                    continue

                if position_row is None and signal.action in (SignalAction.BUY, SignalAction.SELL):
                    # A fresh entry, not yet acted on: when auto-select/
                    # strategies_always_eligible lets every strategy compete
                    # for new entries on the same symbol, multiple can agree
                    # on the same bar. Deferred so only the single most
                    # suitable one (see below) actually opens a position,
                    # instead of each independently opening its own.
                    entry_candidates.append((name, signal, snapshot))
                    continue

                self._handle_signal(session, config, name, signal, position_row, current_price, latest.end_time, snapshot)

            if entry_candidates and not self._all_open_positions_for_instrument(session):
                # Fixed priority order -- self.strategies' own iteration
                # order, the same tie-break app/selection/selector.py's
                # fired_strategies[0] already uses to pick an "owner" -- so
                # exactly one position opens even if several strategies fired
                # together. The rest get another chance next bar if the slot
                # is still open.
                name, signal, snapshot = entry_candidates[0]
                self._handle_signal(session, config, name, signal, None, current_price, latest.end_time, snapshot)

    def _handle_signal(self, session, config, strategy_name, signal, position_row, price, timestamp, snapshot=None) -> None:
        scope = risk_pool_scope(config, self.instrument_mode)
        global_open_positions = self._all_open_positions(session, scope)

        if signal.action in (SignalAction.BUY, SignalAction.SELL) and position_row is None:
            decision = self.risk_gate.evaluate(
                signal,
                price,
                _to_risk_limits(config, scope),
                global_open_positions,
                lot_size=self.lot_size,
                risk_per_trade_pct=resolve_risk_per_trade_pct(config, self.instrument_mode),
            )
            if not decision.approved:
                logger.info("Signal rejected for %s: %s", strategy_name, decision.reason)
                session.add(
                    EventLog(
                        event_type="SIGNAL_REJECTED",
                        message=decision.reason,
                        payload=json.dumps(
                            {"strategy_name": strategy_name, "tradingsymbol": self.tradingsymbol, "action": signal.action.value}
                        ),
                    )
                )
                session.commit()
                return

            request = OrderRequest(
                strategy_name=strategy_name,
                instrument_mode=self.instrument_mode,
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
                reason=signal.reason,
                entry_context=serialize_indicators(snapshot) if snapshot is not None else None,
            )
            if opened is not None:
                alert_trade_entry(strategy_name, self.tradingsymbol, signal.action.value, decision.quantity, price)

        elif signal.action == SignalAction.EXIT and position_row is not None:
            decision = self.risk_gate.evaluate(
                signal, price, _to_risk_limits(config, scope), global_open_positions, lot_size=self.lot_size
            )
            if not decision.approved:
                logger.info("Exit rejected for %s: %s", strategy_name, decision.reason)
                session.add(
                    EventLog(
                        event_type="SIGNAL_REJECTED",
                        message=decision.reason,
                        payload=json.dumps(
                            {"strategy_name": strategy_name, "tradingsymbol": self.tradingsymbol, "action": signal.action.value}
                        ),
                    )
                )
                session.commit()
                return

            exit_transaction_type = "SELL" if position_row.direction == "LONG" else "BUY"
            request = OrderRequest(
                strategy_name=strategy_name,
                instrument_mode=self.instrument_mode,
                tradingsymbol=self.tradingsymbol,
                exchange=self.exchange,
                transaction_type=exit_transaction_type,
                quantity=position_row.quantity,
                product="MIS",
            )
            closed = self.order_executor.close_position(
                session, position_row, request, mode=config.trading_mode, exit_price=price, exit_time=timestamp,
                reason=signal.reason,
            )
            if closed is not None:
                alert_trade_exit(strategy_name, self.tradingsymbol, closed.net_pnl or 0.0)

    def _update_last_price(self, session, current_price: float) -> None:
        open_positions = self._all_open_positions_for_instrument(session)
        simulator = PaperTradingSimulator()
        for position_row in open_positions:
            position_row.last_price = current_price
            unrealized = simulator.mark_to_market(_to_paper_position(position_row), current_price)
            position_row.mfe = unrealized if position_row.mfe is None else max(position_row.mfe, unrealized)
            position_row.mae = unrealized if position_row.mae is None else min(position_row.mae, unrealized)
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

    def _all_open_positions(self, session, scope: Optional[InstrumentMode] = None) -> list[OpenPositionInfo]:
        return all_open_positions_info(session, scope)
