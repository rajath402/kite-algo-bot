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

Every WatchlistInstrument/ActiveInstrument row examined each cycle gets a
`last_decision`/`last_decision_detail` recorded — this is both the
dashboard's "why was this stock (not) selected" explain data AND, via
`last_screened_at`, the cache that lets a symbol already screened today
skip a redundant kite.historical_data() call entirely (durable across
restarts, unlike an in-memory cache — see app/ingestion/kite_history.py).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Union

from sqlmodel import select

from app.alerts.telegram import alert_trade_exit
from app.broker.kite_client import resolve_instrument_token
from app.ingestion.candles import Candle
from app.ingestion.kite_history import fetch_candles, fetch_daily_candles
from app.persistence.models import (
    ActiveInstrument,
    EventLog,
    Position,
    RuntimeConfig,
    SymbolScreeningCache,
    WatchlistInstrument,
)
from app.scheduling.squareoff import close_open_position
from app.selection.screener import LiquidityVolatilityThresholds, compute_atr_pct, compute_avg_volume, passes_filter
from app.strategy.base import SignalAction
from app.strategy.evaluate import compute_entry_signal
from app.strategy.indicators import IndicatorEngine
from app.strategy.registry import build_default_strategies

logger = logging.getLogger(__name__)

DECISION_FAILED_LIQUIDITY = "failed_liquidity"
DECISION_FAILED_VOLATILITY = "failed_volatility"
DECISION_NO_SIGNAL = "passed_filter_no_signal"
DECISION_OUTRANKED = "outranked"
DECISION_PROMOTED = "promoted"
DECISION_ACTIVE = "active"
DECISION_DEMOTED = "demoted"
DECISION_TOKEN_UNRESOLVED = "token_unresolved"
DECISION_NO_MARKET_DATA = "no_market_data"
DECISION_ERROR = "screening_error"

_ScreenableRow = Union[ActiveInstrument, WatchlistInstrument]


@dataclass(frozen=True)
class PromotionCandidate:
    instrument_token: int
    tradingsymbol: str
    exchange: str
    strategy_name: str
    candles: list[Candle]  # seeded intraday candles, so the new engine doesn't start blind
    avg_volume: float
    atr_pct: float


