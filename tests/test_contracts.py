from datetime import date
from unittest.mock import MagicMock

NIFTY_ROWS = [
    {
        "instrument_token": 1001,
        "tradingsymbol": "NIFTY24AUGFUT",
        "name": "NIFTY",
        "expiry": date(2024, 8, 29),
        "lot_size": 50,
        "instrument_type": "FUT",
        "exchange": "NFO",
    },
    {
        "instrument_token": 1002,
        "tradingsymbol": "NIFTY24SEPFUT",
        "name": "NIFTY",
        "expiry": date(2024, 9, 26),
        "lot_size": 50,
        "instrument_type": "FUT",
        "exchange": "NFO",
    },
    {
        "instrument_token": 1003,
        "tradingsymbol": "NIFTY24OCTFUT",
        "name": "NIFTY",
        "expiry": date(2024, 10, 31),
        "lot_size": 50,
        "instrument_type": "FUT",
        "exchange": "NFO",
    },
    # Noise that must never be picked: an option contract on the same
    # underlying, and a futures contract on a different index entirely.
    {
        "instrument_token": 2001,
        "tradingsymbol": "NIFTY24AUG24800CE",
        "name": "NIFTY",
        "expiry": date(2024, 8, 29),
        "lot_size": 50,
        "instrument_type": "CE",
        "exchange": "NFO",
    },
    {
        "instrument_token": 3001,
        "tradingsymbol": "BANKNIFTY24AUGFUT",
        "name": "BANKNIFTY",
        "expiry": date(2024, 8, 29),
        "lot_size": 15,
        "instrument_type": "FUT",
        "exchange": "NFO",
    },
]


def _kite():
    kite = MagicMock()
    kite.instruments.return_value = NIFTY_ROWS
    return kite


def test_resolves_the_nearest_unexpired_contract_well_before_rollover():
    from app.selection.contracts import resolve_futures_contract

    contract = resolve_futures_contract(_kite(), "NIFTY", as_of=date(2024, 8, 1), rollover_days_before_expiry=2)

    assert contract.tradingsymbol == "NIFTY24AUGFUT"
    assert contract.instrument_token == 1001
    assert contract.lot_size == 50
    assert contract.expiry == date(2024, 8, 29)


def test_rolls_to_the_next_contract_inside_the_rollover_window():
    from app.selection.contracts import resolve_futures_contract

    # 2 days before August expiry (2024-08-29) -- exactly at the rollover boundary.
    contract = resolve_futures_contract(_kite(), "NIFTY", as_of=date(2024, 8, 27), rollover_days_before_expiry=2)

    assert contract.tradingsymbol == "NIFTY24SEPFUT"


def test_does_not_roll_just_outside_the_rollover_window():
    from app.selection.contracts import resolve_futures_contract

    # 3 days before expiry -- outside a 2-day rollover window, should stay on the near contract.
    contract = resolve_futures_contract(_kite(), "NIFTY", as_of=date(2024, 8, 26), rollover_days_before_expiry=2)

    assert contract.tradingsymbol == "NIFTY24AUGFUT"


def test_expired_contracts_are_never_returned():
    from app.selection.contracts import resolve_futures_contract

    # Past the August expiry entirely -- September is now "nearest unexpired".
    contract = resolve_futures_contract(_kite(), "NIFTY", as_of=date(2024, 8, 30), rollover_days_before_expiry=2)

    assert contract.tradingsymbol == "NIFTY24SEPFUT"


def test_falls_back_to_the_only_contract_when_nothing_further_out_exists():
    from app.selection.contracts import resolve_futures_contract

    kite = MagicMock()
    kite.instruments.return_value = [NIFTY_ROWS[2]]  # only the October contract listed

    contract = resolve_futures_contract(kite, "NIFTY", as_of=date(2024, 10, 30), rollover_days_before_expiry=2)

    assert contract.tradingsymbol == "NIFTY24OCTFUT"  # nothing to roll to -- use it anyway


def test_ignores_option_contracts_and_other_indices():
    from app.selection.contracts import resolve_futures_contract

    contract = resolve_futures_contract(_kite(), "BANKNIFTY", as_of=date(2024, 8, 1))

    assert contract.tradingsymbol == "BANKNIFTY24AUGFUT"
    assert contract.lot_size == 15


