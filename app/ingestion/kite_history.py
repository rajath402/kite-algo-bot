"""Shared kite.historical_data() fetching. Used by app/runner.py's live
cold-start/reconnect candle refill and by app/selection/selector.py's
liquidity/volatility screener — both need Kite's historical candles turned
into our Candle type the same way, just over different timeframes/windows.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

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


def fetch_candles(
    kite,
    instrument_token: int,
    timeframe: timedelta,
    from_dt: datetime | None = None,
    to_dt: datetime | None = None,
) -> list[Candle]:
    """Intraday candles for one instrument/timeframe. Defaults to today's
    market open (09:15 IST == 03:45 UTC) through now, matching the runner's
    original cold-start/reconnect refill window."""
    interval = _TIMEFRAME_TO_INTERVAL.get(timeframe)
    if interval is None:
        logger.warning("No historical-data interval for timeframe %s — skipping", timeframe)
        return []
    to_dt = to_dt or datetime.utcnow()
    from_dt = from_dt or to_dt.replace(hour=3, minute=45, second=0, microsecond=0)
    rows = kite.historical_data(instrument_token, from_dt, to_dt, interval)
    return candles_from_kite_rows(rows, instrument_token, timeframe)


def fetch_daily_candles(kite, instrument_token: int, lookback_days: int) -> list[Candle]:
    """Daily candles for the selection screener's liquidity/volatility
    inputs. Fetches a wider window than requested to absorb weekends/market
    holidays, then trims to the most recent `lookback_days` trading days."""
    to_dt = datetime.utcnow()
    from_dt = to_dt - timedelta(days=max(lookback_days * 2, lookback_days + 10))
    rows = kite.historical_data(instrument_token, from_dt, to_dt, "day")
    candles = candles_from_kite_rows(rows, instrument_token, timedelta(days=1))
    return candles[-lookback_days:] if lookback_days > 0 else candles
