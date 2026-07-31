"""Registry of built-in strategies, keyed by the same `name` each strategy
class exposes. Used by the dashboard to validate an active-strategy
selection, and by whatever assembles the TradingEngine to instantiate the
strategy set.
"""

from app.strategy.base import Strategy
from app.strategy.ema_crossover import EMACrossoverStrategy
from app.strategy.orb import OpeningRangeBreakoutStrategy

AVAILABLE_STRATEGIES: dict[str, type[Strategy]] = {
    EMACrossoverStrategy.name: EMACrossoverStrategy,
    OpeningRangeBreakoutStrategy.name: OpeningRangeBreakoutStrategy,
}


def build_default_strategies() -> dict[str, Strategy]:
    return {name: cls() for name, cls in AVAILABLE_STRATEGIES.items()}
