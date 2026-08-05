from app.strategy.market_filter import MarketFilterConfig, evaluate_market_filter


def test_all_gates_disabled_always_passes():
    result = evaluate_market_filter(MarketFilterConfig(), direction="LONG", close=100)
    assert result.passed is True


def test_adx_gate_rejects_below_threshold():
    config = MarketFilterConfig(min_adx=25)
    result = evaluate_market_filter(config, direction="LONG", close=100, adx=18)
    assert result.passed is False
    assert "ADX" in result.reason


def test_adx_gate_passes_at_or_above_threshold():
    config = MarketFilterConfig(min_adx=25)
    result = evaluate_market_filter(config, direction="LONG", close=100, adx=25)
    assert result.passed is True


def test_adx_gate_rejects_when_not_yet_available():
    config = MarketFilterConfig(min_adx=25)
    result = evaluate_market_filter(config, direction="LONG", close=100, adx=None)
    assert result.passed is False


def test_relative_volume_gate_rejects_below_threshold():
    config = MarketFilterConfig(min_relative_volume=1.5)
    result = evaluate_market_filter(config, direction="LONG", close=100, relative_volume=1.1)
    assert result.passed is False
    assert "relative volume" in result.reason


def test_relative_volume_gate_passes_above_threshold():
    config = MarketFilterConfig(min_relative_volume=1.5)
    result = evaluate_market_filter(config, direction="LONG", close=100, relative_volume=2.0)
    assert result.passed is True


def test_atr_pct_gate_rejects_below_threshold():
    config = MarketFilterConfig(min_atr_pct=1.0)
    result = evaluate_market_filter(config, direction="LONG", close=100, atr_pct=0.5)
    assert result.passed is False
    assert "ATR" in result.reason


def test_atr_pct_gate_passes_above_threshold():
    config = MarketFilterConfig(min_atr_pct=1.0)
    result = evaluate_market_filter(config, direction="LONG", close=100, atr_pct=1.5)
    assert result.passed is True


def test_ema_alignment_requires_bullish_order_for_long():
    config = MarketFilterConfig(require_ema_alignment=True)
    aligned = evaluate_market_filter(config, direction="LONG", close=100, ema_fast=105, ema_mid=102, ema_slow=100)
    misaligned = evaluate_market_filter(config, direction="LONG", close=100, ema_fast=100, ema_mid=102, ema_slow=105)

    assert aligned.passed is True
    assert misaligned.passed is False


def test_ema_alignment_requires_bearish_order_for_short():
    config = MarketFilterConfig(require_ema_alignment=True)
    aligned = evaluate_market_filter(config, direction="SHORT", close=100, ema_fast=95, ema_mid=98, ema_slow=100)
    misaligned = evaluate_market_filter(config, direction="SHORT", close=100, ema_fast=105, ema_mid=102, ema_slow=100)

    assert aligned.passed is True
    assert misaligned.passed is False


def test_vwap_gate_requires_price_above_for_long_and_below_for_short():
    config = MarketFilterConfig(require_price_vs_vwap=True)

    long_above = evaluate_market_filter(config, direction="LONG", close=105, vwap=100)
    long_below = evaluate_market_filter(config, direction="LONG", close=95, vwap=100)
    short_below = evaluate_market_filter(config, direction="SHORT", close=95, vwap=100)
    short_above = evaluate_market_filter(config, direction="SHORT", close=105, vwap=100)

    assert long_above.passed is True
    assert long_below.passed is False
    assert short_below.passed is True
    assert short_above.passed is False


def test_supertrend_gate_requires_matching_direction():
    config = MarketFilterConfig(require_supertrend_direction=True)

    long_with_up = evaluate_market_filter(config, direction="LONG", close=100, supertrend_direction="up")
    long_with_down = evaluate_market_filter(config, direction="LONG", close=100, supertrend_direction="down")
    short_with_down = evaluate_market_filter(config, direction="SHORT", close=100, supertrend_direction="down")

    assert long_with_up.passed is True
    assert long_with_down.passed is False
    assert short_with_down.passed is True


def test_multiple_gates_all_must_pass():
    config = MarketFilterConfig(min_adx=25, min_relative_volume=1.5)

    only_adx_ok = evaluate_market_filter(config, direction="LONG", close=100, adx=30, relative_volume=1.0)
    both_ok = evaluate_market_filter(config, direction="LONG", close=100, adx=30, relative_volume=2.0)

    assert only_adx_ok.passed is False
    assert both_ok.passed is True


def test_first_failing_gate_reason_is_reported_not_a_later_one():
    config = MarketFilterConfig(min_adx=25, min_relative_volume=1.5)
    result = evaluate_market_filter(config, direction="LONG", close=100, adx=10, relative_volume=0.5)
    assert "ADX" in result.reason  # ADX is checked first; that's the reason surfaced
