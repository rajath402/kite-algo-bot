"""Automates the daily Kite login (Playwright + pyotp) that would otherwise
require a manual browser + 2FA visit every trading morning.

Deliberately calls the EXISTING app.broker.auth.exchange_request_token()
rather than duplicating its alerting/persistence logic — per that module's
own documented contract, this is the intended second caller alongside the
dashboard's manual "paste request_token" field, which must always keep
working regardless of whether this automation is configured or succeeds.
"""

from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlparse

logger = logging.getLogger(__name__)

_LOGIN_ID_SELECTOR = "#userid"
_PASSWORD_SELECTOR = "#password"
_LOGIN_SUBMIT_SELECTOR = "button[type=submit]"
_TOTP_SELECTOR = "input[type=text][maxlength='6']"
_TOTP_SUBMIT_SELECTOR = "button[type=submit]"
_TIMEOUT_MS = 15_000


def run_daily_login(playwright_factory=None) -> dict:
    """Scheduled job entry point. No-ops (with a clear log) if any of
    kite_login_id/kite_login_password/kite_totp_secret is unset — the
    manual dashboard fallback must always keep working regardless."""
    from app.config import settings

    if not (settings.kite_login_id and settings.kite_login_password and settings.kite_totp_secret):
        logger.info(
            "Headless login not configured (kite_login_id/password/totp_secret unset) — "
            "skipping, manual login via the dashboard remains available"
        )
        return {"skipped": True, "reason": "not configured"}

    from app.broker import auth, kite_client

    auth.clear_access_token()  # per auth.py's documented contract: fresh login each day

    try:
        request_token = _drive_browser_login(playwright_factory)
    except _StageError as exc:
        _alert_and_log_failure(exc.stage, str(exc))
        return {"ran": True, "success": False, "stage": exc.stage, "error": str(exc)}
    except Exception as exc:
        _alert_and_log_failure("FLOW", str(exc))
        return {"ran": True, "success": False, "stage": "FLOW", "error": str(exc)}

    try:
        auth.exchange_request_token(request_token)  # already alerts + persists on its own failure
    except auth.AuthError as exc:
        return {"ran": True, "success": False, "stage": "EXCHANGE", "error": str(exc)}

    kite_client.reset_client()
    from app.runner import notify_auth_refreshed

    notify_auth_refreshed()
    _log_success()
    return {"ran": True, "success": True}


class _StageError(RuntimeError):
    def __init__(self, stage: str, message: str):
        super().__init__(message)
        self.stage = stage


def _drive_browser_login(playwright_factory) -> str:
    import pyotp

    from app.broker import auth
    from app.config import settings

    if playwright_factory is None:
        from playwright.sync_api import sync_playwright as playwright_factory

    with playwright_factory() as p:
        browser = p.chromium.launch(headless=True)
        try:
            page = browser.new_page()
            try:
                page.goto(auth.get_login_url(), timeout=_TIMEOUT_MS)
                page.fill(_LOGIN_ID_SELECTOR, settings.kite_login_id, timeout=_TIMEOUT_MS)
                page.fill(_PASSWORD_SELECTOR, settings.kite_login_password, timeout=_TIMEOUT_MS)
            except Exception as exc:
                raise _StageError("SELECTOR", f"login form field not found — Kite's login page may have changed: {exc}") from exc

            try:
                page.click(_LOGIN_SUBMIT_SELECTOR, timeout=_TIMEOUT_MS)
                page.wait_for_selector(_TOTP_SELECTOR, timeout=_TIMEOUT_MS)
            except Exception as exc:
                raise _StageError("CREDENTIALS", f"login rejected — check KITE_LOGIN_PASSWORD: {exc}") from exc

            try:
                totp = pyotp.TOTP(settings.kite_totp_secret).now()
                page.fill(_TOTP_SELECTOR, totp, timeout=_TIMEOUT_MS)
                page.click(_TOTP_SUBMIT_SELECTOR, timeout=_TIMEOUT_MS)
                page.wait_for_url("**request_token=**", timeout=_TIMEOUT_MS)
            except Exception as exc:
                raise _StageError(
                    "TOTP", f"TOTP rejected — check KITE_TOTP_SECRET or server clock drift: {exc}"
                ) from exc

            return _extract_request_token(page.url)
        finally:
            browser.close()


def _extract_request_token(url: str) -> str:
    params = parse_qs(urlparse(url).query)
    if "request_token" not in params:
        raise _StageError("FLOW", f"no request_token in redirect URL — login flow may have changed: {url}")
    return params["request_token"][0]


def _alert_and_log_failure(stage: str, detail: str) -> None:
    from app.alerts.telegram import alert_headless_login_failure
    from app.persistence.db import get_session
    from app.persistence.models import EventLog

    alert_headless_login_failure(stage, detail)
    try:
        with get_session() as session:
            session.add(EventLog(event_type="HEADLESS_LOGIN_FAILURE", message=detail, payload=f'{{"stage": "{stage}"}}'))
            session.commit()
    except Exception:
        pass


def _log_success() -> None:
    from app.persistence.db import get_session
    from app.persistence.models import EventLog

    try:
        with get_session() as session:
            session.add(EventLog(event_type="HEADLESS_LOGIN_SUCCESS", message="Automated daily login succeeded"))
            session.commit()
    except Exception:
        pass
