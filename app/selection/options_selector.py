"""Index Options auto-trading: for every ENABLED index, resolves the
underlying futures contract that generates its trade signals (the exact
same contract Phase 1's Futures module would use — see
app/selection/contracts.py::resolve_futures_contract) and keeps exactly
one OptionsTradingEngine subscribed to it, rolling to the next contract as
expiry approaches. Mirrors app/selection/futures_selector.py's shape
closely — same no-ranking, one-engine-per-enabled-index design — since the
SIGNAL side of this module is mechanically identical to the Futures
module; only what happens when a strategy actually fires (buy a CE/PE
rather than trade the future itself — see app/options_engine.py) differs.

The actual option positions this engine's strategies open/close are
tracked as ordinary Position rows (Position.underlying_tradingsymbol links
each one back to the signal source), never here. When a signal source is
demoted (its index got disabled, or its underlying contract rolled), every
option position still open on it is force-closed first — the engine that
would have generated their exits is about to stop existing, so leaving
them open would orphan them.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlmodel import select

from app.alerts.telegram import alert_trade_exit
from app.ingestion.candles import Candle
from app.ingestion.kite_history import fetch_candles
from app.persistence.models import ActiveInstrument, EventLog, OptionsIndexWatchlist, Position, RuntimeConfig
from app.scheduling.squareoff import close_open_position

logger = logging.getLogger(__name__)

DECISION_ACTIVE = "active"
DECISION_ROLLED = "rolled_to_new_contract"
DECISION_DISABLED = "disabled"
DECISION_UNRESOLVED = "contract_unresolved"

PROMOTED_BY = "options_index_signal"


@dataclass(frozen=True)
class OptionsSignalPromotionCandidate:
    instrument_token: int
    tradingsymbol: str
    exchange: str
    index_name: str
    candles: list[Candle]


@dataclass
class OptionsSelectionDecision:
    promote: list[OptionsSignalPromotionCandidate] = field(default_factory=list)
    demote: list[int] = field(default_factory=list)  # instrument_tokens


def evaluate_options_watchlist(session, kite, config: RuntimeConfig, active_tokens: set[int]) -> OptionsSelectionDecision:
    if not config.options_enabled:
        return OptionsSelectionDecision()

    from app.selection.contracts import resolve_futures_contract  # deferred: avoids importing kite-call machinery when the module is disabled

    timeframe = timedelta(minutes=config.bar_timeframe_minutes)
    rows = session.exec(select(OptionsIndexWatchlist)).all()
    today = datetime.utcnow().date()

    promote: list[OptionsSignalPromotionCandidate] = []
    demote: list[int] = []

    for row in rows:
        if not row.enabled:
            if row.signal_instrument_token is not None and row.signal_instrument_token in active_tokens:
                demote.append(row.signal_instrument_token)
                row.last_decision = DECISION_DISABLED
                row.last_decision_detail = f"{row.index_name} disabled — no longer trading options on it."
            continue

        try:
            contract = resolve_futures_contract(kite, row.index_name, today, config.options_rollover_days_before_expiry)
        except Exception:
            logger.exception("Options: signal-contract resolution failed for %s", row.index_name)
            row.last_decision = DECISION_UNRESOLVED
            row.last_decision_detail = "Could not resolve a current NFO futures contract to generate signals from."
            continue

        if row.signal_instrument_token == contract.instrument_token and contract.instrument_token in active_tokens:
            row.last_decision = DECISION_ACTIVE
            row.last_decision_detail = f"Generating signals from {contract.tradingsymbol} (expiry {contract.expiry})."
            continue

        rolling = row.signal_instrument_token is not None and row.signal_instrument_token in active_tokens
        if rolling:
            demote.append(row.signal_instrument_token)
            row.rollover_count += 1
            row.last_rollover_at = datetime.utcnow()

        intraday = _fetch_intraday(kite, contract.instrument_token, timeframe)
        row.signal_tradingsymbol = contract.tradingsymbol
        row.signal_instrument_token = contract.instrument_token
        row.signal_expiry = contract.expiry.isoformat()
        row.last_decision = DECISION_ROLLED if rolling else DECISION_ACTIVE
        row.last_decision_detail = f"Now generating signals from {contract.tradingsymbol} (expiry {contract.expiry})."
        promote.append(
            OptionsSignalPromotionCandidate(
                contract.instrument_token, contract.tradingsymbol, contract.exchange, row.index_name, intraday
            )
        )

    actually_demoted = _apply(session, promote, demote)
    return OptionsSelectionDecision(promote=promote, demote=actually_demoted)


def _fetch_intraday(kite, token: int, timeframe: timedelta) -> list[Candle]:
    try:
        return fetch_candles(kite, token, timeframe)
    except Exception:
        logger.exception("Intraday candle fetch failed for instrument_token %s", token)
        return []


def _apply(session, promote: list[OptionsSignalPromotionCandidate], demote: list[int]) -> list[int]:
    actually_demoted: list[int] = []

    for token in demote:
        row = session.get(ActiveInstrument, token)
        if row is None:
            continue

        open_positions = session.exec(
            select(Position).where(Position.underlying_tradingsymbol == row.tradingsymbol, Position.status == "OPEN")
        ).all()

        all_closed = True
        for position in open_positions:
            outcome, closed = close_open_position(session, position, reason="demoted (options index disabled/rolled)")
            if outcome == "failed":
                all_closed = False
                logger.warning(
                    "Options: could not close %s while demoting its signal source %s", position.tradingsymbol, row.tradingsymbol
                )
                continue
            if outcome == "closed":
                alert_trade_exit(closed.strategy_name, closed.tradingsymbol, closed.net_pnl or 0.0)
                session.add(
                    EventLog(
                        event_type="OPTIONS_POSITION_CLOSED_FOR_DEMOTION",
                        message=f"{position.tradingsymbol}: closed — its signal source {row.tradingsymbol} is being demoted",
                    )
                )
            else:  # "already_flat"
                session.add(
                    EventLog(
                        event_type="SQUAREOFF_ALREADY_FLAT_AT_BROKER",
                        message=f"{position.tradingsymbol}: demoted-signal position was already flat at the broker",
                    )
                )

        if not all_closed:
            continue  # veto: leave the signal engine running until every position on it is actually closeable

        session.add(EventLog(event_type="OPTIONS_SIGNAL_DEMOTED", message=f"Demoted options signal source {row.tradingsymbol}"))
        session.delete(row)
        actually_demoted.append(token)

    for candidate in promote:
        session.add(
            ActiveInstrument(
                instrument_token=candidate.instrument_token,
                tradingsymbol=candidate.tradingsymbol,
                exchange=candidate.exchange,
                promoted_by_strategy=PROMOTED_BY,
            )
        )
        session.add(
            EventLog(
                event_type="OPTIONS_SIGNAL_PROMOTED",
                message=f"{candidate.index_name}: now generating signals from {candidate.tradingsymbol}",
            )
        )

    session.commit()
    return actually_demoted
