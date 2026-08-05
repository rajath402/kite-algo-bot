import asyncio
from datetime import datetime
from unittest.mock import patch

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
    assert isinstance(tick.timestamp, datetime)


def test_normalize_tick_ignores_kites_last_trade_time_and_uses_our_own_utc_receipt_time():
    """Regression test: kiteconnect's last_trade_time/exchange_timestamp are
    built with datetime.fromtimestamp(), which converts to the RUNNING
    PROCESS's local system timezone rather than a fixed one — on a machine
    whose system tz is IST, that value is IST wall-clock mislabeled as if
    it were the UTC-naive value every other timestamp in this app is. Using
    it directly corrupted Position.entry_time/exit_time, which the
    dashboard then shifted by another +5:30 on top assuming UTC input,
    showing positions opened/closed hours in the future."""
    raw = {
        "instrument_token": 738561,
        "last_price": 1502.35,
        "volume_traded": 4_512_300,
        "last_trade_time": datetime(2026, 7, 31, 15, 50, 5),  # what a misconfigured IST-local fromtimestamp() would give
    }
    fixed_utc_now = datetime(2026, 7, 31, 9, 20, 5)

    with patch("app.ingestion.ticker.datetime") as mock_datetime:
        mock_datetime.utcnow.return_value = fixed_utc_now
        tick = normalize_tick(raw)

    assert tick.timestamp == fixed_utc_now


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
        self.unsubscribed = None
        self.mode_set = None
        self.closed = False
        self.subscribe_calls = 0

    def connect(self, threaded=True):
        pass  # test drives callbacks manually instead of opening a real socket

    def close(self):
        self.closed = True

    def subscribe(self, tokens):
        self.subscribed = tokens
        self.subscribe_calls += 1

    def unsubscribe(self, tokens):
        self.unsubscribed = tokens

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


@pytest.mark.asyncio
async def test_subscribe_before_connect_only_updates_token_list():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        ticker_cls=FakeKiteTicker,
    )
    ingestor.subscribe([222])

    assert ingestor.instrument_tokens == [111, 222]
    assert ingestor.ticker.subscribed is None  # not connected yet — nothing pushed to the live socket


@pytest.mark.asyncio
async def test_subscribe_after_connect_pushes_new_tokens_to_the_live_socket():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        ticker_cls=FakeKiteTicker,
    )
    await ingestor.start()
    ingestor.ticker.on_connect(ingestor.ticker, {})

    ingestor.subscribe([222])

    assert ingestor.instrument_tokens == [111, 222]
    assert ingestor.ticker.subscribed == [222]  # only the NEW token, not a re-subscribe of everything
    assert ingestor.ticker.mode_set == ("full", [222])


@pytest.mark.asyncio
async def test_subscribe_ignores_a_token_already_tracked():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        ticker_cls=FakeKiteTicker,
    )
    await ingestor.start()
    ingestor.ticker.on_connect(ingestor.ticker, {})  # sets subscribed = [111] at connect time

    ingestor.subscribe([111])  # already tracked — no-op, must not re-push

    assert ingestor.instrument_tokens == [111]
    assert ingestor.ticker.subscribe_calls == 1  # only the initial connect's call, no re-push


@pytest.mark.asyncio
async def test_unsubscribe_after_connect_drops_the_token_and_calls_the_live_socket():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111, 222],
        ticker_cls=FakeKiteTicker,
    )
    await ingestor.start()
    ingestor.ticker.on_connect(ingestor.ticker, {})

    ingestor.unsubscribe([222])

    assert ingestor.instrument_tokens == [111]
    assert ingestor.ticker.unsubscribed == [222]


@pytest.mark.asyncio
async def test_reconnect_resubscribes_the_current_post_mutation_token_list():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        ticker_cls=FakeKiteTicker,
    )
    await ingestor.start()
    ingestor.ticker.on_connect(ingestor.ticker, {})  # first connect

    ingestor.subscribe([222])
    ingestor.unsubscribe([111])

    ingestor.ticker.on_connect(ingestor.ticker, {})  # reconnect — should resubscribe the CURRENT set, not the original

    assert ingestor.ticker.subscribed == [222]
    assert ingestor.ticker.mode_set == ("full", [222])


def test_stop_closes_the_ticker():
    ingestor = MarketDataIngestor(
        api_key="key",
        access_token="token",
        instrument_tokens=[111],
        ticker_cls=FakeKiteTicker,
    )
    ingestor.stop()
    assert ingestor.ticker.closed is True
