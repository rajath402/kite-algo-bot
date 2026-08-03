"""Regression tests for the IST-window bug: kiteconnect's historical_data()
sends whatever wall-clock fields a datetime has straight to Kite's API via
strftime(), with zero timezone conversion, and Kite reads that string as
IST. Using datetime.utcnow() directly (as this module originally did)
silently asks Kite for a window shifted ~5.5 hours off from what's
intended — confirmed empirically against a live account: it returned zero
candles for an actively-trading instrument, because the miscomputed window
landed in the pre-market overnight period.
"""

from datetime import datetime, timedelta
from unittest.mock import MagicMock, patch


def test_fetch_candles_builds_an_ist_wall_clock_window_not_raw_utc():
    from app.ingestion import kite_history

    fixed_utc_now = datetime(2026, 8, 3, 4, 26, 39)  # 09:56:39 IST
    kite = MagicMock()
    kite.historical_data.return_value = []

    with patch("app.ingestion.kite_history.datetime") as mock_datetime:
        mock_datetime.utcnow.return_value = fixed_utc_now
        kite_history.fetch_candles(kite, 111, timedelta(minutes=5))

    args, _ = kite.historical_data.call_args
    _, from_dt, to_dt, interval = args
    assert from_dt == datetime(2026, 8, 3, 9, 15, 0)  # market open, IST wall-clock
    assert to_dt == datetime(2026, 8, 3, 9, 56, 39)  # "now", converted to IST wall-clock
    assert interval == "5minute"


def test_fetch_candles_respects_an_explicitly_passed_window():
    from app.ingestion import kite_history

    kite = MagicMock()
    kite.historical_data.return_value = []
    explicit_from = datetime(2026, 8, 3, 9, 15)
    explicit_to = datetime(2026, 8, 3, 10, 0)

    kite_history.fetch_candles(kite, 111, timedelta(minutes=5), from_dt=explicit_from, to_dt=explicit_to)

    args, _ = kite.historical_data.call_args
    assert args[1] == explicit_from
    assert args[2] == explicit_to


def test_fetch_daily_candles_uses_ist_date_not_raw_utc_date():
    from app.ingestion import kite_history

    # 20:00 UTC on Aug 2 is already Aug 3 in IST (UTC+5:30) — a raw
    # datetime.utcnow()-based "today" would be off by a calendar day here.
    fixed_utc_now = datetime(2026, 8, 2, 20, 0, 0)
    kite = MagicMock()
    kite.historical_data.return_value = []

    with patch("app.ingestion.kite_history.datetime") as mock_datetime:
        mock_datetime.utcnow.return_value = fixed_utc_now
        kite_history.fetch_daily_candles(kite, 111, lookback_days=20)

    args, _ = kite.historical_data.call_args
    _, from_dt, to_dt, interval = args
    assert to_dt.date() == datetime(2026, 8, 3).date()  # IST date, not the UTC date (Aug 2)
    assert interval == "day"
