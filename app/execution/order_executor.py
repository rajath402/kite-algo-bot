"""The single writer to Kite's order endpoints (live mode) and to the paper
simulator (paper mode) — both paths go through the same intent-first flow so
paper and live behave identically from the caller's point of view.

Idempotency contract (per the plan): a PENDING OrderIntent row is written
BEFORE any call to place_order, keyed by a UUID that's also sent as Kite's
order `tag`. On any ambiguous failure (network error, timeout — anything
where we don't know if the order actually reached the exchange), we query
kite.orders() by that tag before ever deciding to retry. We never blind-
retry a real order.
"""

from __future__ import annotations

import json
import time
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Optional

from sqlmodel import Session

from app.broker.kite_client import get_kite
from app.config import InstrumentMode, TradingMode
from app.persistence.models import EventLog, Order, OrderIntent, Position
from paper_trading.simulator import PaperPosition, PaperTradingSimulator


def find_orders_by_tag(kite, tag: str) -> list[dict]:
    """Looks up orders by Kite's `tag` field — the idempotency anchor used
    everywhere an ambiguous order outcome needs resolving before ever
    retrying or reconciling local state against the broker."""
    try:
        return [o for o in kite.orders() if o.get("tag") == tag]
    except Exception:
        return []


@dataclass(frozen=True)
class OrderRequest:
    strategy_name: str
    instrument_mode: InstrumentMode
    tradingsymbol: str
    exchange: str
    transaction_type: str  # BUY | SELL
    quantity: int
    product: str  # MIS for intraday equity
    order_type: str = "MARKET"
    price: Optional[float] = None
    trigger_price: Optional[float] = None


