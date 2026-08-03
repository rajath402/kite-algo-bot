"""Client-side pacing + backoff for Kite's REST endpoints — particularly
historical_data(), which carries a much stricter per-second ceiling than
Kite's general ~10 req/sec API limit. Screening a multi-symbol watchlist
means firing many of these calls in a tight loop; without pacing, that
alone is enough to trigger a "Too many requests" NetworkException,
independent of anything about SEBI's static-IP order-placement requirement
(a different, unrelated control that only gates live order placement).

Deliberately simple — fixed spacing plus a backoff sleep the first time a
rate-limit-shaped error is seen — not a full token bucket. Contrast with
app/execution/risk_manager.py's TokenBucket, which enforces a different
limit (SEBI's orders/sec ceiling) for a different reason (real order
placement, not market-data reads).
"""

from __future__ import annotations

import logging
import time
from typing import Callable, TypeVar

logger = logging.getLogger(__name__)

MIN_CALL_SPACING_SECONDS = 0.35  # keeps sequential calls under ~3/sec
RATE_LIMIT_BACKOFF_SECONDS = 3.0

_last_call_monotonic: float | None = None

T = TypeVar("T")


def reset() -> None:
    """Test-only: clears the pacing clock so each test starts fresh rather
    than inheriting timing state left over from a previous test."""
    global _last_call_monotonic
    _last_call_monotonic = None


def _looks_like_rate_limit(exc: BaseException) -> bool:
    message = str(exc).lower()
    return "too many requests" in message or getattr(exc, "code", None) == 429


def paced_call(
    fn: Callable[..., T],
    *args,
    sleep_fn: Callable[[float], None] = time.sleep,
    monotonic_fn: Callable[[], float] = time.monotonic,
    **kwargs,
) -> T:
    """Calls fn(*args, **kwargs), first waiting out any remaining
    MIN_CALL_SPACING_SECONDS since the last paced call anywhere in the
    process, and sleeping RATE_LIMIT_BACKOFF_SECONDS before re-raising if
    the call fails with what looks like a rate-limit response — so one
    "Too many requests" doesn't just get immediately chased by the next
    call in the same loop at the same cadence.

    sleep_fn/monotonic_fn are injectable purely for deterministic testing
    (same pattern as app/runner.py's run_supervised sleep_fn) — production
    callers never need to pass them.
    """
    global _last_call_monotonic
    if _last_call_monotonic is not None:
        remaining = MIN_CALL_SPACING_SECONDS - (monotonic_fn() - _last_call_monotonic)
        if remaining > 0:
            sleep_fn(remaining)
    try:
        return fn(*args, **kwargs)
    except Exception as exc:
        if _looks_like_rate_limit(exc):
            logger.warning("Kite rate limit hit — backing off %.1fs before continuing: %s", RATE_LIMIT_BACKOFF_SECONDS, exc)
            sleep_fn(RATE_LIMIT_BACKOFF_SECONDS)
        raise
    finally:
        _last_call_monotonic = monotonic_fn()
