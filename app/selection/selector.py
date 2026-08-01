"""Auto-selection: screens WatchlistInstrument candidates and decides which
should be actively traded, replacing a fixed operator-picked tradingsymbol
with a small rotating basket the bot manages itself. Ships fully inert when
RuntimeConfig.auto_select_enabled is False — legacy single-instrument
behavior is completely untouched unless a user opts in from the dashboard.

Mirrors app/adaptive/selector.py's shape (a pure decision function; the
caller applies the DB/engine-pool side effects) but re-runs periodically
through the day rather than once, and its trigger is a liquidity/volatility
filter plus a live entry signal rather than historical P&L scoring.

Never touches a TradingEngine or MarketDataIngestor directly — app/runner.py
applies the SelectionDecision this returns to the actual engine pool. That
split is what makes this fully unit-testable with a mocked kite and a
throwaway DB session, no asyncio required.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional

from sqlmodel import select

from app.broker.kite_client import resolve_instrument_token
from app.ingestion.candles import Candle
from app.ingestion.kite_history import fetch_candles, fetch_daily_candles
from app.persistence.models import ActiveInstrument, EventLog, Position, RuntimeConfig, WatchlistInstrument
from app.selection.screener import LiquidityVolatilityThresholds, compute_atr_pct, compute_avg_volume, passes_filter
from app.strategy.base import SignalAction
from app.strategy.evaluate import compute_entry_signal
from app.strategy.indicators import IndicatorEngine
from app.strategy.registry import build_default_strategies

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PromotionCandidate:
    instrument_token: int
    tradingsymbol: str
    exchange: str
    strategy_name: str
    candles: list[Candle]  # seeded intraday candles, so the new engine doesn't start blind
    avg_volume: float
    atr_pct: float


@dataclass
class SelectionDecision:
    promote: list[PromotionCandidate] = field(default_factory=list)
    demote: list[int] = field(default_factory=list)  # instrument_tokens


def evaluate_watchlist(session, kite, config: RuntimeConfig, active_tokens: set[int]) -> SelectionDecision:
    if not config.auto_select_enabled:
        return SelectionDecision()

    thresholds = LiquidityVolatilityThresholds(
        min_avg_volume=config.watchlist_min_avg_volume, min_atr_pct=config.watchlist_min_atr_pct
    )
    timeframe = timedelta(minutes=config.bar_timeframe_minutes)

    active_rows = {row.instrument_token: row for row in session.exec(select(ActiveInstrument)).all()}

    demote: list[int] = []
    for token, row in active_rows.items():
        if _has_open_position(session, row.tradingsymbol, row.exchange):
            continue  # hard rule: never propose demoting a token with an open position
        avg_volume, atr_pct = _screen_daily(kite, token, config)
        if avg_volume is None:
            continue  # screening failed — leave it active rather than guess
        if not passes_filter(avg_volume, atr_pct, thresholds):
            demote.append(token)

    available_slots = max(0, config.max_concurrent_instruments - (len(active_tokens) - len(demote)))

    promote: list[PromotionCandidate] = []
    if available_slots > 0:
        strategies = build_default_strategies()
        indicator_engine = IndicatorEngine()
        watchlist_rows = session.exec(select(WatchlistInstrument).where(WatchlistInstrument.enabled.is_(True))).all()

        for row in watchlist_rows:
            if len(promote) >= available_slots:
                break
            token = _resolve_token(session, kite, row)
            if token is None or token in active_tokens:
                continue

            avg_volume, atr_pct = _screen_daily(kite, token, config)
            if avg_volume is None or not passes_filter(avg_volume, atr_pct, thresholds):
                continue

            intraday = _fetch_intraday(kite, token, timeframe)
            if not intraday:
                continue

            fired_strategy = _first_firing_strategy(
                strategies, indicator_engine, token, row.tradingsymbol, timeframe, intraday
            )
            if fired_strategy is None:
                continue

            promote.append(
                PromotionCandidate(token, row.tradingsymbol, row.exchange, fired_strategy, intraday, avg_volume, atr_pct)
            )

    _apply(session, promote, demote)
    return SelectionDecision(promote=promote, demote=demote)


def _has_open_position(session, tradingsymbol: str, exchange: str) -> bool:
    return (
        session.exec(
            select(Position).where(
                Position.tradingsymbol == tradingsymbol, Position.exchange == exchange, Position.status == "OPEN"
            )
        ).first()
        is not None
    )


def _screen_daily(kite, token: int, config: RuntimeConfig) -> tuple[Optional[float], float]:
    try:
        daily = fetch_daily_candles(kite, token, config.watchlist_liquidity_lookback_days)
    except Exception:
        logger.exception("Daily candle fetch failed for instrument_token %s", token)
        return None, 0.0
    avg_volume = compute_avg_volume(daily, config.watchlist_liquidity_lookback_days)
    atr_pct = compute_atr_pct(daily, config.watchlist_atr_period)
    return avg_volume, atr_pct


def _resolve_token(session, kite, row: WatchlistInstrument) -> Optional[int]:
    if row.instrument_token is not None:
        return row.instrument_token
    try:
        token = resolve_instrument_token(kite, row.tradingsymbol, row.exchange)
    except Exception:
        logger.exception("Could not resolve instrument_token for watchlist symbol %s", row.tradingsymbol)
        return None
    row.instrument_token = token
    session.add(row)
    session.commit()
    return token


def _fetch_intraday(kite, token: int, timeframe: timedelta) -> list[Candle]:
    try:
        return fetch_candles(kite, token, timeframe)
    except Exception:
        logger.exception("Intraday candle fetch failed for instrument_token %s", token)
        return []


def _first_firing_strategy(strategies, indicator_engine, token, tradingsymbol, timeframe, candles) -> Optional[str]:
    for strategy_name, strategy in strategies.items():
        signal = compute_entry_signal(indicator_engine, strategy, token, tradingsymbol, timeframe, candles, open_position=None)
        if signal.action in (SignalAction.BUY, SignalAction.SELL):
            return strategy_name
    return None


def _apply(session, promote: list[PromotionCandidate], demote: list[int]) -> None:
    for token in demote:
        row = session.get(ActiveInstrument, token)
        if row is not None:
            session.add(
                EventLog(
                    event_type="WATCHLIST_INSTRUMENT_DEMOTED",
                    message=f"Demoted {row.tradingsymbol} — no longer passes the liquidity/volatility filter",
                )
            )
            session.delete(row)

    for candidate in promote:
        session.add(
            ActiveInstrument(
                instrument_token=candidate.instrument_token,
                tradingsymbol=candidate.tradingsymbol,
                exchange=candidate.exchange,
                promoted_by_strategy=candidate.strategy_name,
                last_screened_at=datetime.utcnow(),
                last_avg_volume=candidate.avg_volume,
                last_atr_pct=candidate.atr_pct,
            )
        )
        session.add(
            EventLog(
                event_type="WATCHLIST_INSTRUMENT_PROMOTED",
                message=f"Promoted {candidate.tradingsymbol} — {candidate.strategy_name} fired an entry signal",
                payload=json.dumps({"avg_volume": candidate.avg_volume, "atr_pct": candidate.atr_pct}),
            )
        )

    if promote or demote:
        session.add(
            EventLog(
                event_type="SELECTION_CYCLE_SUMMARY",
                message=f"Selection cycle: {len(promote)} promoted, {len(demote)} demoted",
            )
        )
    session.commit()
