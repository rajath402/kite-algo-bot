"""Top-level backtest API: loads candles once, runs one or all 5 built-in
strategies over them, and attaches a ScoreCard to each result.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from app.config import InstrumentMode
from app.execution.risk_manager import RiskLimits
from app.instruments.profile import INSTRUMENT_PROFILES
from app.strategy.registry import (
    AVAILABLE_FUTURES_STRATEGIES,
    AVAILABLE_STRATEGIES,
    build_default_futures_strategies,
    build_default_strategies,
)
from backtesting.data_sources import DataSource
from backtesting.replay import run_single_strategy
from backtesting.results import BacktestSummary
from backtesting.scoring import score_backtest_result
from paper_trading.cost_model import CostModel


def _registry_for(instrument_mode: InstrumentMode) -> dict:
    """Index Futures gets its own strategy set (see app/strategy/registry.py)
    — every other instrument_mode still resolves against the original
    equity registry, so nothing about an existing equity backtest
    invocation changes.

    index_options is deliberately NOT wired to AVAILABLE_OPTIONS_STRATEGIES:
    those strategies analyze an underlying futures contract but trade a
    resolved CE/PE contract (see app/options_engine.py), while this
    backtester only ever replays ONE price series for both signal
    generation AND fill/P&L (backtesting/replay.py). Running one through
    here would silently price fills off the underlying's own candles, not
    real option premium — a materially wrong, misleading P&L number
    rather than a merely-approximate one. A real options backtest needs a
    historical option-premium data source this app doesn't have; that's
    future work, not something to fake quietly. See
    InstrumentProfile.backtesting_unsupported_reason (app/instruments/profile.py)
    for the user-facing explanation raised below — kept there rather than
    inline so it's the same single source of truth app/dashboard/api.py and
    app/runner.py's instrument-type checks already use."""
    if instrument_mode == InstrumentMode.FUTURES:
        return AVAILABLE_FUTURES_STRATEGIES
    profile = INSTRUMENT_PROFILES[instrument_mode]
    if not profile.backtesting_supported:
        raise ValueError(profile.backtesting_unsupported_reason)
    return AVAILABLE_STRATEGIES


def _build_default_strategies_for(instrument_mode: InstrumentMode) -> dict:
    if instrument_mode == InstrumentMode.FUTURES:
        return build_default_futures_strategies()
    return build_default_strategies()


def run_backtest(
    strategy: str,
    data_source: DataSource,
    instrument_token: int,
    tradingsymbol: str,
    exchange: str,
    timeframe: timedelta,
    from_date: datetime,
    to_date: datetime,
    *,
    instrument_mode: InstrumentMode = InstrumentMode.EQUITY_INTRADAY,
    max_capital_allocated: float = 50_000,
    max_capital_per_trade: float = 10_000,
    max_concurrent_positions: int = 2,
    lot_size: int = 1,
    use_risk_gate: bool = True,
    cost_model: Optional[CostModel] = None,
    tick_size: Optional[float] = None,
) -> dict[str, BacktestSummary]:
    """`strategy` is a registry name (e.g. "ema_crossover", or "futures_orb"
    when instrument_mode=futures) or "all".

    tick_size: None (the default) resolves to InstrumentProfile's own
    default_tick_size for instrument_mode (None for equity — no rounding,
    every pre-existing equity backtest number is unaffected; 0.05 for
    Futures/Options). Pass an explicit value to override either way."""
    registry = _registry_for(instrument_mode)
    if strategy != "all" and strategy not in registry:
        valid = ", ".join(sorted(registry.keys()))
        raise ValueError(f"Unknown strategy '{strategy}' — valid names are: {valid}, or 'all'")

    candles = data_source.load(instrument_token, tradingsymbol, exchange, timeframe, from_date, to_date)

    strategies = _build_default_strategies_for(instrument_mode) if strategy == "all" else {strategy: registry[strategy]()}
    resolved_tick_size = tick_size if tick_size is not None else INSTRUMENT_PROFILES[instrument_mode].default_tick_size

    risk_limits = RiskLimits(
        max_capital_allocated=max_capital_allocated,
        max_capital_per_trade=max_capital_per_trade,
        max_concurrent_positions=max_concurrent_positions,
        circuit_breaker_tripped=False,
        reconciliation_halted=False,
    )

    summaries: dict[str, BacktestSummary] = {}
    for name, strategy_instance in strategies.items():
        result = run_single_strategy(
            strategy_instance,
            candles,
            instrument_token,
            tradingsymbol,
            timeframe,
            risk_limits=risk_limits,
            lot_size=lot_size,
            instrument_mode=instrument_mode,
            cost_model=cost_model,
            use_risk_gate=use_risk_gate,
            tick_size=resolved_tick_size,
        )
        score_card = score_backtest_result(result, max_capital_per_trade)
        summaries[name] = BacktestSummary(result=result, score_card=score_card)

    return summaries
