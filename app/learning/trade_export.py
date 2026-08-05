"""Builds the "AI-ready" trade dataset: one CSV, one row per CLOSED
Position, reusing exactly the fields the Trade Recorder already writes
(app/execution/order_executor.py, app/engine.py, app/options_engine.py) --
no new capture, just a flattening/export step. Backs both the dashboard's
manual "Export Trade Dataset" button and the daily/manual AI analysis
pipeline (app/learning/pipeline.py), so there is exactly one implementation
of "what a trade dataset looks like."
"""

from __future__ import annotations

import csv
import io
import json
from datetime import datetime
from typing import Optional

from sqlmodel import Session, select

from app.persistence.models import Position

FIXED_COLUMNS = [
    "id",
    "strategy_name",
    "instrument_mode",
    "tradingsymbol",
    "exchange",
    "underlying_tradingsymbol",
    "direction",
    "quantity",
    "mode",
    "entry_price",
    "entry_time",
    "exit_price",
    "exit_time",
    "holding_minutes",
    "stop_loss",
    "target",
    "entry_reason",
    "exit_reason",
    "gross_pnl",
    "costs",
    "net_pnl",
    "mae",
    "mfe",
    "entry_iv",
    "entry_delta",
    "entry_gamma",
    "entry_theta",
    "entry_vega",
]


def _holding_minutes(position: Position) -> Optional[float]:
    if position.exit_time is None:
        return None
    return round((position.exit_time - position.entry_time).total_seconds() / 60, 2)


def _entry_context_dict(position: Position) -> dict:
    if not position.entry_context:
        return {}
    try:
        return json.loads(position.entry_context)
    except (TypeError, ValueError):
        return {}


def build_trade_csv(session: Session, since: Optional[datetime] = None) -> tuple[str, str]:
    """Returns (csv_text, filename). filename is trade_export_<YYYY-MM-DD>.csv,
    dated on the export moment (not the data range)."""
    query = select(Position).where(Position.status == "CLOSED")
    if since is not None:
        query = query.where(Position.exit_time >= since)
    positions = session.exec(query.order_by(Position.exit_time)).all()

    context_dicts = [_entry_context_dict(p) for p in positions]
    ctx_columns = sorted({f"ctx_{key}" for ctx in context_dicts for key in ctx})
    columns = FIXED_COLUMNS + ctx_columns

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)

    for position, ctx in zip(positions, context_dicts):
        row = [
            position.id,
            position.strategy_name,
            position.instrument_mode.value if hasattr(position.instrument_mode, "value") else position.instrument_mode,
            position.tradingsymbol,
            position.exchange,
            position.underlying_tradingsymbol or "",
            position.direction,
            position.quantity,
            position.mode.value if hasattr(position.mode, "value") else position.mode,
            position.entry_price,
            position.entry_time.isoformat() if position.entry_time else "",
            position.exit_price,
            position.exit_time.isoformat() if position.exit_time else "",
            _holding_minutes(position),
            position.stop_loss,
            position.target,
            position.entry_reason or "",
            position.exit_reason or "",
            position.gross_pnl,
            position.costs,
            position.net_pnl,
            position.mae,
            position.mfe,
            position.entry_iv,
            position.entry_delta,
            position.entry_gamma,
            position.entry_theta,
            position.entry_vega,
        ]
        row.extend(ctx.get(col[len("ctx_"):], "") for col in ctx_columns)
        writer.writerow(["" if v is None else v for v in row])

    filename = f"trade_export_{datetime.utcnow().strftime('%Y-%m-%d')}.csv"
    return buffer.getvalue(), filename
