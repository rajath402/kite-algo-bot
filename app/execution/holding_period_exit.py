"""Per-position lifecycle rule, independent of P&L: a position open longer
than its instrument mode's own max_holding_minutes gets force-closed,
regardless of whether it's winning, losing, or flat. This is what actually
enforces "option-buying strategies should avoid long holds because of theta
decay" instead of just documenting it — nothing else in the codebase caps
how long a position can stay open by time alone (the stop-loss/target are
price-triggered, stale_loss_exit.py is P&L-triggered, and the EOD squareoff
only fires once, at day's end).

Mirrors app/execution/stale_loss_exit.py's exact shape: a portfolio-wide
check called once per bar close, using each Position's own entry_time,
reusing app/scheduling/squareoff.py::close_open_position() for the actual
close so live-mode broker-quantity reconciliation is identical to every
other forced-close path in this app.

max_holding_minutes is resolved per-position from RuntimeConfig's
futures_max_holding_minutes/options_max_holding_minutes override, falling
back to InstrumentProfile.default_max_holding_minutes when unset (None on
both for equity and futures = no cap, exactly today's behavior for those
two modes; 180 for options by default). A position whose resolved cap is
None is skipped entirely — this rule stays fully opt-in per mode.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Optional

from sqlmodel import select

from app.alerts.telegram import alert_trade_exit
from app.config import InstrumentMode
from app.instruments.profile import INSTRUMENT_PROFILES
from app.persistence.models import EventLog, Position, RuntimeConfig
from app.scheduling.squareoff import close_open_position

logger = logging.getLogger(__name__)


def _max_holding_minutes(config: RuntimeConfig, instrument_mode: InstrumentMode) -> Optional[int]:
    if instrument_mode == InstrumentMode.FUTURES:
        override = config.futures_max_holding_minutes
    elif instrument_mode == InstrumentMode.INDEX_OPTIONS:
        override = config.options_max_holding_minutes
    else:
        override = None
    if override is not None:
        return override
    return INSTRUMENT_PROFILES[instrument_mode].default_max_holding_minutes


def check_and_enforce(session, config: RuntimeConfig, as_of: datetime) -> None:
    for position in session.exec(select(Position).where(Position.status == "OPEN")).all():
        max_holding_minutes = _max_holding_minutes(config, position.instrument_mode)
        if max_holding_minutes is None:
            continue
        if as_of - position.entry_time < timedelta(minutes=max_holding_minutes):
            continue
        _force_exit(session, position, as_of - position.entry_time)


def _force_exit(session, position: Position, held_for: timedelta) -> None:
    outcome, closed = close_open_position(session, position, reason="holding-period cap")

    if outcome == "failed":
        logger.warning("Holding-period exit: could not close %s — will retry next bar", position.tradingsymbol)
        return

    if outcome == "closed":
        session.add(
            EventLog(
                event_type="HOLDING_PERIOD_EXIT",
                message=f"{position.tradingsymbol}: closed after {held_for} held (instrument_mode={position.instrument_mode.value})",
            )
        )
        session.commit()
        alert_trade_exit(closed.strategy_name, closed.tradingsymbol, closed.net_pnl or 0.0)
    else:  # "already_flat"
        session.add(
            EventLog(
                event_type="SQUAREOFF_ALREADY_FLAT_AT_BROKER",
                message=f"{position.tradingsymbol}: holding-period exit found it already flat at the broker",
            )
        )
        session.commit()
