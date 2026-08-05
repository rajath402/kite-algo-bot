"""OptionsTradingEngine: the Index Options module's per-index engine.

Deliberately NOT a TradingEngine subclass. TradingEngine assumes one
instrument for both signal generation AND order execution — every
position-aware method (`_open_position_for`, `_all_open_positions_for_instrument`,
`_handle_signal`, `_update_last_price`) would need full replacement here,
not incremental override, since this engine's signal instrument (the
underlying's futures contract — see app/selection/contracts.py) and its
execution instrument (whichever CE/PE contract a signal resolves to) are
different instruments entirely. Rather than fake inheritance, this reuses
the pieces that are ALREADY instrument-agnostic: circuit_breaker/
stale_loss_exit (already standalone functions), the Strategy/IndicatorEngine/
MarketSnapshot interface (app/strategy/evaluate.py), RiskGate, OrderExecutor,
and app.engine.all_open_positions_info/_to_open_position/_to_risk_limits.

Mechanism: ticks/candles feed off the underlying's futures contract
(this engine's own `instrument_token`/`tradingsymbol`, exactly like
TradingEngine normally would) — the same signal-generation logic Futures
strategies already use. When a strategy fires BUY, that's a bullish view
on the underlying: resolve and buy an ATM/ITM/OTM CE. SELL is a bearish
view: buy a PE instead (this module is long-option-buying only, per its
own spec — there is no actual "SELL" order against the underlying).
EXIT sells whichever option is currently held. A held option's own
Position.tradingsymbol is therefore the CE/PE contract, NOT this engine's
own instrument_token's symbol — Position.underlying_tradingsymbol links it
back to the signal source so `_open_position_for` can still find "does
this strategy already have an open position I opened."

Accepted tradeoff: resolving + quoting the option contract at signal-fire
time is a synchronous kite.instruments()/kite.ltp() call made directly
inside on_bar_close(), which runs on the same asyncio event loop as tick
dispatch (unlike the equity/futures screening cycles, which deliberately
moved off-thread specifically because they fire many such calls back to
back). This is a single, infrequent call — a strategy firing a handful of
times a day, not per-tick — so a brief (sub-second) stall in tick
dispatch/dashboard responsiveness on that rare occasion is a deliberate,
bounded tradeoff rather than an oversight. Revisit with asyncio.to_thread()
if it ever proves to matter in practice.
"""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from typing import Optional

from sqlmodel import select

from app.alerts.telegram import alert_trade_entry, alert_trade_exit
from app.analytics.options_greeks import black_scholes_greeks, implied_volatility
from app.broker.rate_limit import paced_call
from app.config import InstrumentMode, settings
from app.engine import (
    _to_open_position,
    _to_paper_position,
    _to_risk_limits,
    all_open_positions_info,
    apply_trailing_stop_update,
    resolve_risk_per_trade_pct,
    risk_pool_scope,
)
from app.execution import circuit_breaker, holding_period_exit, stale_loss_exit
from app.execution.order_executor import OrderExecutor, OrderRequest
from app.execution.risk_manager import RiskGate
from app.ingestion.candles import CandleStore, Tick
from app.learning.context import serialize_indicators
from app.persistence.db import get_runtime_config, get_session
from app.persistence.models import EventLog, Position
from app.selection.contracts import resolve_option_contract
from app.strategy.base import SignalAction, Strategy
from app.strategy.evaluate import compute_entry_signal
from app.strategy.indicators import IndicatorEngine
from paper_trading.simulator import PaperTradingSimulator

logger = logging.getLogger(__name__)


def _quote_ltp(kite, tradingsymbol: str, exchange: str) -> float:
    key = f"{exchange}:{tradingsymbol}"
    quote = paced_call(kite.ltp, key)
    if key not in quote:
        raise RuntimeError(f"Kite returned no LTP for {key}")
    return quote[key]["last_price"]


