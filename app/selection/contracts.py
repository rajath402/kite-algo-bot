"""Resolves an index name to the exact NFO futures contract currently in
force — the piece the rest of this app has never needed before, since
every existing symbol (WatchlistInstrument rows, the legacy single
tradingsymbol) is an exact, already-known Kite tradingsymbol that
resolve_instrument_token() (app/broker/kite_client.py) can look up
directly via kite.ltp(). A futures contract has no such fixed identity —
"NIFTY" maps to a DIFFERENT tradingsymbol every month (NIFTY24AUGFUT,
NIFTY24SEPFUT, ...) — so discovering it requires the full NFO contract
master (kite.instruments("NFO")), filtered by underlying name + instrument
type, then picked by expiry + a rollover rule.

kite.instruments() returns tens of thousands of rows across every NFO
contract (options included) — an expensive full-dump call, unlike
kite.ltp() for one known symbol. Cached in memory for the calendar day:
the contract master only changes when NSE lists/expires contracts (at most
daily), so re-fetching it every screening cycle (every
screening_interval_seconds, ~2 minutes) would be pure waste. Deliberately
NOT persisted to the DB like SymbolScreeningCache — that cache holds a few
floats per symbol; this would mean storing the entire multi-megabyte
instrument dump, a much heavier design for a cache that only needs to
survive within one process's day, not across restarts.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from app.analytics.options_greeks import black_scholes_greeks, implied_volatility
from app.broker.rate_limit import paced_call
from app.config import settings

logger = logging.getLogger(__name__)

# The indices the Futures module supports today — a fixed, curated list
# (unlike equity's open-ended watchlist), matching the module's own spec.
KNOWN_INDICES: list[str] = ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]

_cache: dict[str, tuple[date, list[dict]]] = {}  # exchange -> (fetched_on, instrument rows)


def reset_cache() -> None:
    """Test-only: clears the daily instrument-master cache so each test
    starts fresh rather than inheriting another test's fetched rows."""
    _cache.clear()


def _instrument_master(kite, exchange: str) -> list[dict]:
    today = datetime.utcnow().date()
    cached = _cache.get(exchange)
    if cached is not None and cached[0] == today:
        return cached[1]
    rows = paced_call(kite.instruments, exchange)
    _cache[exchange] = (today, rows)
    return rows


@dataclass(frozen=True)
class FuturesContract:
    tradingsymbol: str
    exchange: str
    instrument_token: int
    lot_size: int
    expiry: date


def resolve_futures_contract(
    kite,
    index_name: str,
    as_of: date,
    rollover_days_before_expiry: int = 2,
    exchange: str = "NFO",
) -> FuturesContract:
    """Returns whichever futures contract on `index_name` should be traded
    "as of" today: the nearest unexpired contract, UNLESS it's within
    `rollover_days_before_expiry` calendar days of expiring — in which case
    the next contract out is used instead, so a running strategy never
    gets stuck trading into expiry-week liquidity/settlement quirks.

    Raises RuntimeError if no unexpired contract is found for index_name
    (a bad name, or the exchange briefly returning nothing) — the caller
    should treat this exactly like resolve_instrument_token() raising: no
    market data this cycle, not a signal to guess.
    """
    rows = _instrument_master(kite, exchange)
    contracts = sorted(
        (
            row
            for row in rows
            if row.get("name") == index_name
            and row.get("instrument_type") == "FUT"
            and isinstance(row.get("expiry"), date)
            and row["expiry"] >= as_of
        ),
        key=lambda row: row["expiry"],
    )
    if not contracts:
        raise RuntimeError(f"No unexpired {exchange} futures contract found for index {index_name!r} as of {as_of}")

    nearest = contracts[0]
    if nearest["expiry"] - as_of <= timedelta(days=rollover_days_before_expiry) and len(contracts) > 1:
        chosen = contracts[1]
    else:
        chosen = nearest

    return FuturesContract(
        tradingsymbol=chosen["tradingsymbol"],
        exchange=chosen["exchange"],
        instrument_token=chosen["instrument_token"],
        lot_size=chosen["lot_size"],
        expiry=chosen["expiry"],
    )


# Exchange-published strike gaps per index — needed to compute the ATM
# strike from a spot/futures price and to step to the next strike for
# ITM/OTM. These drift occasionally when NSE resets an index's strike
# interval; verify at nseindia.com before trusting this for real capital.
STRIKE_INTERVALS: dict[str, float] = {
    "NIFTY": 50,
    "BANKNIFTY": 100,
    "FINNIFTY": 50,
    "MIDCPNIFTY": 25,
}


@dataclass(frozen=True)
class OptionContract:
    tradingsymbol: str
    exchange: str
    instrument_token: int
    lot_size: int
    expiry: date
    strike: float
    option_type: str  # "CE" | "PE"


def _atm_strike(reference_price: float, interval: float) -> float:
    return round(reference_price / interval) * interval


def _target_strike(reference_price: float, interval: float, option_type: str, selection: str, offset: int) -> float:
    atm = _atm_strike(reference_price, interval)
    selection = selection.upper()
    if selection == "ATM":
        return atm
    if offset < 0:
        raise ValueError("strike_offset must be >= 0")
    # A call is in-the-money below spot, out-of-the-money above it; a put
    # is the mirror image — hence the direction flip between CE and PE below.
    if selection == "ITM":
        return atm - offset * interval if option_type == "CE" else atm + offset * interval
    if selection == "OTM":
        return atm + offset * interval if option_type == "CE" else atm - offset * interval
    raise ValueError(f"Unknown strike selection {selection!r} — expected ATM, ITM, or OTM")


