import asyncio
from datetime import datetime

import pytest

from app.ingestion.ticker import MarketDataIngestor, normalize_tick


def test_normalize_tick_maps_kiteticker_payload():
    raw = {
        "instrument_token": 738561,
        "last_price": 1502.35,
        "volume_traded": 4_512_300,
        "last_trade_time": datetime(2026, 7, 31, 9, 20, 5),
    }
    tick = normalize_tick(raw)

    assert tick.instrument_token == 738561
    assert tick.last_price == 1502.35
    assert tick.volume_traded == 4_512_300
    assert tick.timestamp == datetime(2026, 7, 31, 9, 20, 5)


def test_normalize_tick_falls_back_when_fields_missing():
    raw = {"instrument_token": 1, "last_price": 100.0}
    tick = normalize_tick(raw)

    assert tick.volume_traded == 0
    assert isinstance(tick.timestamp, datetime)


class FakeKiteTicker:
    MODE_FULL = "full"

    def __init__(self, api_key, access_token):
        self.api_key = api_key
        self.access_token = access_token
        self.subscribed = None
        self.mode_set = None
        self.closed = False

    def connect(self, threaded=True):
        pass  # test drives callbacks manually instead of opening a real socket

    def close(self):
        self.closed = True

    def subscribe(self, tokens):
        self.subscribed = tokens

    def set_mode(self, mode, tokens):
        self.mode_set = (mode, tokens)


@pytest.mark.asyncio
async def test_ingestor_subscribes_on_connect_and_queues_ticks():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111, 222],
        ticker_cls=FakeKiteTicker,
    )

    queue = await ingestor.start()

    ingestor.ticker.on_connect(ingestor.ticker, {})
    assert ingestor.ticker.subscribed == [111, 222]
    assert ingestor.ticker.mode_set == ("full", [111, 222])

    raw_tick = {"instrument_token": 111, "last_price": 99.5, "volume_traded": 10}
    ingestor.ticker.on_ticks(ingestor.ticker, [raw_tick])

    tick = await queue.get()
    assert tick.instrument_token == 111
    assert tick.last_price == 99.5


@pytest.mark.asyncio
async def test_reconnect_triggers_callback_only_after_first_connect():
    calls = []
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        on_reconnect_callback=lambda: calls.append(1),
        ticker_cls=FakeKiteTicker,
    )
    await ingestor.start()

    ingestor.ticker.on_connect(ingestor.ticker, {})  # first connect: not a reconnect
    await asyncio.sleep(0)
    assert calls == []

    ingestor.ticker.on_connect(ingestor.ticker, {})  # second connect: this IS a reconnect
    await asyncio.sleep(0)
    assert calls == [1]


@pytest.mark.asyncio
async def test_noreconnect_sets_feed_down_event():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        ticker_cls=FakeKiteTicker,
    )
    await ingestor.start()
    assert ingestor.feed_down_event.is_set() is False

    ingestor.ticker.on_noreconnect(ingestor.ticker)
    await asyncio.sleep(0)
    assert ingestor.feed_down_event.is_set() is True


@pytest.mark.asyncio
async def test_reconnect_clears_feed_down_event():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        ticker_cls=FakeKiteTicker,
    )
    await ingestor.start()
    ingestor.ticker.on_connect(ingestor.ticker, {})  # first connect
    ingestor.ticker.on_noreconnect(ingestor.ticker)
    await asyncio.sleep(0)
    assert ingestor.feed_down_event.is_set() is True

    ingestor.ticker.on_connect(ingestor.ticker, {})  # reconnect
    await asyncio.sleep(0)
    assert ingestor.feed_down_event.is_set() is False


def test_stop_closes_the_ticker():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        ticker_cls=FakeKiteTicker,
    )
    ingestor.stop()
    assert ingestor.ticker.closed is True
