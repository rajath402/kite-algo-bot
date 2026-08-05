"""Dedup wrapper around app/learning/pipeline.py::run_analysis for the
scheduler job (app/scheduling/scheduler.py). Kept separate from pipeline.py
so the manual "Run AI Analysis" dashboard button can call run_analysis
directly, on demand, with no dedup -- only the scheduled path needs to
avoid double-running if the process restarts partway through the day.
"""

from __future__ import annotations

from datetime import datetime

from sqlmodel import select

from app.learning.pipeline import run_analysis
from app.persistence.db import get_session
from app.persistence.models import AnalysisRun


def run_scheduled_analysis() -> dict:
    today = datetime.utcnow().date()
    with get_session() as session:
        already_ran = session.exec(
            select(AnalysisRun).where(AnalysisRun.trigger == "scheduled", AnalysisRun.status != "running")
        ).all()
        if any(run.started_at.date() == today for run in already_ran):
            return {"skipped": True, "reason": "already ran today"}

        run = run_analysis(session, trigger="scheduled")
        return {"skipped": False, "run_id": run.id, "status": run.status, "recommendations_created": run.recommendations_created}