@dataclass(frozen=True)
class _RankedCandidate:
    """Either a currently-active instrument being re-ranked (is_active=True,
    row is its ActiveInstrument) or a fresh watchlist candidate that passed
    the liquidity/volatility filter and had at least one strategy fire
    (is_active=False, row is its WatchlistInstrument) — both compete in the
    exact same ranked pool every cycle, since holding a slot carries no
    protection of its own; only current rank does. fired_strategies preserves
    the 5 strategies' fixed priority order (EMA -> ORB -> RSI+VWAP ->
    Supertrend -> Bollinger); [0] is whichever fired first in that order,
    used as the resulting position's owner if a fresh candidate gets a slot.
    An already-active candidate's fired_strategies may legitimately be empty
    (nothing firing this bar doesn't evict it by itself — only ranking does).
    """

    row: _ScreenableRow
    token: int
    fired_strategies: list[str]
    candles: list[Candle]
    avg_volume: float
    atr_pct: float
    inr_volume: float  # avg_volume (shares) x latest close — turnover, comparable across stocks at any price level
    is_active: bool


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
    strategies = build_default_strategies()
    indicator_engine = IndicatorEngine()

    active_rows = {row.instrument_token: row for row in session.exec(select(ActiveInstrument)).all()}
    all_watchlist_rows = session.exec(select(WatchlistInstrument)).all()
    watchlist_rows = [row for row in all_watchlist_rows if row.enabled]
    disabled_tokens = {row.instrument_token for row in all_watchlist_rows if not row.enabled and row.instrument_token is not None}

    ranked: list[_RankedCandidate] = []
    demote: list[int] = []
    demote_reasons: dict[int, str] = {}
    carried_over_count = 0  # active instruments left untouched this cycle (no data) — still occupy a real slot

    # Pass 1: re-screen and re-rank every CURRENTLY ACTIVE instrument exactly
    # like a fresh candidate — holding a slot carries no protection of its
    # own anymore, only current rank does (reselection can close a real open
    # position, not just an idle one — see close_open_position() below). An
    # instrument that fails the fundamental liquidity/volatility filter is
    # demoted (and any open position closed) unconditionally, regardless of
    # ranking; one that still passes is thrown into the same ranked pool as
    # every watchlist candidate below.
    for token, row in active_rows.items():
        try:
            # Disabling a watchlist row must actually stop an already-active
            # instrument from trading, not just exclude it from future
            # promotion (see app/selection/futures_selector.py, which already
            # does this) — checked first, before any Kite call, since
            # there's nothing left to screen for a symbol being force-demoted.
            if token in disabled_tokens:
                demote.append(token)
                demote_reasons[token] = f"{row.tradingsymbol} disabled from the watchlist — no longer traded."
                continue

            avg_volume, atr_pct = _screened_metrics(session, kite, row, config)
            if avg_volume is None:
                carried_over_count += 1  # can't judge without data — leave it active rather than guess
                continue
            if not passes_filter(avg_volume, atr_pct, thresholds):
                demote.append(token)
                demote_reasons[token] = "no longer passes the liquidity/volatility filter"
                continue

            intraday = _fetch_intraday(kite, token, timeframe)
            if not intraday:
                carried_over_count += 1  # can't judge without candles — leave it active rather than guess
                continue

            fired = _all_firing_strategies(strategies, indicator_engine, token, row.tradingsymbol, timeframe, intraday)
            inr_volume = avg_volume * intraday[-1].close
            ranked.append(_RankedCandidate(row, token, fired, intraday, avg_volume, atr_pct, inr_volume, is_active=True))
        except Exception:
            # Second line of defense (see _all_firing_strategies' own
            # isolation above): whatever it is, one active symbol's
            # unexpected failure must never discard every OTHER symbol's
            # result for this cycle -- carried over untouched, exactly like
            # the "couldn't judge, leave it active" cases above.
            logger.exception("Unexpected error screening active instrument %s (token %s) — leaving it active", row.tradingsymbol, token)
            carried_over_count += 1

    # Pass 2: full scan of every enabled watchlist candidate not already
    # active, exactly as before — every one is screened and, if it passes,
    # checked against all 5 strategies, regardless of whether slots look
    # full. A fresh candidate still needs >=1 fired strategy to even compete
    # (unlike an already-active row above), since promoting one with no
    # signal would open no trade.
    for row in watchlist_rows:
        try:
            if row.instrument_token in active_tokens:
                row.last_decision = DECISION_ACTIVE
                row.last_decision_detail = "Currently active — see the Currently Active Instruments table for when/why it was promoted."
                continue  # already trading; ActiveInstrument's own row tracks its live metrics

            token = _resolve_token(session, kite, row)
            if token is None:
                row.last_decision = DECISION_TOKEN_UNRESOLVED
                row.last_decision_detail = "Could not resolve a Kite instrument_token for this tradingsymbol/exchange."
                continue

            avg_volume, atr_pct = _screened_metrics(session, kite, row, config)
            if avg_volume is None:
                row.last_decision = DECISION_NO_MARKET_DATA
                row.last_decision_detail = "Kite returned no usable historical data for this instrument."
                continue

            if not passes_filter(avg_volume, atr_pct, thresholds):
                row.last_decision, row.last_decision_detail = _filter_failure_detail(
                    avg_volume, atr_pct, thresholds, config.watchlist_liquidity_lookback_days, config.watchlist_atr_period
                )
                continue

            intraday = _fetch_intraday(kite, token, timeframe)
            if not intraday:
                row.last_decision = DECISION_NO_MARKET_DATA
                row.last_decision_detail = "Passed the liquidity/volatility filter, but Kite returned no usable intraday candles to check for a signal."
                continue

            fired = _all_firing_strategies(strategies, indicator_engine, token, row.tradingsymbol, timeframe, intraday)
            if not fired:
                row.last_decision = DECISION_NO_SIGNAL
                row.last_decision_detail = (
                    f"Passed the liquidity/volatility filter (avg volume {avg_volume:,.0f}, ATR {atr_pct:.2f}%), "
                    "but none of the 5 strategies fired an entry signal on today's candles."
                )
                continue

            inr_volume = avg_volume * intraday[-1].close
            ranked.append(_RankedCandidate(row, token, fired, intraday, avg_volume, atr_pct, inr_volume, is_active=False))
        except Exception:
            # Second line of defense, same rationale as Pass 1 above -- one
            # watchlist candidate's unexpected failure must never discard
            # every other candidate's result for this cycle.
            logger.exception("Unexpected error screening watchlist candidate %s", row.tradingsymbol)
            row.last_decision = DECISION_ERROR
            row.last_decision_detail = "Unexpected error while screening this symbol this cycle — see the server log. Will retry next cycle."

    # Rank the unified pool — active holdings and fresh candidates compete on
    # equal footing: more strategies agreeing first (stronger conviction),
    # then INR turnover (comparable across stocks at any price level, unlike
    # raw share volume), then ATR% as a final tiebreak. Every cycle re-ranks
    # from scratch — no stickiness/incumbency bonus, so an in-trade position
    # can be closed purely because a marginally better-ranked candidate
    # appeared this cycle. That's a deliberate choice (favoring always
    # holding the current best-ranked set over avoiding churn), not an
    # oversight.
    ranked.sort(key=lambda c: (-len(c.fired_strategies), -c.inr_volume, -c.atr_pct))

    keep_slots = max(0, config.max_concurrent_instruments - carried_over_count)

    promote: list[PromotionCandidate] = []
    for rank, candidate in enumerate(ranked, start=1):
        keeping = rank <= keep_slots

        if candidate.is_active:
            if not keeping:
                demote.append(candidate.token)
                demote_reasons[candidate.token] = (
                    f"outranked this cycle (rank #{rank} of {len(ranked)} qualifying instruments, "
                    f"only {keep_slots} slot(s) available)"
                )
            else:
                candidate.row.last_decision = DECISION_ACTIVE
                candidate.row.last_decision_detail = (
                    f"Ranked #{rank} of {len(ranked)} this cycle: "
                    f"{len(candidate.fired_strategies)} strategy(ies) agreed"
                    + (f" [{', '.join(candidate.fired_strategies)}]" if candidate.fired_strategies else "")
                    + f", INR turnover ~₹{candidate.inr_volume:,.0f}, ATR {candidate.atr_pct:.2f}%."
                )
                session.add(candidate.row)
            continue

        if not keeping:
            candidate.row.last_decision = DECISION_OUTRANKED
            candidate.row.last_decision_detail = (
                f"{len(candidate.fired_strategies)} strategy(ies) agreed [{', '.join(candidate.fired_strategies)}], "
                f"INR turnover ~₹{candidate.inr_volume:,.0f}, ATR {candidate.atr_pct:.2f}% — "
                f"ranked #{rank} of {len(ranked)} qualifying candidates, but only {keep_slots} slot(s) were available this cycle."
            )
            continue

        owner_strategy = candidate.fired_strategies[0]  # fixed priority order — first-fired-in-order still owns the position
        candidate.row.last_decision = DECISION_PROMOTED
        candidate.row.last_decision_detail = (
            f"Promoted — {owner_strategy} fired (ranked #{rank} of {len(ranked)}: "
            f"{len(candidate.fired_strategies)} strategy(ies) agreed [{', '.join(candidate.fired_strategies)}], "
            f"INR turnover ~₹{candidate.inr_volume:,.0f}, ATR {candidate.atr_pct:.2f}%)."
        )
        promote.append(
            PromotionCandidate(
                candidate.token,
                candidate.row.tradingsymbol,
                candidate.row.exchange,
                owner_strategy,
                candidate.candles,
                candidate.avg_volume,
                candidate.atr_pct,
            )
        )

    actually_demoted = _apply(session, promote, demote, demote_reasons)
    return SelectionDecision(promote=promote, demote=actually_demoted)


