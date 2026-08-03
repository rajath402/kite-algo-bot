"""Single shared KiteConnect client for the whole process.

Everything that talks to Kite's REST API should go through get_kite() rather
than constructing its own KiteConnect instance, so there's exactly one place
that knows the current access_token.
"""

from kiteconnect import KiteConnect

from app.broker.auth import AuthError, load_access_token
from app.broker.rate_limit import paced_call
from app.config import settings

_kite: KiteConnect | None = None
_access_token: str | None = None


def get_kite() -> KiteConnect:
    """Returns a KiteConnect client with the current access_token set.

    Re-reads the persisted token if it has changed since the last call (e.g.
    right after a fresh login), so callers never hold a stale client across
    a daily re-auth.
    """
    global _kite, _access_token

    if not settings.kite_api_key:
        raise AuthError("KITE_API_KEY is not set in .env")

    token = load_access_token()
    if not token:
        raise AuthError(
            "No Kite access_token on file. Log in via the dashboard's "
            "'paste request_token' field (or visit the login URL) first."
        )

    if _kite is None or token != _access_token:
        _kite = KiteConnect(api_key=settings.kite_api_key)
        _kite.set_access_token(token)
        _access_token = token

    return _kite


def resolve_instrument_token(kite, tradingsymbol: str, exchange: str) -> int:
    """One lightweight kite.ltp() call rather than downloading the full
    kite.instruments() dump just to read one instrument_token. Shared by
    app/runner.py (the configured single instrument) and
    app/selection/selector.py (resolving a watchlist candidate's token)."""
    key = f"{exchange}:{tradingsymbol}"
    quote = paced_call(kite.ltp, key)
    if key not in quote:
        raise RuntimeError(f"Kite returned no data for {key} — check tradingsymbol/exchange in RuntimeConfig")
    return quote[key]["instrument_token"]


def is_authenticated() -> bool:
    try:
        get_kite()
        return True
    except AuthError:
        return False


def reset_client() -> None:
    """Forces the next get_kite() call to rebuild the client from disk —
    used after clear_access_token() or a manual token paste."""
    global _kite, _access_token
    _kite = None
    _access_token = None
