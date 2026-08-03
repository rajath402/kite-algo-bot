"""Shared kite.historical_data() fetching. Used by app/runner.py's live
cold-start/reconnect candle refill and by app/selection/selector.py's
liquidity/volatility screener — both need Kite's historical candles turned
into our Candle type the same way, just over different timeframes/windows.

Every call to Kite goes through app.broker.rate_limit.paced_call() — the
historical-data endpoint has a much stricter per-second ceiling than Kite's
general API limit, and the selector can fire many of these in a loop while
screening a watchlist. Whether a given call can be skipped entirely (e.g.
a symbol already screened today) is the selector's call, not this module's
— it owns the WatchlistInstrument/ActiveInstrument rows that already need
to persist "last known screening result" for the dashboard's explain
feature, so that same persisted state doubles as the cache, durable across
restarts. This module stays a simple, DB-agnostic Kite-fetching helper.

IST handling (important, previously a bug): the kiteconnect SDK's own
historical_data() sends whatever wall-clock fields a datetime object has
straight to Kite's API via strftime(), with NO timezone conversion — and
Kite's API reads that string as IST, the exchange's own timezone. Using
datetime.utcnow() directly here silently asks for a window shifted ~5.5
hours off from what's intended (empirically confirmed: it returned zero
candles for a live, actively-trading instrument, because the miscomputed
window fell in the pre-market overnight period). _ist_now() converts to
IST wall-clock terms first — still a plain naive datetime, since Kite's API
wants no timezone suffix, just IST-valued fields.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from app.broker.rate_limit import paced_call
from app.ingestion.candles import Candle, candles_from_kite_rows

logger = logging.getLogger(__name__)

_TIMEFRAME_TO_INTERVAL = {
    timedelta(minutes=1): "minute",
    timedelta(minutes=3): "3minute",
    timedelta(minutes=5): "5minute",
    timedelta(minutes=15): "15minute",
    timedelta(minutes=30): "30minute",
    timedelta(minutes=60): "60minute",
}

IST_OFFSET = timedelta(hours=5, minutes=30)


def _ist_now() -> datetime:
    return datetime.utcnow() + IST_OFFSET


def fetch_candles(
    kite,
    instrument_token: int,
    timeframe: timedelta,
    from_dt: datetime | None = None,
    to_dt: datetime | None = None,
) -> list[Candle]:
    """Intraday candles for one instrument/timeframe. Defaults to today's
    market open (09:15 IST) through now, matching the runner's original
    cold-start/reconnect refill window."""
    interval = _TIMEFRAME_TO_INTERVAL.get(timeframe)
    if interval is None:
        logger.warning("No historical-data interval for timeframe %s — skipping", timeframe)
        return []
    to_dt = to_dt or _ist_now()
    from_dt = from_dt or to_dt.replace(hour=9, minute=15, second=0, microsecond=0)
    rows = paced_call(kite.historical_data, instrument_token, from_dt, to_dt, interval)
    return candles_from_kite_rows(rows, instrument_token, timeframe)


def fetch_daily_candles(kite, instrument_token: int, lookback_days: int) -> list[Candle]:
    """Daily candles for the selection screener's liquidity/volatility
    inputs. Fetches a wider window than requested to absorb weekends/market
    holidays, then trims to the most recent `lookback_days` trading days."""
    to_dt = _ist_now()
    from_dt = to_dt - timedelta(days=max(lookback_days * 2, lookback_days + 10))
    rows = paced_call(kite.historical_data, instrument_token, from_dt, to_dt, "day")
    candles = candles_from_kite_rows(rows, instrument_token, timedelta(days=1))
    return candles[-lookback_days:] if lookback_days > 0 else candles
