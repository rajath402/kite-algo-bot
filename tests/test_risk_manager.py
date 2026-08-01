from app.execution.risk_manager import OpenPositionInfo, RiskGate, RiskLimits, TokenBucket
from app.strategy.base import Signal, SignalAction

DEFAULT_LIMITS = RiskLimits(
    max_capital_allocated=100_000,
    max_capital_per_trade=10_000,
    max_concurrent_positions=2,
    circuit_breaker_tripped=False,
)


def _unlimited_gate() -> RiskGate:
    return RiskGate(rate_limiter=TokenBucket(capacity=1000, refill_per_second=1000))


def test_hold_signal_is_never_approved():
    gate = _unlimited_gate()
    decision = gate.evaluate(Signal.hold(), price=100, limits=DEFAULT_LIMITS, open_positions=[])
    assert decision.approved is False


def test_circuit_breaker_blocks_new_entries():
    gate = _unlimited_gate()
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "circuit_breaker_tripped": True})
    signal = Signal(SignalAction.BUY, quantity=10)

    decision = gate.evaluate(signal, price=100, limits=limits, open_positions=[])
    assert decision.approved is False
    assert "circuit breaker" in decision.reason


def test_circuit_breaker_does_not_block_exits():
    gate = _unlimited_gate()
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "circuit_breaker_tripped": True})
    signal = Signal(SignalAction.EXIT, quantity=10)

    decision = gate.evaluate(signal, price=100, limits=limits, open_positions=[])
    assert decision.approved is True
    assert decision.quantity == 10


def test_reconciliation_halted_blocks_new_entries():
    gate = _unlimited_gate()
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "reconciliation_halted": True})
    signal = Signal(SignalAction.BUY, quantity=10)

    decision = gate.evaluate(signal, price=100, limits=limits, open_positions=[])
    assert decision.approved is False
    assert "reconciliation halted" in decision.reason


def test_reconciliation_halted_does_not_block_exits():
    gate = _unlimited_gate()
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "reconciliation_halted": True})
    signal = Signal(SignalAction.EXIT, quantity=10)

    decision = gate.evaluate(signal, price=100, limits=limits, open_positions=[])
    assert decision.approved is True
    assert decision.quantity == 10


def test_position_sizing_cap_shrinks_quantity_to_fit_per_trade_capital():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1000)  # way more than affordable

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[])
    assert decision.approved is True
    assert decision.quantity == 100  # 10_000 // 100


def test_position_sizing_cap_rejects_when_price_exceeds_per_trade_capital():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1)
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "max_capital_per_trade": 50})

    decision = gate.evaluate(signal, price=100, limits=limits, open_positions=[])
    assert decision.approved is False
    assert "per-trade" in decision.reason


def test_max_concurrent_positions_blocks_new_entry():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1)
    open_positions = [OpenPositionInfo(capital_deployed=1000), OpenPositionInfo(capital_deployed=1000)]

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=open_positions)
    assert decision.approved is False
    assert "max concurrent" in decision.reason


def test_total_capital_allocated_shrinks_quantity_to_remaining_headroom():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=100)
    # 90,000 of 100,000 already deployed -> only 10,000 headroom -> at price 100 -> qty 100 (unchanged in this case)
    # tighten further: 95,000 deployed -> 5,000 headroom -> price 100 -> max qty 50
    open_positions = [OpenPositionInfo(capital_deployed=95_000)]

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=open_positions)
    assert decision.approved is True
    assert decision.quantity == 50


def test_total_capital_allocated_rejects_when_exhausted():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=10)
    open_positions = [OpenPositionInfo(capital_deployed=100_000)]

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=open_positions)
    assert decision.approved is False
    assert "exhausted" in decision.reason


def test_rate_limiter_rejects_once_exhausted():
    gate = RiskGate(rate_limiter=TokenBucket(capacity=1, refill_per_second=0.0001))
    signal = Signal(SignalAction.BUY, quantity=1)

    first = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[])
    second = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[])

    assert first.approved is True
    assert second.approved is False
    assert "rate limit" in second.reason


def test_zero_or_negative_quantity_rejected():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=0)
    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[])
    assert decision.approved is False


def test_token_bucket_refills_over_time():
    bucket = TokenBucket(capacity=1, refill_per_second=1000)
    assert bucket.allow() is True
    assert bucket.allow() is False
    import time

    time.sleep(0.01)  # 1000/sec refill -> ~10 tokens back after 10ms
    assert bucket.allow() is True


# --- F&O lot-size rounding -------------------------------------------------


def test_lot_size_evenly_dividing_quantity_is_unchanged():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1000)  # capped to 100 by per-trade capital

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=25)
    assert decision.approved is True
    assert decision.quantity == 100  # 10_000 // 100, already a multiple of 25


def test_lot_size_rounds_capped_quantity_down():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=130)
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "max_capital_per_trade": 13_000})

    decision = gate.evaluate(signal, price=100, limits=limits, open_positions=[], lot_size=75)
    assert decision.approved is True
    assert decision.quantity == 75  # 130 rounds down to nearest multiple of 75


def test_lot_size_larger_than_capped_quantity_is_rejected():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=50)  # capped quantity stays 50 (well under per-trade cap)

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=75)
    assert decision.approved is False
    assert "lot" in decision.reason


def test_default_lot_size_matches_existing_behavior_explicitly():
    # Regression guard: passing lot_size=1 explicitly reproduces the exact
    # results of the pre-existing (lot-size-agnostic) equity test cases.
    gate = _unlimited_gate()

    signal = Signal(SignalAction.BUY, quantity=1000)
    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=1)
    assert decision.approved is True
    assert decision.quantity == 100

    signal = Signal(SignalAction.BUY, quantity=100)
    open_positions = [OpenPositionInfo(capital_deployed=95_000)]
    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=open_positions, lot_size=1)
    assert decision.approved is True
    assert decision.quantity == 50

    signal = Signal(SignalAction.BUY, quantity=10)
    open_positions = [OpenPositionInfo(capital_deployed=100_000)]
    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=open_positions, lot_size=1)
    assert decision.approved is False
    assert "exhausted" in decision.reason
