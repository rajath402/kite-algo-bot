"""BacktestResult/BacktestSummary — the output of one strategy's replay."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from app.adaptive.scoring import ScoreCard
from paper_trading.simulator import PaperPosition


@dataclass
class BacktestResult:
    strategy_name: str
    trades: list[PaperPosition] = field(default_factory=list)
    equity_curve: list[tuple[datetime, float]] = field(default_factory=list)

    @property
    def trade_count(self) -> int:
        return len(self.trades)

    @property
    def win_rate(self) -> float:
        if not self.trades:
            return 0.0
        wins = sum(1 for t in self.trades if (t.net_pnl or 0.0) > 0)
        return wins / len(self.trades)

    @property
    def total_net_pnl(self) -> float:
        return sum(t.net_pnl or 0.0 for t in self.trades)

    @property
    def max_drawdown(self) -> float:
        peak = 0.0
        max_dd = 0.0
        for _, equity in self.equity_curve:
            peak = max(peak, equity)
            max_dd = max(max_dd, peak - equity)
        return max_dd

    @property
    def date_pnl_pairs(self) -> list[tuple[date, float]]:
        return [(t.exit_time.date(), t.net_pnl or 0.0) for t in self.trades if t.exit_time]


@dataclass
class BacktestSummary:
    """One strategy's result + its ScoreCard, ready to print/serialize."""

    result: BacktestResult
    score_card: ScoreCard