def _screened_metrics(session, kite, row: _ScreenableRow, config: RuntimeConfig) -> tuple[Optional[float], float]:
    """Reuses row.last_avg_volume/last_atr_pct if this row was already
    screened today — daily candles don't change intraday, so this avoids a
    redundant kite.historical_data() call entirely, not just a faster
    lookup. Durable across restarts since it's persisted state, not an
    in-memory cache. Works on either an ActiveInstrument or a
    WatchlistInstrument row — both carry the same three cache fields.

    Falls back to SymbolScreeningCache (keyed by tradingsymbol, independent
    of this row's own lifecycle) before ever calling Kite — so a symbol
    that's removed from the watchlist and re-added the same day doesn't
    forget it was already screened just because it's now a brand-new row.
    """
    today = datetime.utcnow().date().isoformat()
    if row.last_screened_at is not None and row.last_screened_at.date().isoformat() == today:
        return row.last_avg_volume, row.last_atr_pct

    cached = session.exec(
        select(SymbolScreeningCache).where(SymbolScreeningCache.tradingsymbol == row.tradingsymbol)
    ).first()
    if cached is not None and cached.last_screened_at is not None and cached.last_screened_at.date().isoformat() == today:
        row.last_screened_at = cached.last_screened_at
        row.last_avg_volume = cached.last_avg_volume
        row.last_atr_pct = cached.last_atr_pct
        return cached.last_avg_volume, cached.last_atr_pct

    try:
        daily = fetch_daily_candles(kite, row.instrument_token, config.watchlist_liquidity_lookback_days)
    except Exception:
        logger.exception("Daily candle fetch failed for instrument_token %s", row.instrument_token)
        return None, 0.0

    avg_volume = compute_avg_volume(daily, config.watchlist_liquidity_lookback_days)
    atr_pct = compute_atr_pct(daily, config.watchlist_atr_period)
    screened_at = datetime.utcnow()

    row.last_screened_at = screened_at
    row.last_avg_volume = avg_volume
    row.last_atr_pct = atr_pct

    if cached is None:
        cached = SymbolScreeningCache(tradingsymbol=row.tradingsymbol, exchange=row.exchange)
    cached.last_screened_at = screened_at
    cached.last_avg_volume = avg_volume
    cached.last_atr_pct = atr_pct
    session.add(cached)

    return avg_volume, atr_pct


