"""Once per day (never intraday, to avoid whipsawing), picks the
best-scoring *eligible* strategy and makes it active — or does nothing, if
adaptive_mode is off or no strategy has cleared the eligibility floor yet.

This is a no-op by design, not an error path: with zero live trading days
today, every strategy is ineligible, so this function does nothing at all
regardless of whether adaptive_mode is toggled on — that inertness is the
whole point until real paper-trading history accumulates.

Never touches Position: the existing position-ownership rule (an open
position survives a strategy switch) holds automatically, since this only
changes which strategy is consulted for brand-new entries.

Imports of app.persistence.db are deferred into the function body (rather
than bound at module level) because that module creates its DB engine from
settings at import time; tests reload it per-test with a fresh throwaway
DB path, and a module-level `from app.persistence.db import get_session`
here would keep pointing at whatever engine existed at first import.
"""

from __future__ import annotations

import json
from datetime import date
from typing import Optional


def run_daily_selection(as_of: Optional[date] = None) -> dict:
    from app.persistence.db import get_runtime_config, get_session
    from app.persistence.models import EventLog
    from app.strategy.registry import AVAILABLE_STRATEGIES

    from app.adaptive.scoring import compute_all_scores

    with get_session() as session:
        config = get_runtime_config(session)

        if not config.adaptive_mode:
            return {"switched": False, "reason": "adaptive_mode is off"}

        scores = compute_all_scores(session, list(AVAILABLE_STRATEGIES.keys()), config, as_of)
        eligible = {name: card for name, card in scores.items() if card.eligible}

        if not eligible:
            return {"switched": False, "reason": "no strategy eligible yet", "scores": scores}

        best_name = max(eligible, key=lambda name: eligible[name].score)
        if best_name == config.active_strategy:
            return {"switched": False, "reason": "best strategy already active", "scores": scores}

        old_name = config.active_strategy
        old_score = scores[old_name].score if old_name in scores else None
        new_score = eligible[best_name].score

        config.active_strategy = best_name
        session.add(config)
        session.add(
            EventLog(
                event_type="ADAPTIVE_STRATEGY_SWITCH",
                message=f"Switched active strategy: {old_name} -> {best_name} "
                f"(score {new_score:.3f} vs {old_name}'s {old_score if old_score is not None else 'n/a'})",
                payload=json.dumps({"old_strategy": old_name, "new_strategy": best_name, "old_score": old_score, "new_score": new_score}),
            )
        )
        session.commit()

        return {"switched": True, "old_strategy": old_name, "new_strategy": best_name, "scores": scores}
