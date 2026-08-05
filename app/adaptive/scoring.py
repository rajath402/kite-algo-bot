"""Scores each strategy's rolling risk-adjusted P&L so selector.py can pick
the best-performing *eligible* one. Deliberately reuses the plan's own
"20+ trading days / 50+ trades" floor as the eligibility gate, rather than
inventing a second threshold — until a strategy clears it, its ScoreCard is
just not eligible, no matter what its score looks like.

Pulls the UNION of a strategy's real Position and shadow ShadowPosition
closed trades — the two are mutually exclusive by construction (a strategy
is only ever tracked in one table at a time), so summing them is safe.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from statistics import mean, pstdev
from typing import Optional

from sqlmodel import Session, select

from app.persistence.models import Position, RuntimeConfig, ShadowPosition

WINDOW_DAYS = 90
MIN_TRADING_DAYS = 20
MIN_TRADES = 50


@dataclass
class ScoreCard:
    strategy_name: str
    trade_count: int
    distinct_trading_days: int
    eligible: bool
    mean_daily_pnl: float
    stdev_daily_pnl: float
    max_drawdown: float
    score: float
    # Additive metrics (default 0.0 so every pre-existing positional/keyword
    # construction of this dataclass keeps working unchanged).
    profit_factor: float = 0.0  # gross wins / gross losses across trades; inf if there are wins and zero losses
    expectancy: float = 0.0  # mean net P&L per trade
    sortino_ratio: float = 0.0  # like `score`, but penalizes only downside daily deviation, not total volatility
    largest_win: float = 0.0
    largest_loss: float = 0.0  # negative, or 0.0 if there were no losing trades


def _closed_trades(session: Session, strategy_name: str, window_start: date) -> list[tuple[date, float]]:
    trades: list[tuple[date, float]] = []
    for row in session.exec(
        select(Position).where(Position.strategy_name == strategy_name, Position.status == "CLOSED")
    ).all():
        if row.exit_time and row.exit_time.date() >= window_start:
            trades.append((row.exit_time.date(), row.net_pnl or 0.0))
    for row in session.exec(
        select(ShadowPosition).where(ShadowPosition.strategy_name == strategy_name, ShadowPosition.status == "CLOSED")
    ).all():
        if row.exit_time and row.exit_time.date() >= window_start:
            trades.append((row.exit_time.date(), row.net_pnl or 0.0))
    return trades


def score_card_from_trades(
    strategy_name: str,
    trades: list[tuple[date, float]],
    max_capital_per_trade: float,
) -> ScoreCard:
    """Pure: (date, net_pnl) pairs -> ScoreCard. Extracted out of
    compute_score_card() so callers with their own in-memory trade list
    (e.g. backtesting/, which never touches the DB) can compute the exact
    same Sharpe-like score live/paper trading uses, for apples-to-apples
    comparison."""
    trade_count = len(trades)
    distinct_days = len({d for d, _ in trades})
    eligible = distinct_days >= MIN_TRADING_DAYS and trade_count >= MIN_TRADES

    if not trades:
        return ScoreCard(strategy_name, 0, 0, False, 0.0, 0.0, 0.0, float("-inf"))

    daily_pnl: dict[date, float] = {}
    for trade_date, pnl in trades:
        daily_pnl[trade_date] = daily_pnl.get(trade_date, 0.0) + pnl
    daily_series = [daily_pnl[d] for d in sorted(daily_pnl)]

    mean_daily = mean(daily_series)
    stdev_daily = pstdev(daily_series) if len(daily_series) > 1 else 0.0

    cumulative = 0.0
    peak = 0.0
    max_drawdown = 0.0
    for pnl in daily_series:
        cumulative += pnl
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)

    score = (mean_daily / (stdev_daily + 1.0)) - (max_drawdown / max_capital_per_trade)

    trade_pnls = [pnl for _, pnl in trades]
    gross_wins = sum(pnl for pnl in trade_pnls if pnl > 0)
    gross_losses = sum(pnl for pnl in trade_pnls if pnl < 0)  # <= 0
    profit_factor = (gross_wins / abs(gross_losses)) if gross_losses < 0 else (float("inf") if gross_wins > 0 else 0.0)
    expectancy = mean(trade_pnls)
    largest_win = max((pnl for pnl in trade_pnls if pnl > 0), default=0.0)
    largest_loss = min((pnl for pnl in trade_pnls if pnl < 0), default=0.0)

    # Same "+1.0" smoothing convention as `score` above (avoids a div-by-zero
    # for a short/all-flat window) -- differs from `score` only in using
    # downside deviation (below-zero days only) rather than total stdev, so
    # a strategy isn't penalized for upside volatility.
    downside_deviations = [min(0.0, d) ** 2 for d in daily_series]
    downside_deviation = mean(downside_deviations) ** 0.5 if downside_deviations else 0.0
    sortino_ratio = mean_daily / (downside_deviation + 1.0)

    return ScoreCard(
        strategy_name=strategy_name,
        trade_count=trade_count,
        distinct_trading_days=distinct_days,
        eligible=eligible,
        mean_daily_pnl=mean_daily,
        stdev_daily_pnl=stdev_daily,
        max_drawdown=max_drawdown,
        score=score,
        profit_factor=profit_factor,
        expectancy=expectancy,
        sortino_ratio=sortino_ratio,
        largest_win=largest_win,
        largest_loss=largest_loss,
    )


def compute_score_card(
    session: Session,
    strategy_name: str,
    config: RuntimeConfig,
    as_of: Optional[date] = None,
) -> ScoreCard:
    as_of = as_of or date.today()
    window_start = as_of - timedelta(days=WINDOW_DAYS)
    trades = _closed_trades(session, strategy_name, window_start)
    return score_card_from_trades(strategy_name, trades, config.max_capital_per_trade)


def compute_all_scores(
    session: Session,
    strategy_names: list[str],
    config: RuntimeConfig,
    as_of: Optional[date] = None,
) -> dict[str, ScoreCard]:
    return {name: compute_score_card(session, name, config, as_of) for name in strategy_names}
