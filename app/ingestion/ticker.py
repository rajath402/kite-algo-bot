"""Live market data ingestion via KiteTicker.

KiteTicker runs its own callback thread (it's built on a threaded WebSocket
client), while the rest of the app is asyncio-based. This module bridges the
two with loop.call_soon_threadsafe() into an asyncio.Queue — the standard,
dependency-free way to hand data from a foreign thread to the event loop.

Tick normalization (normalize_tick) is a pure function so it can be unit
tested against fixture tick payloads without ever opening a WebSocket.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from typing import Callable

from kiteconnect import KiteTicker

from app.ingestion.candles import Tick

logger = logging.getLogger(__name__)


def normalize_tick(raw: dict) -> Tick:
    """Converts one of KiteTicker's on_ticks() dicts into our Tick type.

    Deliberately timestamps every tick with our own datetime.utcnow() at
    receipt, ignoring Kite's own last_trade_time/exchange_timestamp fields
    entirely — the kiteconnect SDK builds those with datetime.fromtimestamp()
    (see kiteconnect/ticker.py's _parse_binary), which converts to the
    RUNNING PROCESS's local system timezone, not a fixed one. On a machine
    whose system tz is IST (as this app's own deployment is), that naive
    datetime IS IST wall-clock, not UTC — but every other internal
    timestamp in this app is genuinely UTC (datetime.utcnow()), so trusting
    it here silently mixed an IST-labeled-as-UTC value into candles'
    start_time/end_time and, from there, Position.entry_time/exit_time.
    The dashboard's IST display (already correctly assuming UTC-naive
    input) then added another +5:30 on top of a value that was already
    IST, showing positions opened/closed hours in the future. Candle
    bucketing only needs receipt-time granularity (network latency is
    negligible at 1+ minute bar sizes), so there's no accuracy lost by
    dropping Kite's ambiguous value outright."""
    return Tick(
        instrument_token=raw["instrument_token"],
        last_price=raw["last_price"],
        timestamp=datetime.utcnow(),
        volume_traded=raw.get("volume_traded", raw.get("volume", 0)),
    )


class MarketDataIngestor:
    """Owns the KiteTicker connection for the process.

    on_reconnect_callback, if given, is invoked (from the event loop, not the
    ticker's thread) every time the socket reconnects after a drop — the
    caller is expected to use it to refill CandleStore history from
    kite.historical_data() rather than trusting the gap to be seamless.
    """

    def __init__(
        self,
        api_key: str,
        access_token: str,
        instrument_tokens: list[int],
        on_reconnect_callback: Callable[[], None] | None = None,
        ticker_cls: type = KiteTicker,
    ):
        self.instrument_tokens = instrument_tokens
        self.on_reconnect_callback = on_reconnect_callback
        self.queue: asyncio.Queue[Tick] = asyncio.Queue()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._ever_connected = False

        # Set (from the event loop, via the same call_soon_threadsafe bridge
        # used elsewhere in this class) when KiteTicker gives up reconnecting.
        # Lets a caller (app/runner.py) distinguish "the feed is down" from
        # "no ticks have arrived yet" — this class only logs that today.
        self.feed_down_event = asyncio.Event()

        self.ticker = ticker_cls(api_key, access_token)
        self.ticker.on_ticks = self._on_ticks
        self.ticker.on_connect = self._on_connect
        self.ticker.on_close = self._on_close
        self.ticker.on_reconnect = self._on_reconnect
        self.ticker.on_noreconnect = self._on_noreconnect

    async def start(self) -> asyncio.Queue[Tick]:
        self._loop = asyncio.get_running_loop()
        self.ticker.connect(threaded=True)
        return self.queue

    def stop(self) -> None:
        self.ticker.close()

    def subscribe(self, tokens: list[int]) -> None:
        """Adds tokens to the live subscription (e.g. an instrument the
        selection layer just promoted). Updates self.instrument_tokens
        first so a later reconnect's _on_connect resubscribes the current
        set, then pushes the change to the live socket if already
        connected."""
        new_tokens = [t for t in tokens if t not in self.instrument_tokens]
        if not new_tokens:
            return
        self.instrument_tokens = self.instrument_tokens + new_tokens
        if self._ever_connected:
            self.ticker.subscribe(new_tokens)
            self.ticker.set_mode(self.ticker.MODE_FULL, new_tokens)

    def unsubscribe(self, tokens: list[int]) -> None:
        """Drops tokens from the live subscription (e.g. a demoted
        instrument with no open position left). Safe to call for a token
        that's still open elsewhere — it simply won't be in `tokens`."""
        removed = [t for t in tokens if t in self.instrument_tokens]
        if not removed:
            return
        self.instrument_tokens = [t for t in self.instrument_tokens if t not in removed]
        if self._ever_connected:
            self.ticker.unsubscribe(removed)

    def _on_ticks(self, _ws, ticks: list[dict]) -> None:
        for raw in ticks:
            tick = normalize_tick(raw)
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self.queue.put_nowait, tick)

    def _on_connect(self, ws, _response) -> None:
        ws.subscribe(self.instrument_tokens)
        ws.set_mode(ws.MODE_FULL, self.instrument_tokens)
        if self._ever_connected:
            logger.warning("KiteTicker reconnected — refilling indicator state from history")
            if self._loop is not None:
                self._loop.call_soon_threadsafe(self.feed_down_event.clear)
                if self.on_reconnect_callback is not None:
                    self._loop.call_soon_threadsafe(self.on_reconnect_callback)
        self._ever_connected = True

    def _on_close(self, _ws, code, reason) -> None:
        logger.warning("KiteTicker closed: %s %s", code, reason)

    def _on_reconnect(self, _ws, attempts_count) -> None:
        logger.warning("KiteTicker reconnect attempt #%s", attempts_count)

    def _on_noreconnect(self, _ws) -> None:
        logger.error("KiteTicker gave up reconnecting — market data feed is down")
        if self._loop is not None:
            self._loop.call_soon_threadsafe(self.feed_down_event.set)
