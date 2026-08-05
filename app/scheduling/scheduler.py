"""Wires the daily headless login and auto-square-off jobs into APScheduler,
mirroring app/adaptive/scheduler.py's shape exactly. Both times are
hardcoded, not dashboard-configurable — this scheduler's whole purpose is
to be a safety net immune to misconfiguration.
"""

from __future__ import annotations

import logging

logger = logging.getLogger(__name__)

JOB_ID_LOGIN = "daily_headless_login"
JOB_ID_SQUAREOFF = "auto_squareoff"
JOB_ID_LEARNING_ANALYSIS = "daily_learning_analysis"


def start_scheduler():
    from apscheduler.schedulers.background import BackgroundScheduler
    from apscheduler.triggers.cron import CronTrigger

    from app.broker.headless_login import run_daily_login
    from app.config import settings
    from app.scheduling.squareoff import run_auto_squareoff

    def _run_login_job() -> None:
        try:
            result = run_daily_login()
            logger.info("Daily headless login ran: %s", result)
        except Exception:
            logger.exception("Daily headless login job failed")

    def _run_squareoff_job() -> None:
        try:
            result = run_auto_squareoff()
            logger.info("Auto square-off ran: %s", result)
        except Exception:
            logger.exception("Auto square-off job failed")

    def _run_learning_analysis_job() -> None:
        try:
            from app.learning.scheduling import run_scheduled_analysis

            result = run_scheduled_analysis()
            logger.info("Daily learning analysis ran: %s", result)
        except Exception:
            logger.exception("Daily learning analysis job failed")

    scheduler = BackgroundScheduler(timezone=settings.timezone)
    scheduler.add_job(
        _run_login_job,
        CronTrigger(hour=8, minute=45, timezone=settings.timezone),
        id=JOB_ID_LOGIN,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_squareoff_job,
        CronTrigger(hour=15, minute=15, timezone=settings.timezone),
        id=JOB_ID_SQUAREOFF,
        replace_existing=True,
    )
    scheduler.add_job(
        _run_learning_analysis_job,
        CronTrigger(hour=settings.learning_analysis_hour, minute=0, timezone=settings.timezone),
        id=JOB_ID_LEARNING_ANALYSIS,
        replace_existing=True,
    )
    scheduler.start()
    return scheduler


def stop_scheduler(scheduler) -> None:
    if scheduler is not None:
        scheduler.shutdown(wait=False)
