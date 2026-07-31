from datetime import datetime, timedelta

from app.ingestion.candles import CandleAggregator, CandleStore, Tick

ONE_MIN = timedelta(minutes=1)


def _tick(price, minute, second=0, volume=0, day=1):
    return Tick(
        instrument_token=111,
        last_price=price,
        timestamp=datetime(2026, 7, day, 9, minute, second),
        volume_traded=volume,
    )


def test_ticks_within_same_bucket_update_ohlc_and_dont_close():
    agg = CandleAggregator(111, ONE_MIN)

    assert agg.on_tick(_tick(100, minute=15, second=0, volume=1000)) is None
    assert agg.on_tick(_tick(105, minute=15, second=20, volume=1200)) is None
    closed = agg.on_tick(_tick(98, minute=15, second=40, volume=1500))

    assert closed is None
    current = agg._current
    assert current.open == 100
    assert current.high == 105
    assert current.low == 98
    assert current.close == 98
    # first tick establishes the cumulative-volume baseline (contributes 0),
    # so the bar's volume is the delta from that baseline to the last tick
    assert current.volume == 500


def test_bucket_rollover_closes_previous_candle():
    agg = CandleAggregator(111, ONE_MIN)
    agg.on_tick(_tick(100, minute=15, second=0, volume=1000))
    agg.on_tick(_tick(110, minute=15, second=50, volume=1300))

    closed = agg.on_tick(_tick(111, minute=16, second=1, volume=1400))

    assert closed is not None
    assert closed.open == 100
    assert closed.high == 110
    assert closed.close == 110
    assert closed.start_time == datetime(2026, 7, 1, 9, 15)

    # the new candle should have started fresh with the rollover tick
    assert agg._current.open == 111
    assert agg._current.start_time == datetime(2026, 7, 1, 9, 16)


def test_volume_delta_resets_on_cumulative_volume_going_backwards():
    """KiteTicker's volume_traded is cumulative for the day; a same-or-lower
    reading than the previous tick means a new session started, not negative
    volume, so the delta must not go negative."""
    agg = CandleAggregator(111, ONE_MIN)
    agg.on_tick(_tick(100, minute=15, volume=5000, day=1))
    closed = agg.on_tick(_tick(101, minute=16, volume=200, day=2))

    assert closed.volume == 0  # last tick of day 1's candle had no legitimate delta to add there...
    assert agg._current.volume == 0


def test_candle_store_seed_history_used_after_reconnect():
    store = CandleStore()
    from app.ingestion.candles import Candle

    seed = [
        Candle(111, ONE_MIN, datetime(2026, 7, 1, 9, m), datetime(2026, 7, 1, 9, m), 1, 2, 0.5, 1.5, 100)
        for m in range(15, 20)
    ]
    store.seed_history(111, ONE_MIN, seed)

    assert len(store.history(111, ONE_MIN)) == 5
    assert store.history(111, ONE_MIN)[0].start_time == datetime(2026, 7, 1, 9, 15)


def test_candle_store_trims_history_to_max():
    store = CandleStore(max_history=3)
    for m in range(10):
        store.on_tick(_tick(100 + m, minute=m, volume=100 * (m + 1)), [ONE_MIN])
    # force-close the last in-progress bar by rolling over once more
    store.on_tick(_tick(200, minute=10, volume=2000), [ONE_MIN])

    history = store.history(111, ONE_MIN)
    assert len(history) <= 3
