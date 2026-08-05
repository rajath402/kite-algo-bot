"""Registry of built-in strategies, keyed by the same `name` each strategy
class exposes. Used by the dashboard to validate an active-strategy
selection, and by whatever assembles the TradingEngine to instantiate the
strategy set.

Index Futures gets its own separate registry (AVAILABLE_FUTURES_STRATEGIES)
rather than being folded into AVAILABLE_STRATEGIES: the equity registry is
what the legacy single-instrument dashboard dropdown and equity
auto-selection both validate against, and mixing in futures-only names
would let someone select "futures_ema_alignment" for an equity symbol,
which the strategy itself never guards against. Kept as two flat
same-shape registries so callers that need to pick one by instrument mode
(see backtesting/runner.py) can do so with a simple branch, without either
registry needing to know the other exists.
"""

from app.strategy.base import Strategy
from app.strategy.ema_alignment import EMAAlignmentStrategy
from app.strategy.ema_crossover import EMACrossoverStrategy
from app.strategy.momentum_breakout import FuturesMomentumBreakoutStrategy, MomentumBreakoutStrategy
from app.strategy.orb import (
    FuturesOpeningRangeBreakoutStrategy,
    OpeningRangeBreakoutStrategy,
    OptionsOpeningRangeBreakoutStrategy,
)
from app.strategy.supertrend import (
    EquityTrendFollowingStrategy,
    FuturesSupertrendTrendStrategy,
    OptionsTrendFollowingStrategy,
    SupertrendStrategy,
)
from app.strategy.volatility_expansion import VolatilityExpansionStrategy
from app.strategy.vwap_pullback import FuturesVWAPPullbackStrategy, OptionsVWAPPullbackStrategy

# RSIVWAPStrategy (app/strategy/rsi_vwap.py) and BollingerBreakoutStrategy
# (app/strategy/bollinger.py) are not imported here for the same reason --
# see the comment on AVAILABLE_STRATEGIES below. Both modules are untouched;
# re-import and re-add them if that changes.

AVAILABLE_STRATEGIES: dict[str, type[Strategy]] = {
    EMACrossoverStrategy.name: EMACrossoverStrategy,
    OpeningRangeBreakoutStrategy.name: OpeningRangeBreakoutStrategy,
    SupertrendStrategy.name: SupertrendStrategy,
    MomentumBreakoutStrategy.name: MomentumBreakoutStrategy,
    EquityTrendFollowingStrategy.name: EquityTrendFollowingStrategy,
    # RSIVWAPStrategy, BollingerBreakoutStrategy, and VWAPPullbackStrategy are
    # deliberately not wired up here: real trade data showed all three with a
    # negative gross edge (losing money before transaction costs even apply)
    # across hundreds of closed equity trades. Their modules are untouched --
    # re-add them here if that changes (different params, different market
    # regime, etc.) rather than deleting the code.
}

AVAILABLE_FUTURES_STRATEGIES: dict[str, type[Strategy]] = {
    FuturesOpeningRangeBreakoutStrategy.name: FuturesOpeningRangeBreakoutStrategy,
    FuturesVWAPPullbackStrategy.name: FuturesVWAPPullbackStrategy,
    FuturesSupertrendTrendStrategy.name: FuturesSupertrendTrendStrategy,
    EMAAlignmentStrategy.name: EMAAlignmentStrategy,
    FuturesMomentumBreakoutStrategy.name: FuturesMomentumBreakoutStrategy,
}

# Index Options strategies fire on the underlying (same signal logic as the
# futures variants, or new for Volatility Expansion) — app/options_engine.py
# is what turns a BUY into "buy an ATM/ITM CE" and a SELL into "buy an
# ATM/ITM PE" rather than trading the underlying directly. Same two-registry
# rationale as futures: kept separate from both other registries so a name
# like "options_orb" is never selectable for an equity or futures instrument.
AVAILABLE_OPTIONS_STRATEGIES: dict[str, type[Strategy]] = {
    OptionsOpeningRangeBreakoutStrategy.name: OptionsOpeningRangeBreakoutStrategy,
    OptionsVWAPPullbackStrategy.name: OptionsVWAPPullbackStrategy,
    VolatilityExpansionStrategy.name: VolatilityExpansionStrategy,
    OptionsTrendFollowingStrategy.name: OptionsTrendFollowingStrategy,
}


def build_default_strategies() -> dict[str, Strategy]:
    return {name: cls() for name, cls in AVAILABLE_STRATEGIES.items()}


def build_default_futures_strategies() -> dict[str, Strategy]:
    return {name: cls() for name, cls in AVAILABLE_FUTURES_STRATEGIES.items()}


def build_default_options_strategies() -> dict[str, Strategy]:
    return {name: cls() for name, cls in AVAILABLE_OPTIONS_STRATEGIES.items()}