# How many strikes nearest ATM to quote when selecting by delta — wide
# enough to bracket any realistic target_delta (0.1-0.9) without quoting
# the entire option chain for the expiry (kite.ltp() accepts a batched
# list, but there's no reason to pay for/parse quotes on strikes that are
# never going to be picked).
_DELTA_CANDIDATE_WINDOW = 15


def _select_by_delta(
    kite, same_expiry: list[dict], reference_price: float, expiry: date, as_of: date, option_type: str, target_delta: float
) -> dict:
    """Quotes the strikes nearest ATM (see _DELTA_CANDIDATE_WINDOW) for this
    expiry, solves each one's IV from its own quoted premium (Kite provides
    no Greeks/IV directly — see app/analytics/options_greeks.py), and picks
    whichever strike's resulting |delta| is closest to target_delta. An
    accepted latency tradeoff, same rationale as options_engine.py's own
    resolve+quote call: infrequent (a handful of signals a day), not a
    per-tick hot path."""
    days_to_expiry = max((expiry - as_of).days, 0)
    candidates = sorted(same_expiry, key=lambda row: abs(row["strike"] - reference_price))[:_DELTA_CANDIDATE_WINDOW]
    keys = [f"{row['exchange']}:{row['tradingsymbol']}" for row in candidates]
    quotes = paced_call(kite.ltp, keys)

    best_row, best_diff = None, None
    for row in candidates:
        quote = quotes.get(f"{row['exchange']}:{row['tradingsymbol']}")
        if quote is None or quote["last_price"] <= 0:
            continue
        iv = implied_volatility(quote["last_price"], reference_price, row["strike"], days_to_expiry, settings.risk_free_rate, option_type)
        greeks = black_scholes_greeks(reference_price, row["strike"], days_to_expiry, settings.risk_free_rate, iv, option_type)
        diff = abs(abs(greeks.delta) - target_delta)
        if best_diff is None or diff < best_diff:
            best_row, best_diff = row, diff

    if best_row is None:
        raise RuntimeError(f"Could not quote any {option_type} contract near {reference_price} to select by delta for the {expiry} expiry")
    return best_row


def _pick_expiry(expiries: list[date], as_of: date, preference: str) -> date:
    unexpired = sorted({e for e in expiries if e >= as_of})
    if not unexpired:
        raise RuntimeError(f"No unexpired expiry available as of {as_of}")

    preference = preference.lower()
    if preference == "weekly":
        return unexpired[0]
    if preference == "monthly":
        # This month's last (monthly) expiry, or next month's if this
        # month's has already passed -- i.e. the same expiry every other
        # "weekly" contract in that calendar month is a stepping stone to.
        target_year, target_month = unexpired[0].year, unexpired[0].month
        same_month = [e for e in unexpired if e.year == target_year and e.month == target_month]
        return same_month[-1]
    raise ValueError(f"Unknown expiry preference {preference!r} — expected weekly or monthly")


def resolve_option_contract(
    kite,
    index_name: str,
    option_type: str,
    reference_price: float,
    as_of: date,
    strike_selection: str = "ATM",
    strike_offset: int = 0,
    expiry_preference: str = "weekly",
    exchange: str = "NFO",
    target_delta: float = 0.4,
) -> OptionContract:
    """Resolves index_name + option_type ("CE"/"PE") to the exact NFO
    option contract for the requested strike and expiry preference
    (nearest "weekly", or the current-month "monthly").

    strike_selection is one of:
    - "ATM"/"ITM"/"OTM": by strike-count distance from ATM (strike_offset).
      No Greeks involved — this is what Kite's own contract master alone
      can answer.
    - "DELTA": quotes nearby strikes and picks whichever's Black-Scholes
      delta (see app/analytics/options_greeks.py — Kite provides no
      Greeks/IV directly) is closest to target_delta. Needs live quotes,
      so it's slower than the strike-distance modes; see _select_by_delta.

    `reference_price` is the underlying's current level used to compute
    the ATM strike (and, for DELTA selection, as the Black-Scholes spot) —
    pass the resolved futures contract's own LTP (see
    resolve_futures_contract), not a raw index-spot subscription, since
    that's what the rest of this app already has a live feed for.

    Raises RuntimeError if no matching contract exists for the computed
    strike + expiry (e.g. a strike beyond what's listed, or a bad index
    name) — same "no market data this cycle" contract as
    resolve_futures_contract().
    """
    option_type = option_type.upper()
    if option_type not in ("CE", "PE"):
        raise ValueError(f"option_type must be 'CE' or 'PE', got {option_type!r}")

    interval = STRIKE_INTERVALS.get(index_name)
    if interval is None:
        raise RuntimeError(f"No known strike interval for index {index_name!r}")

    rows = _instrument_master(kite, exchange)
    matching_type = [row for row in rows if row.get("name") == index_name and row.get("instrument_type") == option_type]
    if not matching_type:
        raise RuntimeError(f"No {exchange} {option_type} contracts found for index {index_name!r}")

    expiry = _pick_expiry([row["expiry"] for row in matching_type if isinstance(row.get("expiry"), date)], as_of, expiry_preference)
    same_expiry = [row for row in matching_type if row["expiry"] == expiry]

    if strike_selection.upper() == "DELTA":
        chosen = _select_by_delta(kite, same_expiry, reference_price, expiry, as_of, option_type, target_delta)
    else:
        target_strike = _target_strike(reference_price, interval, option_type, strike_selection, strike_offset)
        chosen = min(same_expiry, key=lambda row: abs(row["strike"] - target_strike))

    return OptionContract(
        tradingsymbol=chosen["tradingsymbol"],
        exchange=chosen["exchange"],
        instrument_token=chosen["instrument_token"],
        lot_size=chosen["lot_size"],
        expiry=chosen["expiry"],
        strike=chosen["strike"],
        option_type=option_type,
    )
