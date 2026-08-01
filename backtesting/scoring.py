"""Thin adapter over app/adaptive/scoring.py's extracted pure scoring
function, kept as its own module so backtesting/'s dependency on
app.adaptive.scoring is in exactly one documented, easy-to-find place.
"""

from __future__ import annotations

from app.adaptive.scoring import ScoreCard, score_card_from_trades
from backtesting.results import BacktestResult


def score_backtest_result(result: BacktestResult, max_capital_per_trade: float) -> ScoreCard:
    return score_card_from_trades(result.strategy_name, result.date_pnl_pairs, max_capital_per_trade)
