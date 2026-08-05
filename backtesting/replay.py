"""Bar-by-bar replay of ONE strategy over ONE candle series.

Mirrors app/engine.py::TradingEngine.on_bar_close()'s per-bar logic exactly
(same fill price, same signal-handling preconditions), minus the DB/session
and minus multi-strategy position ownership — a backtest run is
single-strategy per call; backtesting/runner.py loops this per strategy.

Fill price is the closed bar's own `close` — the same bar the signal was
generated on, matching how the live engine already works (a strategy only
ever sees fully-closed candles, and TradingEngine.on_bar_close() fills at
that same bar's close, which is public information the instant the bar
closes — not a lookahead bug). Replicated verbatim here so backtest P&L is
directly comparable to what live/paper trading would have produced.

Known v1 simplifications, documented rather than solved:
- Each strategy is backtested as if it had the whole capital pool to
  itself — no cross-strategy capital contention within one run.
- The daily-loss circuit breaker and reconciliation halt are never
  replayed (both always False in the RiskLimits passed in).
- Indicators are recomputed from the full growing window every bar (no
  incremental state) — O(n^2) per strategy per run. Fine for a few months
  of 5-min+ bars; a full year of 1-minute data across all 5 strategies
  could take tens of seconds to minutes.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Optional

from app.config import InstrumentMode
from app.execution.risk_manager import OpenPositionInfo, RiskGate, RiskLimits
from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition, SignalAction, Strategy
from app.strategy.indicators import IndicatorEngine
from backtesting.results import BacktestResult
from paper_trading.cost_model import CostModel
from paper_trading.simulator import PaperPosition, PaperTradingSimulator


def _round_to_tick(price: float, tick_size: Optional[float]) -> float:
    """None (the default — every existing backtest invocation) leaves the
    price untouched, exactly today's behavior. A real fill can only land on
    an exchange-published tick multiple; a raw candle close (which is
    itself often already an aggregate/average, not a single trade price)
    can fall between ticks, so this is a small but real correctness gap for
    index F&O specifically (equity's tick size, 0.05, is small enough
    relative to typical prices that it was never worth modeling before)."""
    if tick_size is None:
        return price
    return round(price / tick_size) * tick_size


class NullRateLimiter:
    """Drop-in replacement for RiskGate's TokenBucket that always allows.

    A backtest replays months of bars in seconds — TokenBucket's real
    wall-clock time.monotonic() refill would treat every bar as arriving in
    the same instant and start rejecting orders after the first ~10
    signals, which has nothing to do with realistic order-rate risk and
    everything to do with the clock not moving between iterations. The
    SEBI rate ceiling is a real-time constraint that is meaningless
    replayed against historical timestamps.
    """

    def allow(self) -> bool:
        return True


def run_single_strategy(
    strategy: Strategy,
    candles: list[Candle],
    instrument_token: int,
    tradingsymbol: str,
    timeframe: timedelta,
    *,
    risk_limits: RiskLimits,
    lot_size: int = 1,
    instrument_mode: InstrumentMode = InstrumentMode.EQUITY_INTRADAY,
    cost_model: Optional[CostModel] = None,
    use_risk_gate: bool = True,
    tick_size: Optional[float] = None,
) -> BacktestResult:
    indicator_engine = IndicatorEngine()  # one fresh instance per run — see module docstring
    simulator = PaperTradingSimulator(cost_model=cost_model)
    risk_gate = RiskGate(rate_limiter=NullRateLimiter()) if use_risk_gate else None

    open_position: Optional[OpenPosition] = None
    open_paper_position: Optional[PaperPosition] = None
    closed_trades: list[PaperPosition] = []
    equity_curve: list[tuple] = []
    running_pnl = 0.0

    for i in range(1, len(candles) + 1):
        window = candles[:i]
        latest = window[-1]
        current_price = latest.close

        indicators = indicator_engine.compute(instrument_token, timeframe, window, strategy.required_indicators)
        snapshot = MarketSnapshot(instrument_token, tradingsymbol, timeframe, window, indicators)
        signal = strategy.on_bar(snapshot, open_position)

        if signal.action in (SignalAction.BUY, SignalAction.SELL) and open_position is None:
            quantity = signal.quantity
            if use_risk_gate:
                open_positions_info = (
                    [OpenPositionInfo(capital_deployed=open_paper_position.entry_price * open_paper_position.quantity)]
                    if open_paper_position
                    else []
                )
                decision = risk_gate.evaluate(signal, current_price, risk_limits, open_positions_info, lot_size=lot_size)
                if not decision.approved:
                    equity_curve.append((latest.end_time, running_pnl))
                    continue
                quantity = decision.quantity

            direction = "LONG" if signal.action == SignalAction.BUY else "SHORT"
            fill_price = _round_to_tick(current_price, tick_size)
            open_paper_position = simulator.open_position(
                strategy.name,
                tradingsymbol,
                direction,
                quantity,
                fill_price,
                latest.end_time,
                stop_loss=signal.stop_loss,
                target=signal.target,
            )
            open_position = OpenPosition(direction, quantity, fill_price, signal.stop_loss, signal.target, entry_time=latest.end_time)

        elif signal.action == SignalAction.EXIT and open_position is not None:
            if use_risk_gate:
                decision = risk_gate.evaluate(signal, current_price, risk_limits, [], lot_size=lot_size)
                if not decision.approved:
                    equity_curve.append((latest.end_time, running_pnl))
                    continue
            closed = simulator.close_position(
                open_paper_position, _round_to_tick(current_price, tick_size), latest.end_time, instrument_mode=instrument_mode
            )
            closed_trades.append(closed)
            running_pnl += closed.net_pnl or 0.0
            open_position = None
            open_paper_position = None

        elif signal.action == SignalAction.HOLD and open_position is not None and signal.stop_loss is not None:
            # A trailing-stop update (see app/strategy/stop_loss.py) — not a
            # trade, so no RiskGate/simulator involvement, just an in-place
            # update. Mirrors app/engine.py::apply_trailing_stop_update's
            # live/paper behavior so a strategy configured with any
            # StopLossConfig trails identically backtested vs. live.
            open_position.stop_loss = signal.stop_loss
            if open_paper_position is not None:
                open_paper_position.stop_loss = signal.stop_loss

        unrealized = simulator.mark_to_market(open_paper_position, current_price) if open_paper_position else 0.0
        equity_curve.append((latest.end_time, running_pnl + unrealized))

    if open_paper_position is not None:
        # Force-close at the last available bar so a still-open position
        # isn't silently missing from the trade list/summary.
        last = candles[-1]
        closed = simulator.close_position(
            open_paper_position, _round_to_tick(last.close, tick_size), last.end_time, instrument_mode=instrument_mode
        )
        closed_trades.append(closed)
        running_pnl += closed.net_pnl or 0.0
        if equity_curve:
            equity_curve[-1] = (equity_curve[-1][0], running_pnl)

    return BacktestResult(strategy_name=strategy.name, trades=closed_trades, equity_curve=equity_curve)