def _filter_failure_detail(
    avg_volume: float, atr_pct: float, thresholds: LiquidityVolatilityThresholds, lookback_days: int, atr_period: int
) -> tuple[str, str]:
    if avg_volume < thresholds.min_avg_volume:
        return DECISION_FAILED_LIQUIDITY, (
            f"Avg daily volume over the last {lookback_days} days is {avg_volume:,.0f}, "
            f"below the required {thresholds.min_avg_volume:,.0f}."
        )
    return DECISION_FAILED_VOLATILITY, (
        f"ATR over the last {atr_period} days is {atr_pct:.2f}% of price, "
        f"below the required {thresholds.min_atr_pct:.2f}%."
    )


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


def _all_firing_strategies(strategies, indicator_engine, token, tradingsymbol, timeframe, candles) -> list[str]:
    """Checks all 5 strategies (no early return) so ranking can see the full
    agreement count — not just whichever fires first in AVAILABLE_STRATEGIES'
    fixed priority order. Order of the returned list still follows that fixed
    priority order, since callers use [0] as the position owner.

    Each strategy's on_bar() is isolated: unlike every other per-symbol step
    in this module (_screened_metrics/_resolve_token/_fetch_intraday, all
    already individually wrapped), this used to be the one unprotected call
    -- one strategy throwing on one real symbol's real candle shape would
    silently discard the ENTIRE cycle's decision for every other symbol too
    (caught only by app.runner._run_selection_cycle's broad catch-all).
    A misbehaving strategy is treated as "didn't fire" for this symbol,
    never as a reason to abandon the whole screening cycle."""
    fired = []
    for strategy_name, strategy in strategies.items():
        try:
            signal, _snapshot = compute_entry_signal(indicator_engine, strategy, token, tradingsymbol, timeframe, candles, open_position=None)
        except Exception:
            logger.exception("Strategy %s raised while screening %s (token %s) — treating as no signal", strategy_name, tradingsymbol, token)
            continue
        if signal.action in (SignalAction.BUY, SignalAction.SELL):
            fired.append(strategy_name)
    return fired


