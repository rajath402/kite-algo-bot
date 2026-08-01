"""The Risk Gate: the only path from a strategy Signal to an order.

Every signal passes through the checks in exactly this order (per the
plan): circuit-breaker-tripped -> position-sizing cap -> max-open-positions
-> total-capital-allocated -> rate limiter. Only a signal that survives all
of them becomes an order. EXIT signals skip the entry-only checks (a
circuit-breaker trip should still let positions be squared off), but still
have to clear the rate limiter — a stampede of exits is exactly the
scenario the SEBI order-rate ceiling exists to prevent.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Optional

from app.strategy.base import Signal, SignalAction


@dataclass(frozen=True)
class RiskLimits:
    max_capital_allocated: float
    max_capital_per_trade: float
    max_concurrent_positions: int
    circuit_breaker_tripped: bool
    reconciliation_halted: bool = False


@dataclass(frozen=True)
class OpenPositionInfo:
    capital_deployed: float  # entry_price * quantity, always positive


@dataclass
class RiskDecision:
    approved: bool
    reason: str
    quantity: int = 0


class TokenBucket:
    """Real-time token-bucket limiter (time.monotonic-based) enforcing
    SEBI's 10 orders/sec retail ceiling — the binding limit ahead of Kite's
    own ~5/sec order-placement cap."""

    def __init__(self, capacity: int = 10, refill_per_second: float = 10.0):
        self.capacity = capacity
        self.refill_per_second = refill_per_second
        self._tokens = float(capacity)
        self._last_refill = time.monotonic()

    def allow(self) -> bool:
        now = time.monotonic()
        elapsed = now - self._last_refill
        self._last_refill = now
        self._tokens = min(self.capacity, self._tokens + elapsed * self.refill_per_second)
        if self._tokens >= 1:
            self._tokens -= 1
            return True
        return False


class RiskGate:
    def __init__(self, rate_limiter: Optional[TokenBucket] = None):
        self.rate_limiter = rate_limiter or TokenBucket(capacity=10, refill_per_second=10.0)

    def evaluate(
        self,
        signal: Signal,
        price: float,
        limits: RiskLimits,
        open_positions: list[OpenPositionInfo],
        lot_size: int = 1,
    ) -> RiskDecision:
        if signal.action == SignalAction.HOLD:
            return RiskDecision(approved=False, reason="HOLD signal — nothing to do")

        if signal.action == SignalAction.EXIT:
            if not self.rate_limiter.allow():
                return RiskDecision(approved=False, reason="rate limit exceeded")
            return RiskDecision(approved=True, reason="exit approved", quantity=signal.quantity)

        # BUY / SELL (new entry) — the full ordered check chain applies
        if limits.circuit_breaker_tripped:
            return RiskDecision(approved=False, reason="circuit breaker tripped — new entries blocked")

        if limits.reconciliation_halted:
            return RiskDecision(approved=False, reason="reconciliation halted — new entries blocked pending manual review")

        if signal.quantity <= 0:
            return RiskDecision(approved=False, reason="strategy proposed zero/negative quantity")
        if price <= 0:
            return RiskDecision(approved=False, reason="invalid price for sizing")

        quantity = min(signal.quantity, int(limits.max_capital_per_trade // price))
        if quantity <= 0:
            return RiskDecision(approved=False, reason="per-trade capital cap allows zero quantity at this price")

        if len(open_positions) >= limits.max_concurrent_positions:
            return RiskDecision(approved=False, reason="max concurrent positions reached")

        capital_deployed = sum(p.capital_deployed for p in open_positions)
        headroom = limits.max_capital_allocated - capital_deployed
        if headroom <= 0:
            return RiskDecision(approved=False, reason="total capital allocated already exhausted")

        quantity = min(quantity, int(headroom // price))
        if quantity <= 0:
            return RiskDecision(approved=False, reason="remaining capital headroom allows zero quantity at this price")

        quantity = (quantity // lot_size) * lot_size
        if quantity <= 0:
            return RiskDecision(approved=False, reason="quantity rounds to zero lots at this lot size")

        if not self.rate_limiter.allow():
            return RiskDecision(approved=False, reason="rate limit exceeded")

        return RiskDecision(approved=True, reason="approved", quantity=quantity)
