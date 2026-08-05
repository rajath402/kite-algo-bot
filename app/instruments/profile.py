"""InstrumentProfile: the single source of truth for "what makes this asset
class different," replacing three previously-separate hardcoded answers to
the same question (app/runner.py's exchange sniff, app/dashboard/api.py's
_VALID_EXCHANGES_BY_INSTRUMENT_MODE, backtesting/runner.py's hardcoded
options-unsupported ValueError).

Every field here is either descriptive (exchanges/has_expiry/has_greeks) or a
*default* that RuntimeConfig can override per mode — nothing here is itself a
live, mutable setting. Adding a future asset class (commodity futures,
currency futures, crypto, ETFs) is "add one InstrumentProfile entry to
INSTRUMENT_PROFILES," not a new abstraction — this file is the extension
point, so resist adding per-class special-casing anywhere else once a new
profile exists.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable, Optional

from app.config import InstrumentMode
from paper_trading.cost_model import ChargeRates


@dataclass(frozen=True)
class InstrumentProfile:
    mode: InstrumentMode
    exchanges: frozenset[str]
    has_expiry: bool
    has_greeks: bool
    backtesting_supported: bool
    backtesting_unsupported_reason: Optional[str]
    cost_model_factory: Callable[[], ChargeRates]
    # None on every one of these three means "no override, reproduce
    # whatever the pre-InstrumentProfile behavior already was" — see each
    # field's consumer (holding_period_exit.py, risk_manager.py,
    # backtesting/replay.py respectively) for the exact fallback.
    default_max_holding_minutes: Optional[int]
    default_risk_per_trade_pct: Optional[float]
    default_tick_size: Optional[float]


INSTRUMENT_PROFILES: dict[InstrumentMode, InstrumentProfile] = {
    InstrumentMode.EQUITY_INTRADAY: InstrumentProfile(
        mode=InstrumentMode.EQUITY_INTRADAY,
        exchanges=frozenset({"NSE", "BSE"}),
        has_expiry=False,
        has_greeks=False,
        backtesting_supported=True,
        backtesting_unsupported_reason=None,
        cost_model_factory=ChargeRates.for_equity_intraday,
        default_max_holding_minutes=None,  # unlimited — company-specific moves can run all session
        default_risk_per_trade_pct=None,
        default_tick_size=None,
    ),
    InstrumentMode.FUTURES: InstrumentProfile(
        mode=InstrumentMode.FUTURES,
        exchanges=frozenset({"NFO", "BFO"}),
        has_expiry=True,
        has_greeks=False,
        backtesting_supported=True,
        backtesting_unsupported_reason=None,
        cost_model_factory=ChargeRates.for_futures,
        default_max_holding_minutes=None,  # trend-following friendly — no time-decay pressure to cap holds
        default_risk_per_trade_pct=None,
        default_tick_size=0.05,
    ),
    InstrumentMode.INDEX_OPTIONS: InstrumentProfile(
        mode=InstrumentMode.INDEX_OPTIONS,
        exchanges=frozenset({"NFO", "BFO"}),
        has_expiry=True,
        has_greeks=True,
        backtesting_supported=False,
        backtesting_unsupported_reason=(
            "Backtesting doesn't support instrument_mode=index_options yet: Options strategies fire "
            "off an underlying futures contract's candles but trade a resolved option contract, and "
            "this backtester only replays one price series for both the signal AND the fill/P&L — "
            "there's no historical option-premium data source wired up, so a real backtest here would "
            "silently price fills off the underlying, not the option. Backtest the equivalent futures "
            "strategy instead (e.g. 'futures_orb' with instrument_mode=futures) to validate the "
            "identical underlying signal logic — the options variants fire on the same conditions."
        ),
        cost_model_factory=ChargeRates.for_options,
        default_max_holding_minutes=180,  # theta decay makes long option-buying holds a losing habit
        default_risk_per_trade_pct=None,
        default_tick_size=0.05,
    ),
}