def _close_position_for_demotion(session, row: ActiveInstrument, reason: str) -> bool:
    """If `row`'s instrument currently has an OPEN position, closes it via
    the same broker-safety path as every other forced-close in this app
    (app.scheduling.squareoff.close_open_position — live-mode "the broker is
    ground truth" reconciliation included). Returns False only when a close
    was attempted and the order didn't go through — the caller must then
    NOT demote this token, since removing its ActiveInstrument row (and, via
    app.runner._apply_selection_decision, its TradingEngine) while a real
    position is still open and unclosed would orphan it: nothing would be
    left watching it for exits, stop-loss, or the daily auto-squareoff to
    still find it via ActiveInstrument. Returns True if there was nothing to
    close, or the close succeeded (including "already flat at the broker")."""
    open_position = session.exec(
        select(Position).where(
            Position.tradingsymbol == row.tradingsymbol,
            Position.exchange == row.exchange,
            Position.status == "OPEN",
        )
    ).first()
    if open_position is None:
        return True

    outcome, closed = close_open_position(session, open_position, reason="demoted (outranked)")

    if outcome == "failed":
        logger.warning(
            "Selection: could not close open position for %s while demoting — leaving it active this cycle",
            row.tradingsymbol,
        )
        return False

    if outcome == "closed":
        session.add(
            EventLog(
                event_type="POSITION_CLOSED_FOR_RESELECTION",
                message=f"{row.tradingsymbol}: closed an open position — {reason}",
            )
        )
        alert_trade_exit(closed.strategy_name, closed.tradingsymbol, closed.net_pnl or 0.0)
    else:  # "already_flat"
        session.add(
            EventLog(
                event_type="SQUAREOFF_ALREADY_FLAT_AT_BROKER",
                message=f"{row.tradingsymbol}: demoted position was already flat at the broker",
            )
        )
    return True


def _apply(
    session, promote: list[PromotionCandidate], demote: list[int], demote_reasons: dict[int, str]
) -> list[int]:
    actually_demoted: list[int] = []

    for token in demote:
        row = session.get(ActiveInstrument, token)
        if row is None:
            continue

        reason = demote_reasons.get(token, "no longer passes the liquidity/volatility filter")
        if not _close_position_for_demotion(session, row, reason):
            continue  # veto: an unclosable live position must keep its engine watching it

        session.add(EventLog(event_type="WATCHLIST_INSTRUMENT_DEMOTED", message=f"Demoted {row.tradingsymbol} — {reason}"))
        watchlist_row = session.exec(
            select(WatchlistInstrument).where(
                WatchlistInstrument.tradingsymbol == row.tradingsymbol,
                WatchlistInstrument.exchange == row.exchange,
            )
        ).first()
        if watchlist_row is not None:
            watchlist_row.last_decision = DECISION_DEMOTED
            watchlist_row.last_decision_detail = f"Demoted — {reason}."
            session.add(watchlist_row)
        session.delete(row)
        actually_demoted.append(token)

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

    if promote or actually_demoted:
        session.add(
            EventLog(
                event_type="SELECTION_CYCLE_SUMMARY",
                message=f"Selection cycle: {len(promote)} promoted, {len(actually_demoted)} demoted",
            )
        )
    session.commit()
    return actually_demoted
