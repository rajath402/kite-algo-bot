"""Turns raw ticks into OHLCV candles.

Used identically by the live KiteTicker feed and by historical/replay data in
tests — the aggregation logic has no dependency on where ticks come from.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta


@dataclass
class Tick:
    instrument_token: int
    last_price: float
    timestamp: datetime
    volume_traded: int = 0  # cumulative volume for the trading day, as KiteTicker reports it


@dataclass
class Candle:
    instrument_token: int
    timeframe: timedelta
    start_time: datetime
    end_time: datetime
    open: float
    high: float
    low: float
    close: float
    volume: int  # traded volume within this bar (delta, not cumulative)


def _bucket_start(timestamp: datetime, timeframe: timedelta) -> datetime:
    epoch = datetime(1970, 1, 1)
    elapsed = timestamp - epoch
    bucket_index = elapsed // timeframe
    return epoch + bucket_index * timeframe


def candles_from_kite_rows(rows: list[dict], instrument_token: int, timeframe: timedelta) -> list[Candle]:
    """Turns kite.historical_data()-shaped rows into Candle objects.

    Shared by app/runner.py's live history-refill and backtesting's
    KiteHistoricalDataSource, so both interpret Kite's historical-data
    response identically. Row shape: row["date"] plus open/high/low/close,
    row.get("volume", 0). end_time is synthesized as row["date"] + timeframe
    since Kite's historical_data() doesn't return one.

    Kite's REST historical-data response is parsed by the SDK into
    timezone-AWARE datetimes (IST offset attached), while live ticks
    (KiteTicker) arrive as naive datetimes (see normalize_tick in
    app/ingestion/ticker.py). Stripping tzinfo here keeps every Candle's
    start_time/end_time consistently naive throughout the app — otherwise
    comparing a historical-seeded candle against a naive one (e.g.
    app/strategy/orb.py's opening-range window check) raises TypeError:
    can't compare offset-naive and offset-aware datetimes.
    """
    return [
        Candle(
            instrument_token=instrument_token,
            timeframe=timeframe,
            start_time=row["date"].replace(tzinfo=None),
            end_time=row["date"].replace(tzinfo=None) + timeframe,
            open=row["open"],
            high=row["high"],
            low=row["low"],
            close=row["close"],
            volume=row.get("volume", 0),
        )
        for row in rows
    ]


class CandleAggregator:
    """Aggregates ticks for ONE instrument into fixed-size candles.

    Call on_tick() for every tick; when it returns a Candle, that bar has
    just closed (a new one started) — the caller should treat it as final.
    Call flush() to force-close the in-progress candle (e.g. end of day).
    """

    def __init__(self, instrument_token: int, timeframe: timedelta):
        self.instrument_token = instrument_token
        self.timeframe = timeframe
        self._current: Candle | None = None
        self._last_cumulative_volume: int | None = None

    def on_tick(self, tick: Tick) -> Candle | None:
        bucket_start = _bucket_start(tick.timestamp, self.timeframe)
        volume_delta = self._volume_delta(tick.volume_traded)

        closed: Candle | None = None

        if self._current is None:
            self._current = self._new_candle(bucket_start, tick.last_price)
        elif bucket_start > self._current.start_time:
            closed = self._current
            self._current = self._new_candle(bucket_start, tick.last_price)
        else:
            self._current.high = max(self._current.high, tick.last_price)
            self._current.low = min(self._current.low, tick.last_price)
            self._current.close = tick.last_price
            self._current.end_time = tick.timestamp

        self._current.volume += max(volume_delta, 0)
        return closed

    def flush(self) -> Candle | None:
        closed, self._current = self._current, None
        return closed

    def _new_candle(self, bucket_start: datetime, price: float) -> Candle:
        return Candle(
            instrument_token=self.instrument_token,
            timeframe=self.timeframe,
            start_time=bucket_start,
            end_time=bucket_start,
            open=price,
            high=price,
            low=price,
            close=price,
            volume=0,
        )

    def _volume_delta(self, cumulative_volume: int) -> int:
        previous = self._last_cumulative_volume
        self._last_cumulative_volume = cumulative_volume
        if previous is None or cumulative_volume < previous:
            # first tick of the aggregator's life, or a new trading day reset
            return 0
        return cumulative_volume - previous


class CandleStore:
    """Owns one CandleAggregator per (instrument_token, timeframe) and keeps
    a rolling history of closed candles for each, so the Indicator Engine and
    strategies can look back over recent bars.
    """

    def __init__(self, max_history: int = 500):
        self.max_history = max_history
        self._aggregators: dict[tuple[int, timedelta], CandleAggregator] = {}
        self._history: dict[tuple[int, timedelta], list[Candle]] = {}

    def on_tick(self, tick: Tick, timeframes: list[timedelta]) -> list[Candle]:
        """Feeds the tick to every requested timeframe's aggregator for this
        instrument. Returns any candles that closed as a result."""
        closed_candles = []
        for timeframe in timeframes:
            key = (tick.instrument_token, timeframe)
            aggregator = self._aggregators.setdefault(
                key, CandleAggregator(tick.instrument_token, timeframe)
            )
            closed = aggregator.on_tick(tick)
            if closed is not None:
                self._append_history(key, closed)
                closed_candles.append(closed)
        return closed_candles

    def history(self, instrument_token: int, timeframe: timedelta) -> list[Candle]:
        return list(self._history.get((instrument_token, timeframe), []))

    def current(self, instrument_token: int, timeframe: timedelta) -> Candle | None:
        aggregator = self._aggregators.get((instrument_token, timeframe))
        return aggregator._current if aggregator else None

    def seed_history(self, instrument_token: int, timeframe: timedelta, candles: list[Candle]) -> None:
        """Used on (re)connect to refill history from Kite's historical-data
        API rather than trusting continuity across a WebSocket gap."""
        key = (instrument_token, timeframe)
        self._history[key] = list(candles[-self.max_history :])
        self._aggregators.pop(key, None)

    def _append_history(self, key: tuple[int, timedelta], candle: Candle) -> None:
        bucket = self._history.setdefault(key, [])
        bucket.append(candle)
        if len(bucket) > self.max_history:
            del bucket[: len(bucket) - self.max_history]
