"""Compares local state against the broker's own view — the "broker is
ground truth" principle stated in app/persistence/models.py, finally given
an implementation. Used both at startup (before the production runner
allows any new entry) and periodically while running (app/runner.py).

Paper mode has no real broker positions to compare against, so every entry
point here is a guarded no-op in that mode — not an accident of empty data.

Fail-closed: if the broker itself can't be reached to check, that is treated
as a mismatch, never as silent agreement.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass

from sqlmodel import select

from app.alerts.telegram import alert_reconciliation_mismatch
from app.config import TradingMode
from app.execution.order_executor import find_orders_by_tag
from app.persistence.models import EventLog, OrderIntent, Position, RuntimeConfig

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Mismatch:
    kind: str  # LOCAL_POSITION_NOT_AT_BROKER | BROKER_POSITION_NOT_LOCAL | QUANTITY_MISMATCH | RECONCILIATION_CHECK_FAILED
    tradingsymbol: str
    detail: str

    def __str__(self) -> str:
        return f"{self.kind} ({self.tradingsymbol}): {self.detail}"


@dataclass(frozen=True)
class ReconciliationResult:
    mismatches: list[Mismatch]
    skipped: bool
    skip_reason: str = ""


def resolve_pending_intents(session, kite) -> int:
    """Any OrderIntent left PENDING/UNKNOWN (only possible from a hard crash
    mid-order) is resolved by tag lookup, same as
    order_executor._reconcile_ambiguous_order already does per-order — so a
    crash never leaves an intent stuck in limbo forever."""
    pending = session.exec(select(OrderIntent).where(OrderIntent.status.in_(["PENDING", "UNKNOWN"]))).all()
    for intent in pending:
        matching = find_orders_by_tag(kite, intent.id)
        intent.status = "CONFIRMED" if matching else "FAILED"
        if matching:
            intent.kite_order_id = matching[0].get("order_id")
        session.add(intent)
    if pending:
        session.commit()
    return len(pending)


def check_reconciliation(session, kite) -> ReconciliationResult:
    """Compares local OPEN Position rows against kite.positions()["net"],
    keyed by (tradingsymbol, exchange)."""
    try:
        broker_net = {
            (p["tradingsymbol"], p["exchange"]): p for p in kite.positions()["net"] if p["quantity"] != 0
        }
    except Exception as exc:
        return ReconciliationResult(
            mismatches=[Mismatch("RECONCILIATION_CHECK_FAILED", "*", f"could not fetch kite.positions(): {exc}")],
            skipped=False,
        )

    local_open = {
        (p.tradingsymbol, p.exchange): p
        for p in session.exec(select(Position).where(Position.status == "OPEN")).all()
    }

    mismatches: list[Mismatch] = []
    for key, local in local_open.items():
        broker = broker_net.get(key)
        if broker is None:
            mismatches.append(
                Mismatch("LOCAL_POSITION_NOT_AT_BROKER", key[0], f"local OPEN position (qty={local.quantity}) has no matching broker position")
            )
        elif abs(broker["quantity"]) != local.quantity:
            mismatches.append(
                Mismatch("QUANTITY_MISMATCH", key[0], f"local quantity={local.quantity}, broker quantity={broker['quantity']}")
            )
    for key, broker in broker_net.items():
        if key not in local_open:
            mismatches.append(
                Mismatch("BROKER_POSITION_NOT_LOCAL", key[0], f"broker holds quantity={broker['quantity']} with no local record")
            )

    return ReconciliationResult(mismatches=mismatches, skipped=False)


def apply_reconciliation_halt(session, result: ReconciliationResult, source: str) -> None:
    config = session.get(RuntimeConfig, 1)
    config.reconciliation_halted = True
    session.add(config)
    session.add(
        EventLog(
            event_type="RECONCILIATION_HALT",
            message=f"Reconciliation disagreement from {source} — new entries blocked: {result.mismatches}",
            payload=json.dumps({"source": source, "mismatches": [m.detail for m in result.mismatches]}),
        )
    )
    session.commit()
    logger.warning("RECONCILIATION HALT (%s): %s", source, result.mismatches)
    alert_reconciliation_mismatch(result.mismatches, urgent=True)


def run_startup_reconciliation(session, config: RuntimeConfig) -> ReconciliationResult:
    """No-op in PAPER mode. In LIVE mode: resolves any dangling order
    intents first, then compares positions; any mismatch (including a
    failure to even check) halts new entries via apply_reconciliation_halt."""
    if config.trading_mode != TradingMode.LIVE:
        return ReconciliationResult(mismatches=[], skipped=True, skip_reason="paper mode — nothing to reconcile")

    from app.broker.kite_client import get_kite

    kite = get_kite()
    resolve_pending_intents(session, kite)
    result = check_reconciliation(session, kite)
    if result.mismatches:
        apply_reconciliation_halt(session, result, source="startup")
    return result
