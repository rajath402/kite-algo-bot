"""One-way Telegram bot notifier.

Sends fire-and-forget alerts to the operator's phone (trade entries/exits,
circuit-breaker trips, daily login/auth failures) via a plain HTTPS POST to
Telegram's Bot API (using httpx — not a full bot framework, since we never
need to receive updates, only send them).

Deliberately synchronous: the call sites (app/engine.py, app/broker/auth.py)
are plain sync code with no event loop, so send_alert() must be callable
directly from them without an `await`.

Alerting is a side channel, never a critical path. send_alert() must NEVER
raise — a misconfigured token, an unreachable Telegram API, a timeout, or a
rate limit must never take down the trading loop. Every failure mode is
caught, logged, and turned into a `False` return value instead.
"""

import logging

import httpx

from app.config import settings

logger = logging.getLogger(__name__)

_TELEGRAM_API_URL = "https://api.telegram.org/bot{token}/sendMessage"
_REQUEST_TIMEOUT_SECONDS = 5


def send_alert(message: str) -> bool:
    """Send `message` to the configured Telegram chat.

    Returns True only if Telegram accepted the message (2xx response with
    `{"ok": true}`). Returns False in every other case — including when
    alerts are not configured — and never raises.
    """
    if not settings.telegram_bot_token or not settings.telegram_chat_id:
        logger.debug("Telegram alerts not configured (missing bot token/chat id) — skipping alert")
        return False

    url = _TELEGRAM_API_URL.format(token=settings.telegram_bot_token)
    payload = {"chat_id": settings.telegram_chat_id, "text": message}

    try:
        response = httpx.post(url, json=payload, timeout=_REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        if response.json().get("ok") is True:
            return True
        logger.warning("Telegram API did not acknowledge the alert: %s", response.text)
        return False
    except Exception as exc:  # noqa: BLE001 - any failure here must never crash the caller
        logger.warning("Failed to send Telegram alert: %s", exc)
        return False


def alert_trade_entry(strategy_name: str, tradingsymbol: str, direction: str, quantity: int, price: float) -> bool:
    """Notify the operator that a new trade has been entered."""
    message = (
        f"🟢 Trade entered\n"
        f"Strategy: {strategy_name}\n"
        f"Symbol: {tradingsymbol}\n"
        f"Direction: {direction}\n"
        f"Quantity: {quantity}\n"
        f"Price: {price}"
    )
    return send_alert(message)


def alert_trade_exit(strategy_name: str, tradingsymbol: str, net_pnl: float) -> bool:
    """Notify the operator that a trade has been closed, with its net P&L."""
    message = (
        f"🔴 Trade exited\n"
        f"Strategy: {strategy_name}\n"
        f"Symbol: {tradingsymbol}\n"
        f"Net P&L: {net_pnl}"
    )
    return send_alert(message)


def alert_circuit_breaker_triggered(total_pnl_today: float, positions_closed: int) -> bool:
    """Notify the operator that the circuit breaker tripped and positions were squared off."""
    message = (
        f"🔴 Circuit breaker triggered\n"
        f"Total P&L today: {total_pnl_today}\n"
        f"Positions closed: {positions_closed}"
    )
    return send_alert(message)


def alert_auth_failure(error: str) -> bool:
    """Notify the operator that the daily Kite login/auth attempt failed."""
    message = f"⚠️ Kite authentication failed\n{error}"
    return send_alert(message)


def alert_headless_login_failure(stage: str, detail: str) -> bool:
    """Notify the operator that the automated daily login failed, tagged with
    which stage broke (SELECTOR/CREDENTIALS/TOTP/FLOW) so it's clear whether
    the fix is a password, a TOTP secret, or Kite's page having changed."""
    message = f"⚠️ Automated Kite login failed at stage {stage}\n{detail}\nManual login via the dashboard still works."
    return send_alert(message)


def alert_reconciliation_mismatch(mismatches: list, urgent: bool = False) -> bool:
    """Notify the operator that local state disagrees with the broker and new
    entries have been halted pending manual review."""
    prefix = "🛑" if urgent else "⚠️"
    detail = "\n".join(str(m) for m in mismatches)
    message = f"{prefix} Reconciliation mismatch — new entries halted\n{detail}"
    return send_alert(message)
