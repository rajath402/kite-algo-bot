"""Wires run_daily_selection into APScheduler — declared as a dependency
since Phase 0 but unused until now. Runs at 16:00 IST, 30 minutes after NSE
close, so the day's trades have settled before scoring runs.

The job is always registered, whether or not adaptive_mode is on:
run_daily_selection()'s own no-op logic (see selector.py) is what keeps
this safe, so there's no coupling between the dashboard toggle and the
scheduler wiring itself.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

JOB_ID = "adaptive_daily_selection"


def start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    from app.adaptive.selector import run_daily_selection
    from app.config import settings

    def _run_job() -> None:
        try:
            result = run_daily_selection()
            logger.info("Adaptive daily selection ran: %s", result)
        except Exception:
            logger.exception("Adaptive daily selection job failed")

    scheduler = BackgroundScheduler(timezone=settings.timezone)
    scheduler.add_job(
        _run_job,
        CronTrigger(hour=16, minute=0, timezone=settings.timezone),
        id=JOB_ID,
        replace_existing=True,
    )
    scheduler.start()
    return scheduler


def stop_scheduler(scheduler) -> None:
    if scheduler is not None:
        scheduler.shutdown(wait=False)
