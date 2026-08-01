"""Top-level backtest API: loads candles once, runs one or all 5 built-in
strategies over them, and attaches a ScoreCard to each result.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from app.config import InstrumentMode
from app.execution.risk_manager import RiskLimits
from app.strategy.registry import AVAILABLE_STRATEGIES, build_default_strategies
from backtesting.data_sources import DataSource
from backtesting.replay import run_single_strategy
from backtesting.results import BacktestSummary
from backtesting.scoring import score_backtest_result
from paper_trading.cost_model import CostModel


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
) -> dict[str, BacktestSummary]:
    """`strategy` is a registry name (e.g. "ema_crossover") or "all"."""
    if strategy != "all" and strategy not in AVAILABLE_STRATEGIES:
        valid = ", ".join(sorted(AVAILABLE_STRATEGIES.keys()))
        raise ValueError(f"Unknown strategy '{strategy}' — valid names are: {valid}, or 'all'")

    candles = data_source.load(instrument_token, tradingsymbol, exchange, timeframe, from_date, to_date)

    strategies = build_default_strategies() if strategy == "all" else {strategy: AVAILABLE_STRATEGIES[strategy]()}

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
        )
        score_card = score_backtest_result(result, max_capital_per_trade)
        summaries[name] = BacktestSummary(result=result, score_card=score_card)

    return summaries