def test_raises_when_no_matching_contract_exists():
    from app.selection.contracts import resolve_futures_contract

    kite = _kite()
    with __import__("pytest").raises(RuntimeError):
        resolve_futures_contract(kite, "MIDCPNIFTY", as_of=date(2024, 8, 1))


def test_instrument_master_is_cached_for_the_day():
    from app.selection.contracts import resolve_futures_contract

    kite = _kite()
    resolve_futures_contract(kite, "NIFTY", as_of=date(2024, 8, 1))
    resolve_futures_contract(kite, "BANKNIFTY", as_of=date(2024, 8, 1))
    resolve_futures_contract(kite, "NIFTY", as_of=date(2024, 8, 2))

    kite.instruments.assert_called_once_with("NFO")


def test_cache_is_keyed_per_exchange():
    from app.selection.contracts import resolve_futures_contract

    kite = _kite()
    resolve_futures_contract(kite, "NIFTY", as_of=date(2024, 8, 1), exchange="NFO")
    resolve_futures_contract(kite, "NIFTY", as_of=date(2024, 8, 1), exchange="BFO")

    assert kite.instruments.call_count == 2
    kite.instruments.assert_any_call("NFO")
    kite.instruments.assert_any_call("BFO")


# --- resolve_option_contract -------------------------------------------

_STRIKES = [24700, 24750, 24800, 24850, 24900]
_WEEKLY_EXPIRY = date(2024, 8, 8)
_MONTHLY_EXPIRY = date(2024, 8, 29)
_NEXT_MONTH_EXPIRY = date(2024, 9, 26)
_NEXT_TOKEN = [9000]


def _option_row(strike, option_type, expiry, name="NIFTY"):
    _NEXT_TOKEN[0] += 1
    return {
        "instrument_token": _NEXT_TOKEN[0],
        "tradingsymbol": f"{name}{expiry.strftime('%y%b').upper()}{int(strike)}{option_type}",
        "name": name,
        "expiry": expiry,
        "strike": float(strike),
        "lot_size": 50,
        "instrument_type": option_type,
        "exchange": "NFO",
    }


def _option_rows():
    rows = []
    for expiry in (_WEEKLY_EXPIRY, _MONTHLY_EXPIRY, _NEXT_MONTH_EXPIRY):
        for strike in _STRIKES:
            rows.append(_option_row(strike, "CE", expiry))
            rows.append(_option_row(strike, "PE", expiry))
    return rows


def _options_kite(rows=None):
    kite = MagicMock()
    kite.instruments.return_value = rows if rows is not None else _option_rows()
    return kite


def test_resolves_atm_call_to_the_nearest_strike():
    from app.selection.contracts import resolve_option_contract

    contract = resolve_option_contract(
        _options_kite(), "NIFTY", "CE", reference_price=24803, as_of=date(2024, 8, 1), strike_selection="ATM"
    )

    assert contract.strike == 24800
    assert contract.option_type == "CE"
    assert contract.expiry == _WEEKLY_EXPIRY  # default expiry_preference="weekly"


def test_itm_call_is_below_spot_otm_call_is_above():
    from app.selection.contracts import resolve_option_contract

    itm = resolve_option_contract(
        _options_kite(), "NIFTY", "CE", reference_price=24803, as_of=date(2024, 8, 1), strike_selection="ITM", strike_offset=1
    )
    otm = resolve_option_contract(
        _options_kite(), "NIFTY", "CE", reference_price=24803, as_of=date(2024, 8, 1), strike_selection="OTM", strike_offset=1
    )

    assert itm.strike == 24750
    assert otm.strike == 24850


def test_itm_put_is_above_spot_otm_put_is_below():
    from app.selection.contracts import resolve_option_contract

    itm = resolve_option_contract(
        _options_kite(), "NIFTY", "PE", reference_price=24803, as_of=date(2024, 8, 1), strike_selection="ITM", strike_offset=1
    )
    otm = resolve_option_contract(
        _options_kite(), "NIFTY", "PE", reference_price=24803, as_of=date(2024, 8, 1), strike_selection="OTM", strike_offset=1
    )

    assert itm.strike == 24850
    assert otm.strike == 24750


def test_expiry_preference_weekly_picks_the_nearest_unexpired_expiry():
    from app.selection.contracts import resolve_option_contract

    contract = resolve_option_contract(
        _options_kite(), "NIFTY", "CE", reference_price=24800, as_of=date(2024, 8, 1), expiry_preference="weekly"
    )
    assert contract.expiry == _WEEKLY_EXPIRY


