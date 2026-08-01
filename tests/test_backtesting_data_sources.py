from datetime import datetime, timedelta
from unittest.mock import MagicMock

FIVE_MIN = timedelta(minutes=5)


def test_csv_data_source_loads_fixture_in_order():
    from backtesting.data_sources import CSVDataSource

    source = CSVDataSource("backtesting/fixtures/sample_candles.csv")
    candles = source.load(
        instrument_token=1,
        tradingsymbol="RELIANCE",
        exchange="NSE",
        timeframe=FIVE_MIN,
        from_date=datetime(2025, 1, 1),
        to_date=datetime(2025, 1, 3),
    )

    assert len(candles) == 20
    assert candles[0].start_time == datetime(2025, 1, 2, 9, 15)
    assert candles[0].end_time == datetime(2025, 1, 2, 9, 20)
    assert candles[0].open == 2450.0
    assert candles[0].volume == 125000
    assert candles[-1].start_time == datetime(2025, 1, 2, 10, 50)
    # oldest -> newest
    assert all(candles[i].start_time < candles[i + 1].start_time for i in range(len(candles) - 1))


def test_csv_data_source_filters_to_date_range(tmp_path):
    from backtesting.data_sources import CSVDataSource

    csv_path = tmp_path / "candles.csv"
    csv_path.write_text(
        "date,open,high,low,close,volume\n"
        "2025-01-01 09:15:00,100,101,99,100.5,1000\n"
        "2025-01-02 09:15:00,101,102,100,101.5,1100\n"
        "2025-01-03 09:15:00,102,103,101,102.5,1200\n"
    )
    source = CSVDataSource(csv_path)

    candles = source.load(1, "X", "NSE", timedelta(minutes=1), datetime(2025, 1, 2), datetime(2025, 1, 3, 23, 59))

    assert len(candles) == 2
    assert candles[0].start_time == datetime(2025, 1, 2, 9, 15)


def test_csv_data_source_defaults_missing_volume_column_to_zero(tmp_path):
    from backtesting.data_sources import CSVDataSource

    csv_path = tmp_path / "candles.csv"
    csv_path.write_text("date,open,high,low,close\n2025-01-01 09:15:00,100,101,99,100.5\n")
    source = CSVDataSource(csv_path)

    candles = source.load(1, "X", "NSE", timedelta(minutes=1), datetime(2025, 1, 1), datetime(2025, 1, 2))

    assert candles[0].volume == 0


def test_csv_data_source_ignores_extra_columns_like_yahoo_adj_close(tmp_path):
    from backtesting.data_sources import CSVDataSource

    csv_path = tmp_path / "candles.csv"
    csv_path.write_text(
        "Date,Open,High,Low,Close,Adj Close,Volume\n" "2025-01-01 09:15:00,100,101,99,100.5,100.4,1000\n"
    )
    source = CSVDataSource(csv_path)

    candles = source.load(1, "X", "NSE", timedelta(minutes=1), datetime(2025, 1, 1), datetime(2025, 1, 2))

    assert len(candles) == 1
    assert candles[0].close == 100.5


def test_csv_data_source_accepts_date_only_rows(tmp_path):
    from backtesting.data_sources import CSVDataSource

    csv_path = tmp_path / "daily.csv"
    csv_path.write_text("date,open,high,low,close,volume\n2025-01-01,100,105,99,103,50000\n")
    source = CSVDataSource(csv_path)

    candles = source.load(1, "X", "NSE", timedelta(days=1), datetime(2025, 1, 1), datetime(2025, 1, 2))

    assert candles[0].start_time == datetime(2025, 1, 1)


def test_csv_data_source_raises_clear_error_on_malformed_row(tmp_path):
    from backtesting.data_sources import CSVDataSource

    csv_path = tmp_path / "bad.csv"
    csv_path.write_text("date,open,high,low,close,volume\nnot-a-date,100,101,99,100.5,1000\n")
    source = CSVDataSource(csv_path)

    try:
        source.load(1, "X", "NSE", timedelta(minutes=1), datetime(2025, 1, 1), datetime(2025, 1, 2))
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "line 2" in str(exc)


def test_kite_historical_data_source_delegates_to_shared_helper():
    from backtesting.data_sources import KiteHistoricalDataSource

    kite = MagicMock()
    kite.historical_data.return_value = [
        {"date": datetime(2025, 1, 1, 9, 15), "open": 100, "high": 101, "low": 99, "close": 100.5, "volume": 1000},
    ]
    source = KiteHistoricalDataSource(kite)

    candles = source.load(738561, "RELIANCE", "NSE", FIVE_MIN, datetime(2025, 1, 1), datetime(2025, 1, 2))

    assert len(candles) == 1
    assert candles[0].instrument_token == 738561
    assert candles[0].end_time == datetime(2025, 1, 1, 9, 20)
    kite.historical_data.assert_called_once_with(738561, datetime(2025, 1, 1), datetime(2025, 1, 2), "5minute")


def test_kite_historical_data_source_rejects_unmapped_timeframe():
    from backtesting.data_sources import KiteHistoricalDataSource

    kite = MagicMock()
    source = KiteHistoricalDataSource(kite)

    try:
        source.load(1, "X", "NSE", timedelta(minutes=7), datetime(2025, 1, 1), datetime(2025, 1, 2))
        assert False, "expected ValueError"
    except ValueError as exc:
        assert "timeframe" in str(exc)
    kite.historical_data.assert_not_called()
