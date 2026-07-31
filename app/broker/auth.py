"""Kite Connect authentication.

Kite's access_token expires daily and normally requires a manual browser +
2FA login. This module implements ONLY the manual path for now:

    1. get_login_url()               -> user opens this, logs in via Kite's UI
    2. exchange_request_token(token) -> turns the redirected request_token
                                         into an access_token and persists it

The dashboard's "paste request_token" field (Phase 1+) calls #2 directly.
Automated headless login (Playwright + pyotp) is a Phase 7 addition that will
call the same exchange_request_token() — it does not change this contract.

The access_token is encrypted at rest with Fernet, keyed by
SECRET_ENCRYPTION_KEY, since credentials/tokens living on the VPS is an
accepted-but-explicit security trade-off (see plan).
"""

from pathlib import Path

from cryptography.fernet import Fernet
from kiteconnect import KiteConnect

from app.alerts.telegram import alert_auth_failure
from app.config import settings

_TOKEN_FILE = Path(settings.database_path).parent / "kite_session.enc"


class AuthError(RuntimeError):
    pass


def _fernet() -> Fernet:
    if not settings.secret_encryption_key:
        raise AuthError(
            "SECRET_ENCRYPTION_KEY is not set. Generate one with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\" "
            "and put it in .env before logging in."
        )
    return Fernet(settings.secret_encryption_key.encode())


def get_login_url() -> str:
    if not settings.kite_api_key:
        raise AuthError("KITE_API_KEY is not set in .env")
    kite = KiteConnect(api_key=settings.kite_api_key)
    return kite.login_url()


def exchange_request_token(request_token: str) -> str:
    """Turn a request_token (from the Kite login redirect) into an
    access_token, persist it encrypted, and return it.

    This is the one function both the manual "paste request_token" dashboard
    field and the future automated daily login (Phase 7) call — so it's also
    the one place that alerts on a daily-auth failure, covering both paths.
    """
    if not settings.kite_api_key or not settings.kite_api_secret:
        alert_auth_failure("KITE_API_KEY / KITE_API_SECRET are not set in .env")
        raise AuthError("KITE_API_KEY / KITE_API_SECRET are not set in .env")

    kite = KiteConnect(api_key=settings.kite_api_key)
    try:
        session_data = kite.generate_session(request_token, api_secret=settings.kite_api_secret)
    except Exception as exc:  # kiteconnect raises its own TokenException/etc.
        alert_auth_failure(f"Kite session exchange failed: {exc}")
        raise AuthError(f"Kite session exchange failed: {exc}") from exc

    access_token = session_data["access_token"]
    _save_access_token(access_token)
    return access_token


def _save_access_token(access_token: str) -> None:
    _TOKEN_FILE.parent.mkdir(parents=True, exist_ok=True)
    encrypted = _fernet().encrypt(access_token.encode())
    _TOKEN_FILE.write_bytes(encrypted)


def load_access_token() -> str | None:
    """Returns the persisted access_token for today, or None if there isn't
    one yet (first boot, or it hasn't been refreshed since yesterday's login
    file was cleared)."""
    if not _TOKEN_FILE.exists():
        return None
    try:
        encrypted = _TOKEN_FILE.read_bytes()
        return _fernet().decrypt(encrypted).decode()
    except Exception:
        return None


def clear_access_token() -> None:
    """Called at the start of each trading day before a fresh login, so a
    stale token is never mistaken for a valid one."""
    if _TOKEN_FILE.exists():
        _TOKEN_FILE.unlink()