def test_expiry_preference_monthly_picks_the_current_months_last_expiry():
    from app.selection.contracts import resolve_option_contract

    contract = resolve_option_contract(
        _options_kite(), "NIFTY", "CE", reference_price=24800, as_of=date(2024, 8, 1), expiry_preference="monthly"
    )
    assert contract.expiry == _MONTHLY_EXPIRY


def test_expiry_preference_monthly_rolls_to_next_month_once_this_months_has_passed():
    from app.selection.contracts import resolve_option_contract

    contract = resolve_option_contract(
        _options_kite(), "NIFTY", "CE", reference_price=24800, as_of=date(2024, 8, 30), expiry_preference="monthly"
    )
    assert contract.expiry == _NEXT_MONTH_EXPIRY


def test_option_resolution_ignores_futures_rows_and_other_indices():
    from app.selection.contracts import resolve_option_contract

    rows = _option_rows() + [NIFTY_ROWS[0], NIFTY_ROWS[4]]  # futures noise from the earlier fixtures (NIFTY + BANKNIFTY FUT)
    contract = resolve_option_contract(_options_kite(rows), "NIFTY", "CE", reference_price=24800, as_of=date(2024, 8, 1))

    assert contract.option_type == "CE"
    assert contract.tradingsymbol.endswith("CE")


def test_unknown_index_raises_for_strike_interval():
    from app.selection.contracts import resolve_option_contract

    with __import__("pytest").raises(RuntimeError):
        resolve_option_contract(_options_kite(), "DOWJONES", "CE", reference_price=24800, as_of=date(2024, 8, 1))


def test_invalid_option_type_raises():
    from app.selection.contracts import resolve_option_contract

    with __import__("pytest").raises(ValueError):
        resolve_option_contract(_options_kite(), "NIFTY", "XX", reference_price=24800, as_of=date(2024, 8, 1))


def test_invalid_strike_selection_raises():
    from app.selection.contracts import resolve_option_contract

    with __import__("pytest").raises(ValueError):
        resolve_option_contract(
            _options_kite(), "NIFTY", "CE", reference_price=24800, as_of=date(2024, 8, 1), strike_selection="BOGUS"
        )


# --- resolve_option_contract, strike_selection="DELTA" -------------------


def test_delta_selection_picks_the_strike_whose_delta_is_closest_to_target():
    from app.analytics.options_greeks import black_scholes_greeks, black_scholes_price
    from app.config import settings
    from app.selection.contracts import resolve_option_contract

    reference_price = 24803
    as_of = date(2024, 8, 1)
    days_to_expiry = (_WEEKLY_EXPIRY - as_of).days
    iv = 0.15

    true_deltas = {
        strike: black_scholes_greeks(reference_price, strike, days_to_expiry, settings.risk_free_rate, iv, "CE").delta
        for strike in _STRIKES
    }
    expected_strike = min(true_deltas, key=lambda s: abs(true_deltas[s] - 0.3))

    kite = _options_kite()
    quotes = {}
    for row in kite.instruments.return_value:
        if row["expiry"] == _WEEKLY_EXPIRY and row["instrument_type"] == "CE":
            premium = black_scholes_price(reference_price, row["strike"], days_to_expiry, settings.risk_free_rate, iv, "CE")
            quotes[f"{row['exchange']}:{row['tradingsymbol']}"] = {"last_price": premium}
    kite.ltp.return_value = quotes

    contract = resolve_option_contract(
        kite, "NIFTY", "CE", reference_price=reference_price, as_of=as_of, strike_selection="DELTA", target_delta=0.3
    )

    assert contract.strike == expected_strike
    assert contract.option_type == "CE"
    assert contract.expiry == _WEEKLY_EXPIRY  # default expiry_preference="weekly" still applies


def test_delta_selection_ignores_quotes_it_cannot_price():
    from app.selection.contracts import resolve_option_contract

    kite = _options_kite()
    kite.ltp.return_value = {}  # every quote missing -- nothing to select from

    with __import__("pytest").raises(RuntimeError):
        resolve_option_contract(
            kite, "NIFTY", "CE", reference_price=24803, as_of=date(2024, 8, 1), strike_selection="DELTA", target_delta=0.3
        )
