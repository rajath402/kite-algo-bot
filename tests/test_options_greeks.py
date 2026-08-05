"""Reference values below (spot=100, strike=100, T=0.5y, r=5%, sigma=20%)
are hand-computed from the standard zero-dividend Black-Scholes formulas:
d1=0.2475, N(d1)=0.5977 -> call~6.89, put~4.42, delta_call~0.5977,
gamma~0.0274, vega~0.2736 (per 1.0 IV, so /100 for the per-1%-point
convention used here)."""

import math


def test_black_scholes_price_matches_the_textbook_atm_example():
    from app.analytics.options_greeks import black_scholes_price

    call = black_scholes_price(spot=100, strike=100, days_to_expiry=182.5, risk_free_rate=0.05, iv=0.2, option_type="CE")
    put = black_scholes_price(spot=100, strike=100, days_to_expiry=182.5, risk_free_rate=0.05, iv=0.2, option_type="PE")

    assert math.isclose(call, 6.89, abs_tol=0.05)
    assert math.isclose(put, 4.42, abs_tol=0.05)


def test_put_call_parity_holds():
    from app.analytics.options_greeks import black_scholes_price

    spot, strike, days, r, iv = 24800, 24800, 7, 0.07, 0.15
    call = black_scholes_price(spot, strike, days, r, iv, "CE")
    put = black_scholes_price(spot, strike, days, r, iv, "PE")
    years = days / 365.0

    # C - P = S - K*e^(-rT)
    assert math.isclose(call - put, spot - strike * math.exp(-r * years), abs_tol=0.01)


def test_call_greeks_match_the_textbook_atm_example():
    from app.analytics.options_greeks import black_scholes_greeks

    greeks = black_scholes_greeks(spot=100, strike=100, days_to_expiry=182.5, risk_free_rate=0.05, iv=0.2, option_type="CE")

    assert math.isclose(greeks.delta, 0.5977, abs_tol=0.001)
    assert math.isclose(greeks.gamma, 0.0274, abs_tol=0.001)
    assert math.isclose(greeks.vega, 0.2736, abs_tol=0.001)


def test_put_delta_is_call_delta_minus_one():
    from app.analytics.options_greeks import black_scholes_greeks

    call = black_scholes_greeks(spot=24800, strike=24800, days_to_expiry=7, risk_free_rate=0.07, iv=0.15, option_type="CE")
    put = black_scholes_greeks(spot=24800, strike=24800, days_to_expiry=7, risk_free_rate=0.07, iv=0.15, option_type="PE")

    assert math.isclose(put.delta, call.delta - 1.0, abs_tol=1e-9)
    assert math.isclose(put.gamma, call.gamma, abs_tol=1e-9)  # gamma/vega are identical for calls and puts
    assert math.isclose(put.vega, call.vega, abs_tol=1e-9)


def test_deep_itm_call_delta_approaches_one_and_otm_approaches_zero():
    from app.analytics.options_greeks import black_scholes_greeks

    deep_itm = black_scholes_greeks(spot=25500, strike=24000, days_to_expiry=7, risk_free_rate=0.07, iv=0.15, option_type="CE")
    deep_otm = black_scholes_greeks(spot=23500, strike=25000, days_to_expiry=7, risk_free_rate=0.07, iv=0.15, option_type="CE")

    assert deep_itm.delta > 0.95
    assert deep_otm.delta < 0.05


def test_implied_volatility_recovers_the_iv_used_to_price_the_option():
    from app.analytics.options_greeks import black_scholes_price, implied_volatility

    true_iv = 0.18
    spot, strike, days, r = 24800, 24850, 7, 0.07
    premium = black_scholes_price(spot, strike, days, r, true_iv, "CE")

    recovered_iv = implied_volatility(premium, spot, strike, days, r, "CE")

    assert math.isclose(recovered_iv, true_iv, abs_tol=1e-4)


def test_implied_volatility_recovers_for_puts_too():
    from app.analytics.options_greeks import black_scholes_price, implied_volatility

    true_iv = 0.22
    spot, strike, days, r = 48000, 48200, 3, 0.07
    premium = black_scholes_price(spot, strike, days, r, true_iv, "PE")

    recovered_iv = implied_volatility(premium, spot, strike, days, r, "PE")

    assert math.isclose(recovered_iv, true_iv, abs_tol=1e-4)


def test_implied_volatility_clamps_to_bounds_for_a_wildly_mispriced_quote():
    from app.analytics.options_greeks import implied_volatility

    # A near-zero premium for a deep-OTM-looking strike (relative to spot)
    # implies essentially no volatility -- should clamp to the low bound
    # rather than raise or return something nonsensical (e.g. negative).
    recovered_iv = implied_volatility(premium=0.01, spot=24800, strike=30000, days_to_expiry=1, risk_free_rate=0.07, option_type="CE")
    assert 0.001 <= recovered_iv <= 5.0
