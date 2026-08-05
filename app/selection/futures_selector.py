"""Index Futures auto-trading: for every ENABLED index (NIFTY/BANKNIFTY/
FINNIFTY/MIDCPNIFTY), resolves its currently-in-force contract
(app/selection/contracts.py) and keeps exactly one TradingEngine running
for it. Deliberately much simpler than app/selection/selector.py's equity
auto-selection: there's no ranking or rotation among alternatives, since
the user has already chosen which indices to trade — this only handles
keeping each one on the RIGHT contract as expiries roll over, and
stopping/closing when an index gets disabled.

Reuses ActiveInstrument (app/persistence/models.py) as the durable
"what's currently running" record — it's already fully instrument-
agnostic (keyed by instrument_token, no equity-specific fields required),
the exact same table equity auto-selection uses. promoted_by_strategy is
set to a fixed placeholder here (not a specific firing strategy) since,
unlike equity's ranked promotion, a futures contract is activated because
its INDEX was enabled — ownership of whichever position eventually opens
is still decided per-signal by whichever of the 5 futures strategies
fires first, exactly like legacy single-instrument mode.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from sqlmodel import select

from app.alerts.telegram import alert_trade_exit
from app.ingestion.candles import Candle
from app.ingestion.kite_history import fetch_candles
from app.persistence.models import ActiveInstrument, EventLog, FuturesIndexWatchlist, Position, RuntimeConfig
from app.scheduling.squareoff import close_open_position

logger = logging.getLogger(__name__)

DECISION_ACTIVE = "active"
DECISION_ROLLED = "rolled_to_new_contract"
DECISION_DISABLED = "disabled"
DECISION_UNRESOLVED = "contract_unresolved"

PROMOTED_BY = "futures_index_enabled"


@dataclass(frozen=True)
class FuturesPromotionCandidate:
    instrument_token: int
    tradingsymbol: str
    exchange: str
    index_name: str
    candles: list[Candle]


@dataclass
class FuturesSelectionDecision:
    promote: list[FuturesPromotionCandidate] = field(default_factory=list)
    demote: list[int] = field(default_factory=list)  # instrument_tokens


def evaluate_futures_watchlist(session, kite, config: RuntimeConfig, active_tokens: set[int]) -> FuturesSelectionDecision:
    if not config.futures_enabled:
        return FuturesSelectionDecision()

    from app.selection.contracts import resolve_futures_contract  # deferred: avoids importing kite-call machinery when the module is disabled

    timeframe = timedelta(minutes=config.bar_timeframe_minutes)
    rows = session.exec(select(FuturesIndexWatchlist)).all()
    today = datetime.utcnow().date()

    promote: list[FuturesPromotionCandidate] = []
    demote: list[int] = []

    for row in rows:
        if not row.enabled:
            if row.instrument_token is not None and row.instrument_token in active_tokens:
                demote.append(row.instrument_token)
                row.last_decision = DECISION_DISABLED
                row.last_decision_detail = f"{row.index_name} disabled — no longer traded."
            continue

        try:
            contract = resolve_futures_contract(kite, row.index_name, today, config.futures_rollover_days_before_expiry)
        except Exception:
            logger.exception("Futures contract resolution failed for %s", row.index_name)
            row.last_decision = DECISION_UNRESOLVED
            row.last_decision_detail = "Could not resolve a current NFO futures contract — check the index name."
            continue

        if row.instrument_token == contract.instrument_token and contract.instrument_token in active_tokens:
            row.last_decision = DECISION_ACTIVE
            row.last_decision_detail = f"Trading {contract.tradingsymbol} (expiry {contract.expiry})."
            continue

        rolling = row.instrument_token is not None and row.instrument_token in active_tokens
        if rolling:
            demote.append(row.instrument_token)
            row.rollover_count += 1
            row.last_rollover_at = datetime.utcnow()

        intraday = _fetch_intraday(kite, contract.instrument_token, timeframe)
        row.tradingsymbol = contract.tradingsymbol
        row.instrument_token = contract.instrument_token
        row.expiry = contract.expiry.isoformat()
        row.last_decision = DECISION_ROLLED if rolling else DECISION_ACTIVE
        row.last_decision_detail = f"Now trading {contract.tradingsymbol} (expiry {contract.expiry})."
        promote.append(
            FuturesPromotionCandidate(
                contract.instrument_token, contract.tradingsymbol, contract.exchange, row.index_name, intraday
            )
        )

    actually_demoted = _apply(session, promote, demote)
    return FuturesSelectionDecision(promote=promote, demote=actually_demoted)


def _fetch_intraday(kite, token: int, timeframe: timedelta) -> list[Candle]:
    try:
        return fetch_candles(kite, token, timeframe)
    except Exception:
        logger.exception("Intraday candle fetch failed for instrument_token %s", token)
        return []


def _apply(session, promote: list[FuturesPromotionCandidate], demote: list[int]) -> list[int]:
    actually_demoted: list[int] = []

    for token in demote:
        row = session.get(ActiveInstrument, token)
        if row is None:
            continue

        open_position = session.exec(
            select(Position).where(
                Position.tradingsymbol == row.tradingsymbol,
                Position.exchange == row.exchange,
                Position.status == "OPEN",
            )
        ).first()

        if open_position is not None:
            outcome, closed = close_open_position(session, open_position, reason="demoted (futures index disabled/rolled)")
            if outcome == "failed":
                logger.warning("Futures: could not close open position for %s while demoting — leaving it active", row.tradingsymbol)
                continue  # veto: an unclosable live position must keep its engine watching it
            if outcome == "closed":
                alert_trade_exit(closed.strategy_name, closed.tradingsymbol, closed.net_pnl or 0.0)
                session.add(
                    EventLog(
                        event_type="FUTURES_CONTRACT_DEMOTED",
                        message=f"{row.tradingsymbol}: closed an open position — contract rolled or index disabled",
                    )
                )
            else:  # "already_flat"
                session.add(
                    EventLog(
                        event_type="SQUAREOFF_ALREADY_FLAT_AT_BROKER",
                        message=f"{row.tradingsymbol}: demoted futures position was already flat at the broker",
                    )
                )
        else:
            session.add(
                EventLog(event_type="FUTURES_CONTRACT_DEMOTED", message=f"{row.tradingsymbol}: no longer tracked (rolled or disabled)")
            )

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
                event_type="FUTURES_CONTRACT_PROMOTED",
                message=f"{candidate.index_name}: now trading {candidate.tradingsymbol}",
            )
        )

    session.commit()
    return actually_demoted