class OptionsTradingEngine:
    """Signal instrument = the underlying's futures contract
    (instrument_token/tradingsymbol/exchange below); execution instrument
    = whichever option contract a signal resolves to. See module docstring."""

    def __init__(
        self,
        instrument_token: int,
        tradingsymbol: str,
        exchange: str,
        timeframe: timedelta,
        strategies: dict[str, Strategy],
        index_name: str,
        strike_selection: str = "ATM",
        strike_offset: int = 0,
        expiry_preference: str = "weekly",
        target_delta: float = 0.4,
        lot_size: int = 1,
        risk_gate: Optional[RiskGate] = None,
        order_executor: Optional[OrderExecutor] = None,
    ):
        self.instrument_token = instrument_token
        self.tradingsymbol = tradingsymbol
        self.exchange = exchange
        self.timeframe = timeframe
        self.strategies = strategies
        self.index_name = index_name
        self.strike_selection = strike_selection
        self.strike_offset = strike_offset
        self.expiry_preference = expiry_preference
        self.target_delta = target_delta
        self.lot_size = lot_size
        # Fixed, not a constructor param: this engine only ever trades
        # options by construction (see module docstring), unlike
        # TradingEngine which is shared by both equity and Futures and
        # needs to be told which one it is. Used the same way
        # TradingEngine.instrument_mode is — tags every opened Position
        # (so CostModel picks the options charge-rate preset) and resolves
        # this engine's own risk-pool scope — instead of the previously
        # (bug-prone) global config.instrument_mode, which has no
        # guaranteed relationship to what this engine actually trades.
        self.instrument_mode = InstrumentMode.INDEX_OPTIONS
        self.candle_store = CandleStore()
        self.indicator_engine = IndicatorEngine()
        self.risk_gate = risk_gate or RiskGate()
        self.order_executor = order_executor or OrderExecutor()

    def on_tick(self, tick: Tick) -> None:
        closed_candles = self.candle_store.on_tick(tick, [self.timeframe])
        for _ in closed_candles:
            self.on_bar_close()

    def on_bar_close(self) -> None:
        candles = self.candle_store.history(self.instrument_token, self.timeframe)
        if not candles:
            return
        latest = candles[-1]
        underlying_price = latest.close

        with get_session() as session:
            config = get_runtime_config(session)

            circuit_breaker.check_and_enforce(session, config, latest.start_time)
            stale_loss_exit.check_and_enforce(session, config, latest.start_time)
            holding_period_exit.check_and_enforce(session, config, latest.start_time)
            self._refresh_open_option_prices(session)

            entry_candidates = []  # (name, signal, snapshot) for strategies wanting a fresh entry this bar
            for name, strategy in self.strategies.items():
                position_row = self._open_position_for(session, name)
                open_position = _to_open_position(position_row) if position_row else None
                signal, snapshot = compute_entry_signal(
                    self.indicator_engine, strategy, self.instrument_token, self.tradingsymbol, self.timeframe, candles, open_position
                )
                if signal.action == SignalAction.HOLD:
                    if position_row is not None and signal.stop_loss is not None:
                        apply_trailing_stop_update(session, position_row, signal.stop_loss)
                    continue
                if position_row is None and signal.action in (SignalAction.BUY, SignalAction.SELL):
                    # Same fix as app/engine.py::TradingEngine.on_bar_close --
                    # every strategy here is always eligible for a new entry,
                    # so multiple can agree on the same bar and would each
                    # otherwise buy their own (likely identical) option
                    # contract. Deferred so only the most suitable one acts.
                    entry_candidates.append((name, signal, snapshot))
                    continue
                self._handle_signal(session, config, name, signal, position_row, underlying_price, latest.end_time, snapshot)

            if entry_candidates and not self._open_positions_for_this_engine(session):
                name, signal, snapshot = entry_candidates[0]
                self._handle_signal(session, config, name, signal, None, underlying_price, latest.end_time, snapshot)

    def _handle_signal(self, session, config, strategy_name, signal, position_row, underlying_price, timestamp, snapshot=None) -> None:
        scope = risk_pool_scope(config, self.instrument_mode)
        global_open_positions = all_open_positions_info(session, scope)

        if signal.action in (SignalAction.BUY, SignalAction.SELL) and position_row is None:
            self._open_option(session, config, strategy_name, signal, underlying_price, timestamp, global_open_positions, snapshot)
        elif signal.action == SignalAction.EXIT and position_row is not None:
            self._close_option(session, config, strategy_name, signal, position_row, timestamp, global_open_positions)

    def _open_option(self, session, config, strategy_name, signal, underlying_price, timestamp, global_open_positions, snapshot=None) -> None:
        from app.broker.kite_client import get_kite

        option_type = "CE" if signal.action == SignalAction.BUY else "PE"
        try:
            kite = get_kite()
            contract = resolve_option_contract(
                kite,
                self.index_name,
                option_type,
                reference_price=underlying_price,
                as_of=timestamp.date(),
                strike_selection=self.strike_selection,
                strike_offset=self.strike_offset,
                expiry_preference=self.expiry_preference,
                target_delta=self.target_delta,
            )
            premium = _quote_ltp(kite, contract.tradingsymbol, contract.exchange)
        except Exception:
            logger.exception("Options: could not resolve/quote a %s contract for %s", option_type, self.index_name)
            return

        decision = self.risk_gate.evaluate(
            signal,
            premium,
            _to_risk_limits(config, risk_pool_scope(config, self.instrument_mode)),
            global_open_positions,
            lot_size=contract.lot_size,
            risk_per_trade_pct=resolve_risk_per_trade_pct(config, self.instrument_mode),
        )
        if not decision.approved:
            logger.info("Options signal rejected for %s: %s", strategy_name, decision.reason)
            session.add(
                EventLog(
                    event_type="SIGNAL_REJECTED",
                    message=decision.reason,
                    payload=json.dumps({"strategy_name": strategy_name, "index_name": self.index_name, "action": signal.action.value}),
                )
            )
            session.commit()
            return

        # A Greeks/IV computation hiccup (e.g. a numerically degenerate
        # quote) must never block an otherwise-approved trade -- entry_iv/
        # entry_delta/etc. are informational (see Position model), not a
        # trading decision, so this failure mode is swallowed and the
        # position is still opened, just without them.
        entry_greeks, entry_iv = None, None
        try:
            days_to_expiry = max((contract.expiry - timestamp.date()).days, 0)
            entry_iv = implied_volatility(premium, underlying_price, contract.strike, days_to_expiry, settings.risk_free_rate, option_type)
            entry_greeks = black_scholes_greeks(underlying_price, contract.strike, days_to_expiry, settings.risk_free_rate, entry_iv, option_type)
        except Exception:
            logger.exception("Options: could not compute entry Greeks/IV for %s -- proceeding without them", contract.tradingsymbol)

        request = OrderRequest(
            strategy_name=strategy_name,
            instrument_mode=self.instrument_mode,
            tradingsymbol=contract.tradingsymbol,
            exchange=contract.exchange,
            transaction_type="BUY",  # long-option-buying only, regardless of a bullish (CE) or bearish (PE) view
            quantity=decision.quantity,
            product="MIS",
        )
        opened = self.order_executor.open_position(
            session,
            request,
            mode=config.trading_mode,
            fill_price=premium,
            fill_time=timestamp,
            stop_loss=signal.stop_loss,
            target=signal.target,
            reason=signal.reason,
            entry_context=serialize_indicators(snapshot) if snapshot is not None else None,
        )
        if opened is not None:
            opened.underlying_tradingsymbol = self.tradingsymbol
            if entry_greeks is not None:
                opened.entry_iv = entry_iv
                opened.entry_delta = entry_greeks.delta
                opened.entry_gamma = entry_greeks.gamma
                opened.entry_theta = entry_greeks.theta
                opened.entry_vega = entry_greeks.vega
            session.add(opened)
            session.commit()
            alert_trade_entry(strategy_name, contract.tradingsymbol, "BUY", decision.quantity, premium)

    def _close_option(self, session, config, strategy_name, signal, position_row, timestamp, global_open_positions) -> None:
        from app.broker.kite_client import get_kite

        try:
            premium = _quote_ltp(get_kite(), position_row.tradingsymbol, position_row.exchange)
        except Exception:
            logger.exception("Options: could not quote %s to close it", position_row.tradingsymbol)
            return

        decision = self.risk_gate.evaluate(
            signal, premium, _to_risk_limits(config, risk_pool_scope(config, self.instrument_mode)), global_open_positions, lot_size=self.lot_size
        )
        if not decision.approved:
            logger.info("Options exit rejected for %s: %s", strategy_name, decision.reason)
            session.add(
                EventLog(
                    event_type="SIGNAL_REJECTED",
                    message=decision.reason,
                    payload=json.dumps({"strategy_name": strategy_name, "index_name": self.index_name, "action": signal.action.value}),
                )
            )
            session.commit()
            return

        request = OrderRequest(
            strategy_name=strategy_name,
            instrument_mode=self.instrument_mode,
            tradingsymbol=position_row.tradingsymbol,
            exchange=position_row.exchange,
            transaction_type="SELL",  # always closing a long option position
            quantity=position_row.quantity,
            product="MIS",
        )
        closed = self.order_executor.close_position(
            session, position_row, request, mode=config.trading_mode, exit_price=premium, exit_time=timestamp,
            reason=signal.reason,
        )
        if closed is not None:
            alert_trade_exit(strategy_name, position_row.tradingsymbol, closed.net_pnl or 0.0)

    def _refresh_open_option_prices(self, session) -> None:
        """Position.last_price (used for mark-to-market, the circuit
        breaker, and stale-loss-exit) only updates on a tick for that
        instrument — but option positions never receive ticks of their
        own here (only the underlying does), so this re-quotes each open
        option's own premium once per underlying bar close instead."""
        open_positions = self._open_positions_for_this_engine(session)
        if not open_positions:
            return

        from app.broker.kite_client import get_kite

        try:
            kite = get_kite()
        except Exception:
            logger.exception("Options: could not get a Kite client to refresh open option prices")
            return

        simulator = PaperTradingSimulator()
        for position in open_positions:
            try:
                position.last_price = _quote_ltp(kite, position.tradingsymbol, position.exchange)
            except Exception:
                logger.exception("Options: could not refresh premium for %s", position.tradingsymbol)
                continue
            unrealized = simulator.mark_to_market(_to_paper_position(position), position.last_price)
            position.mfe = unrealized if position.mfe is None else max(position.mfe, unrealized)
            position.mae = unrealized if position.mae is None else min(position.mae, unrealized)
            session.add(position)
        session.commit()

    def _open_position_for(self, session, strategy_name: str) -> Optional[Position]:
        return session.exec(
            select(Position).where(
                Position.underlying_tradingsymbol == self.tradingsymbol,
                Position.strategy_name == strategy_name,
                Position.status == "OPEN",
            )
        ).first()

    def _open_positions_for_this_engine(self, session) -> list[Position]:
        return list(
            session.exec(
                select(Position).where(Position.underlying_tradingsymbol == self.tradingsymbol, Position.status == "OPEN")
            ).all()
        )
