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
#
# signal.quantity is the number of LOTS a strategy wants — not raw units.
# This is what lets a futures/options strategy say "default_quantity=1"
# (matching equity's own convention: "trade 1 of my_unit") regardless of
# whether the eventual contract's lot_size is 50, 15, or anything else,
# rather than every F&O strategy needing to know a specific contract's lot
# size ahead of time. lot_size=1 (equity, always) makes requested_units ==
# signal.quantity, so every pre-existing equity test above is unaffected.


def test_lot_size_multiplies_requested_lots_into_raw_units():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1)  # "1 lot"

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=50)
    assert decision.approved is True
    assert decision.quantity == 50  # 1 lot * lot_size=50, well within the 10_000 per-trade cap at price 100


def test_lot_size_rejects_when_capital_cannot_afford_one_whole_lot():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1)  # "1 lot" = 50 units requested

    decision = gate.evaluate(signal, price=250, limits=DEFAULT_LIMITS, open_positions=[], lot_size=50)
    assert decision.approved is False
    # 10_000 // 250 = 40 raw units affordable -- rounds down to 0 whole lots of 50, not enough for even one.
    assert "lot" in decision.reason


def test_lot_size_rejects_when_capital_affords_zero_raw_units_at_all():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1)  # "1 lot"
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "max_capital_per_trade": 100})

    decision = gate.evaluate(signal, price=250, limits=limits, open_positions=[], lot_size=50)
    assert decision.approved is False
    # 100 // 250 = 0 -- the capital cap alone can't afford even one raw unit, before lot-rounding even applies.
    assert "per-trade" in decision.reason


def test_lot_size_rounds_a_capital_clipped_multi_lot_request_down_to_whole_lots():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=3)  # "3 lots" = 150 units requested
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "max_capital_per_trade": 13_000})

    decision = gate.evaluate(signal, price=100, limits=limits, open_positions=[], lot_size=75)
    assert decision.approved is True
    assert decision.quantity == 75  # capital affords 130 raw units (13_000//100); rounds down to 1 whole lot of 75


def test_default_lot_size_matches_existing_behavior_explicitly():
    # Regression guard: passing lot_size=1 explicitly reproduces the exact
    # results of the pre-existing (lot-size-agnostic) equity test cases —
    # requested_units == signal.quantity when lot_size is 1.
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


def test_risk_per_trade_pct_none_preserves_capital_cap_only_sizing():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1000, stop_loss=95)

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=1)
    assert decision.approved is True
    assert decision.quantity == 100  # unaffected by stop_loss when risk_per_trade_pct is omitted


def test_risk_per_trade_pct_shrinks_quantity_below_the_capital_cap():
    gate = _unlimited_gate()
    limits = RiskLimits(**{**DEFAULT_LIMITS.__dict__, "max_capital_per_trade": 50_000})
    signal = Signal(SignalAction.BUY, quantity=1000, stop_loss=95)  # stop distance = 5 at price=100

    decision = gate.evaluate(signal, price=100, limits=limits, open_positions=[], lot_size=1, risk_per_trade_pct=0.01)
    assert decision.approved is True
    # risk budget = 100_000 * 0.01 = 1_000; 1_000 // 5 = 200 -- tighter than the 500-unit capital cap.
    assert decision.quantity == 200


def test_risk_per_trade_pct_is_ignored_when_signal_has_no_stop_loss():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1000)  # no stop_loss

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=1, risk_per_trade_pct=0.01)
    assert decision.approved is True
    assert decision.quantity == 100  # capital-cap-only, since there's no stop distance to size against


def test_risk_per_trade_pct_rejects_a_stop_loss_equal_to_entry_price():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=10, stop_loss=100)  # zero stop distance

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=1, risk_per_trade_pct=0.01)
    assert decision.approved is False
    assert "stop-loss distinct" in decision.reason


def test_risk_per_trade_pct_rejects_when_the_risk_budget_affords_zero_quantity():
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1000, stop_loss=0)  # stop distance = 100 at price=100

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=1, risk_per_trade_pct=0.0001)
    assert decision.approved is False
    # risk budget = 100_000 * 0.0001 = 10; 10 // 100 = 0.


def test_risk_per_trade_pct_can_size_above_the_strategys_own_requested_quantity():
    """The actual bug this fix targets: every real equity strategy hardcodes
    quantity=1 (app/strategy/*.py's default_quantity), and F&O strategies
    request a small, contract-agnostic lot count -- neither was ever meant
    to be the real position-size ceiling once risk-based sizing is active."""
    gate = _unlimited_gate()
    signal = Signal(SignalAction.BUY, quantity=1, stop_loss=95)  # stop distance = 5 at price=100

    decision = gate.evaluate(signal, price=100, limits=DEFAULT_LIMITS, open_positions=[], lot_size=1, risk_per_trade_pct=0.05)
    assert decision.approved is True
    # risk budget = 100_000 * 0.05 = 5_000; 5_000 // 5 = 1_000 -- far above the requested quantity of 1.
    assert decision.quantity == 1_000


def test_risk_per_trade_pct_bypasses_the_flat_per_trade_cap_entirely():
    """The futures-specific manifestation of the same bug: max_capital_per_trade
    (a flat rupee amount sized for equity share prices) used to zero out
    ANY index-futures-level trade before risk_per_trade_pct was ever
    consulted, regardless of an isolated pool or risk_per_trade_pct being
    configured. Risk-based sizing must not be gated behind surviving that
    check first."""
    gate = _unlimited_gate()
    limits = RiskLimits(max_capital_allocated=2_000_000, max_capital_per_trade=10_000, max_concurrent_positions=5, circuit_breaker_tripped=False)
    signal = Signal(SignalAction.BUY, quantity=1, stop_loss=23_760)  # NIFTY-like level; stop distance = 240 at price=24_000

    # Sanity check: the flat cap alone (no risk-based sizing) zeroes this out --
    # this is the exact rejection real futures trades were hitting.
    plain_decision = gate.evaluate(signal, price=24_000, limits=limits, open_positions=[], lot_size=75)
    assert plain_decision.approved is False
    assert "per-trade capital cap" in plain_decision.reason

    decision = gate.evaluate(signal, price=24_000, limits=limits, open_positions=[], lot_size=75, risk_per_trade_pct=0.01)
    assert decision.approved is True
    # risk budget = 2_000_000 * 0.01 = 20_000; 20_000 // 240 = 83 raw units;
    # capital headroom (2_000_000 // 24_000 = 83) doesn't tighten it further;
    # rounded down to whole lots of 75 -> 75 (1 lot) -- a real, non-zero size.
    assert decision.quantity == 75
