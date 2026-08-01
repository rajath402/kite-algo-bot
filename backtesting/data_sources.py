"""Where a backtest gets its historical candles from.

CSVDataSource is the primary, no-Kite-subscription-required path — Kite's
live+historical data API carries its own monthly fee, so a backtester that
only works against it wouldn't be useful to someone without that
subscription. KiteHistoricalDataSource is there for those who do have it.
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta
from pathlib import Path
from typing import Protocol

from app.ingestion.candles import Candle, candles_from_kite_rows

# Mirrors app/runner.py's own _TIMEFRAME_TO_INTERVAL. Kept as a separate
# literal here rather than importing the private name from app.runner,
# which pulls in that module's asyncio/telegram/apscheduler import chain for
# no benefit to an offline CLI tool. Update both if Kite ever adds intervals.
TIMEFRAME_TO_KITE_INTERVAL = {
    timedelta(minutes=1): "minute",
    timedelta(minutes=3): "3minute",
    timedelta(minutes=5): "5minute",
    timedelta(minutes=15): "15minute",
    timedelta(minutes=30): "30minute",
    timedelta(minutes=60): "60minute",
}


class DataSource(Protocol):
    def load(
        self,
        instrument_token: int,
        tradingsymbol: str,
        exchange: str,
        timeframe: timedelta,
        from_date: datetime,
        to_date: datetime,
    ) -> list[Candle]:
        """Returns closed candles, oldest -> newest, with start_time in
        [from_date, to_date]. Implementations may ignore whichever
        identifying fields they don't need."""
        ...


class CSVDataSource:
    """Loads candles from a local CSV file — the format most free OHLCV
    sources (Kite's own export, Yahoo Finance, stooq.com) already produce:
    a `date,open,high,low,close,volume` header (case-insensitive; extra
    columns like Yahoo's `adj_close` are ignored), one row per bar.
    """

    def __init__(self, path: str | Path):
        self.path = Path(path)

    def load(
        self,
        instrument_token: int,
        tradingsymbol: str,
        exchange: str,
        timeframe: timedelta,
        from_date: datetime,
        to_date: datetime,
    ) -> list[Candle]:
        rows = self._read_rows()
        rows.sort(key=lambda r: r["date"])
        candles = candles_from_kite_rows(rows, instrument_token, timeframe)
        return [c for c in candles if from_date <= c.start_time <= to_date]

    def _read_rows(self) -> list[dict]:
        with open(self.path, newline="") as f:
            reader = csv.DictReader(f)
            lowered_fieldnames = {name: name.lower() for name in (reader.fieldnames or [])}
            rows = []
            for line_number, raw_row in enumerate(reader, start=2):  # header is line 1
                row = {lowered_fieldnames[k]: v for k, v in raw_row.items() if k in lowered_fieldnames}
                rows.append(self._parse_row(row, line_number))
            return rows

    @staticmethod
    def _parse_row(row: dict, line_number: int) -> dict:
        try:
            date_str = row["date"]
            try:
                parsed_date = datetime.fromisoformat(date_str)
            except ValueError:
                parsed_date = datetime.strptime(date_str, "%Y-%m-%d")
            return {
                "date": parsed_date,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": int(float(row["volume"])) if row.get("volume") not in (None, "") else 0,
            }
        except (KeyError, ValueError) as exc:
            raise ValueError(f"Malformed row at line {line_number} in {row}: {exc}") from exc


class KiteHistoricalDataSource:
    """Loads candles from kite.historical_data() — requires a paid Kite
    Connect historical-data subscription and an authenticated client."""

    def __init__(self, kite):
        self._kite = kite

    def load(
        self,
        instrument_token: int,
        tradingsymbol: str,
        exchange: str,
        timeframe: timedelta,
        from_date: datetime,
        to_date: datetime,
    ) -> list[Candle]:
        interval = TIMEFRAME_TO_KITE_INTERVAL.get(timeframe)
        if interval is None:
            raise ValueError(f"No Kite interval mapping for timeframe {timeframe}")
        rows = self._kite.historical_data(instrument_token, from_date, to_date, interval)
        return candles_from_kite_rows(rows, instrument_token, timeframe)
