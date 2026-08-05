"""Pure helper for strategies whose stop should trail a moving reference
(e.g. Supertrend's own line) instead of staying frozen at its entry value —
today every strategy sets stop_loss once, at entry, and never touches it
again, even Supertrend, whose entire premise is a moving line.

A strategy that wants to trail returns Signal(SignalAction.HOLD,
stop_loss=<new value>) instead of a bare hold — the engine (see
app/engine.py::apply_trailing_stop_update) updates the open position's
stop_loss in the DB with no order placed and no RiskGate involvement. Every
other strategy's HOLD signals leave stop_loss at its default (None), so this
is a strictly additive extension of the existing Signal contract.
"""

from __future__ import annotations

from typing import Optional


def trail_stop(direction: str, current_stop: Optional[float], candidate_stop: Optional[float]) -> Optional[float]:
    """Only ever tightens a stop in the position's favor: for LONG the
    stop can only move up, for SHORT only down. Returns None (meaning "no
    change, skip the update") when the candidate wouldn't tighten anything
    or is itself unavailable."""
    if candidate_stop is None:
        return None
    if current_stop is None:
        return candidate_stop
    if direction == "LONG":
        return candidate_stop if candidate_stop > current_stop else None
    return candidate_stop if candidate_stop < current_stop else None
