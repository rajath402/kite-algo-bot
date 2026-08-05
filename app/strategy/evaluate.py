"""Shared indicator->snapshot->signal evaluation, extracted so
TradingEngine's live bar-close and the selection screener's "would this fire
on this candidate" probe (app/selection/selector.py) run byte-identical
logic — no risk of the probe drifting from what a real engine would do.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Optional

from app.ingestion.candles import Candle
from app.strategy.base import MarketSnapshot, OpenPosition, Signal, Strategy
from app.strategy.indicators import IndicatorEngine


def build_snapshot(
    indicator_engine: IndicatorEngine,
    strategy: Strategy,
    instrument_token: int,
    tradingsymbol: str,
    timeframe: timedelta,
    candles: list[Candle],
) -> MarketSnapshot:
    indicators = indicator_engine.compute(instrument_token, timeframe, candles, strategy.required_indicators)
    return MarketSnapshot(instrument_token, tradingsymbol, timeframe, candles, indicators)


def compute_entry_signal(
    indicator_engine: IndicatorEngine,
    strategy: Strategy,
    instrument_token: int,
    tradingsymbol: str,
    timeframe: timedelta,
    candles: list[Candle],
    open_position: Optional[OpenPosition] = None,
) -> tuple[Signal, MarketSnapshot]:
    snapshot = build_snapshot(indicator_engine, strategy, instrument_token, tradingsymbol, timeframe, candles)
    return strategy.on_bar(snapshot, open_position), snapshot
