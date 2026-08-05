"""Local Black-Scholes Greeks + implied-volatility solver.

Kite Connect provides no Greeks or IV at all (confirmed by reading the
installed SDK: instruments()/quote()/historical_data(oi=True) give contract
master, OI, and bid/ask depth — nothing else), so there is nothing to fetch
here; this computes them from data the rest of the app already has —
spot (the underlying's own price), strike/days-to-expiry (already resolved
by app/selection/contracts.py::resolve_option_contract), and the option's
own quoted premium (already fetched via _quote_ltp) — plus a configured
risk-free rate (app.config.settings.risk_free_rate).

Indian index options (NIFTY/BANKNIFTY/etc.) are European-style and pay no
dividend, so the textbook zero-dividend Black-Scholes formulas apply
directly — no early-exercise or dividend-yield adjustment needed. Pure
Python (math.erf for the normal CDF) — no numpy/scipy dependency, matching
this project's existing dependency footprint (see pyproject.toml).

Explicitly NOT built here: IV Rank / IV Percentile. Both need a persisted
historical time series of daily IV readings (typically 90-252 days) this
app has no way to backfill (no historical option-premium data source, and
contracts roll weekly so there's no single continuous series to query).
Once entry_iv starts getting persisted on each opened option Position (see
app/options_engine.py), a future pass can accumulate that history and
revisit rank/percentile once enough of it exists.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

# Bounds for both the Newton-Raphson iteration and its bisection fallback —
# annualized volatility outside roughly 0.1%-500% indicates bad inputs
# (a stale/erroneous quote) rather than a real market condition worth
# solving precisely for.
_MIN_IV = 0.001
_MAX_IV = 5.0
_MAX_NEWTON_ITERATIONS = 50
_CONVERGENCE_TOLERANCE = 1e-6
# Same-day/expired contracts would divide by T=0 in d1 — clamped to a tiny
# positive fraction of a day rather than special-cased, since a contract
# that's already rolled away from expiry (see the Futures/Options
# rollover logic) should never actually reach this with days_to_expiry<=0
# in practice.
_MIN_YEARS_TO_EXPIRY = 1.0 / 365.0 / 24.0


@dataclass(frozen=True)
class Greeks:
    delta: float
    gamma: float
    theta: float  # per calendar day
    vega: float  # per 1 percentage point (0.01) change in IV


def _years_to_expiry(days_to_expiry: float) -> float:
    return max(days_to_expiry / 365.0, _MIN_YEARS_TO_EXPIRY)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / math.sqrt(2.0)))


def _norm_pdf(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _d1_d2(spot: float, strike: float, years: float, risk_free_rate: float, iv: float) -> tuple[float, float]:
    variance_term = iv * math.sqrt(years)
    d1 = (math.log(spot / strike) + (risk_free_rate + 0.5 * iv * iv) * years) / variance_term
    d2 = d1 - variance_term
    return d1, d2


def black_scholes_price(
    spot: float, strike: float, days_to_expiry: float, risk_free_rate: float, iv: float, option_type: str
) -> float:
    years = _years_to_expiry(days_to_expiry)
    d1, d2 = _d1_d2(spot, strike, years, risk_free_rate, iv)
    discounted_strike = strike * math.exp(-risk_free_rate * years)
    if option_type == "CE":
        return spot * _norm_cdf(d1) - discounted_strike * _norm_cdf(d2)
    return discounted_strike * _norm_cdf(-d2) - spot * _norm_cdf(-d1)


def black_scholes_greeks(
    spot: float, strike: float, days_to_expiry: float, risk_free_rate: float, iv: float, option_type: str
) -> Greeks:
    years = _years_to_expiry(days_to_expiry)
    d1, d2 = _d1_d2(spot, strike, years, risk_free_rate, iv)
    pdf_d1 = _norm_pdf(d1)
    discounted_strike = strike * math.exp(-risk_free_rate * years)

    delta = _norm_cdf(d1) if option_type == "CE" else _norm_cdf(d1) - 1.0
    gamma = pdf_d1 / (spot * iv * math.sqrt(years))
    vega = (spot * pdf_d1 * math.sqrt(years)) / 100.0  # per 1 IV percentage point

    theta_common = -(spot * pdf_d1 * iv) / (2.0 * math.sqrt(years))
    if option_type == "CE":
        theta_per_year = theta_common - risk_free_rate * discounted_strike * _norm_cdf(d2)
    else:
        theta_per_year = theta_common + risk_free_rate * discounted_strike * _norm_cdf(-d2)
    theta_per_day = theta_per_year / 365.0

    return Greeks(delta=delta, gamma=gamma, theta=theta_per_day, vega=vega)


def implied_volatility(
    premium: float, spot: float, strike: float, days_to_expiry: float, risk_free_rate: float, option_type: str
) -> float:
    """Solves for the IV that reprices `premium` exactly, via Newton-Raphson
    (fast, and correct almost all the time) with a bisection fallback (slow
    but guaranteed within [_MIN_IV, _MAX_IV] as long as a root actually
    exists there — it may not for a deeply mispriced/stale quote, in which
    case the clamped boundary value is returned rather than raising, since
    callers use this for informational Greeks display, not a trading
    decision that needs to fail loudly)."""
    years = _years_to_expiry(days_to_expiry)
    sigma = 0.3  # a reasonable starting guess for index options

    for _ in range(_MAX_NEWTON_ITERATIONS):
        price = black_scholes_price(spot, strike, days_to_expiry, risk_free_rate, sigma, option_type)
        diff = price - premium
        if abs(diff) < _CONVERGENCE_TOLERANCE:
            return sigma

        d1, _ = _d1_d2(spot, strike, years, risk_free_rate, sigma)
        vega_raw = spot * _norm_pdf(d1) * math.sqrt(years)  # dPrice/dSigma, NOT the per-1%-point Greeks.vega
        if vega_raw < 1e-8:
            break  # flat derivative -- Newton-Raphson can't make progress, fall through to bisection

        sigma -= diff / vega_raw
        sigma = min(max(sigma, _MIN_IV), _MAX_IV)

    return _implied_volatility_by_bisection(premium, spot, strike, days_to_expiry, risk_free_rate, option_type)


def _implied_volatility_by_bisection(
    premium: float, spot: float, strike: float, days_to_expiry: float, risk_free_rate: float, option_type: str
) -> float:
    lo, hi = _MIN_IV, _MAX_IV
    price_lo = black_scholes_price(spot, strike, days_to_expiry, risk_free_rate, lo, option_type)
    price_hi = black_scholes_price(spot, strike, days_to_expiry, risk_free_rate, hi, option_type)
    if premium <= price_lo:
        return lo
    if premium >= price_hi:
        return hi

    for _ in range(100):
        mid = (lo + hi) / 2.0
        price_mid = black_scholes_price(spot, strike, days_to_expiry, risk_free_rate, mid, option_type)
        if abs(price_mid - premium) < _CONVERGENCE_TOLERANCE:
            return mid
        if price_mid < premium:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2.0