class OrderExecutor:
    def __init__(self, simulator: Optional[PaperTradingSimulator] = None):
        self.simulator = simulator or PaperTradingSimulator()

    def open_position(
        self,
        session: Session,
        request: OrderRequest,
        mode: TradingMode,
        fill_price: float,
        fill_time: datetime,
        stop_loss: Optional[float] = None,
        target: Optional[float] = None,
        reason: Optional[str] = None,
        entry_context: Optional[dict] = None,
    ) -> Optional[Position]:
        """Returns None (no Position created) if the order did not actually
        go through — a live order failure must never be recorded as an open
        position."""
        intent = self._create_intent(session, request, mode)
        self._submit(session, intent, request, mode)
        if intent.status != "CONFIRMED":
            return None

        direction = "LONG" if request.transaction_type == "BUY" else "SHORT"
        position = Position(
            opening_intent_id=intent.id,
            strategy_name=request.strategy_name,
            instrument_mode=request.instrument_mode,
            tradingsymbol=request.tradingsymbol,
            exchange=request.exchange,
            direction=direction,
            quantity=request.quantity,
            mode=mode,
            entry_price=fill_price,
            entry_time=fill_time,
            stop_loss=stop_loss,
            target=target,
            entry_reason=reason,
            entry_context=json.dumps(entry_context) if entry_context is not None else None,
        )
        session.add(position)
        session.commit()
        session.refresh(position)
        return position

    def close_position(
        self,
        session: Session,
        position: Position,
        request: OrderRequest,
        mode: TradingMode,
        exit_price: float,
        exit_time: datetime,
        reason: Optional[str] = None,
    ) -> Optional[Position]:
        """Returns None (position left untouched, still OPEN) if the closing
        order did not actually go through."""
        intent = self._create_intent(session, request, mode)
        self._submit(session, intent, request, mode)
        if intent.status != "CONFIRMED":
            return None

        paper_position = PaperPosition(
            strategy_name=position.strategy_name,
            tradingsymbol=position.tradingsymbol,
            direction=position.direction,
            quantity=position.quantity,
            entry_price=position.entry_price,
            entry_time=position.entry_time,
            stop_loss=position.stop_loss,
            target=position.target,
        )
        closed = self.simulator.close_position(
            paper_position, exit_price, exit_time, instrument_mode=position.instrument_mode
        )

        position.exit_price = closed.exit_price
        position.exit_time = closed.exit_time
        position.status = "CLOSED"
        position.gross_pnl = closed.gross_pnl
        position.costs = closed.costs
        position.net_pnl = closed.net_pnl
        position.exit_reason = reason
        session.add(position)
        session.commit()
        session.refresh(position)
        return position

    # -- intent lifecycle --------------------------------------------------

    def _create_intent(self, session: Session, request: OrderRequest, mode: TradingMode) -> OrderIntent:
        intent = OrderIntent(
            id=uuid.uuid4().hex,
            strategy_name=request.strategy_name,
            instrument_mode=request.instrument_mode,
            tradingsymbol=request.tradingsymbol,
            exchange=request.exchange,
            transaction_type=request.transaction_type,
            quantity=request.quantity,
            order_type=request.order_type,
            product=request.product,
            price=request.price,
            trigger_price=request.trigger_price,
            mode=mode,
            status="PENDING",
            raw_request=json.dumps(asdict(request), default=str),
        )
        session.add(intent)
        session.commit()
        session.refresh(intent)
        return intent

    def _submit(self, session: Session, intent: OrderIntent, request: OrderRequest, mode: TradingMode) -> None:
        if mode == TradingMode.PAPER:
            self._mark_confirmed(session, intent, kite_order_id=None)
            return
        self._place_live_order(session, intent, request)

    def _mark_confirmed(self, session: Session, intent: OrderIntent, kite_order_id: Optional[str]) -> None:
        intent.status = "CONFIRMED"
        intent.kite_order_id = kite_order_id
        intent.last_checked_at = datetime.utcnow()
        session.add(intent)
        session.commit()

    def _place_live_order(self, session: Session, intent: OrderIntent, request: OrderRequest) -> None:
        kite = get_kite()
        started = time.monotonic()
        try:
            kite_order_id = kite.place_order(
                variety=kite.VARIETY_REGULAR,
                exchange=request.exchange,
                tradingsymbol=request.tradingsymbol,
                transaction_type=request.transaction_type,
                quantity=request.quantity,
                product=request.product,
                order_type=request.order_type,
                price=request.price,
                trigger_price=request.trigger_price,
                tag=intent.id,
            )
        except Exception as exc:  # ambiguous: did it reach the exchange or not?
            self._reconcile_ambiguous_order(session, intent, str(exc))
            return
        intent.broker_latency_ms = (time.monotonic() - started) * 1000

        self._mark_confirmed(session, intent, kite_order_id=kite_order_id)
        session.add(
            Order(
                intent_id=intent.id,
                kite_order_id=kite_order_id,
                tradingsymbol=request.tradingsymbol,
                exchange=request.exchange,
                transaction_type=request.transaction_type,
                quantity=request.quantity,
                price=request.price,
                status="CONFIRMED",
                mode=intent.mode,
            )
        )
        session.commit()

    def _reconcile_ambiguous_order(self, session: Session, intent: OrderIntent, error: str) -> None:
        """Never blind-retry: ask Kite whether an order tagged with this
        intent's id actually went through before deciding FAILED vs CONFIRMED."""
        kite = get_kite()
        intent.raw_response = error

        matching = find_orders_by_tag(kite, intent.id)

        if matching:
            intent.status = "CONFIRMED"
            intent.kite_order_id = matching[0].get("order_id")
        else:
            intent.status = "FAILED"

        intent.last_checked_at = datetime.utcnow()
        session.add(intent)
        session.commit()

        session.add(
            EventLog(
                event_type="ORDER_RECONCILIATION",
                message=f"Ambiguous order failure for intent {intent.id}: {error}",
                payload=json.dumps({"intent_id": intent.id, "resolved_status": intent.status}),
            )
        )
        session.commit()
