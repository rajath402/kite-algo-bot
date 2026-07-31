import pytest

from paper_trading.cost_model import CostModel


def test_brokerage_is_capped_on_large_turnover():
    model = CostModel()
    charges = model.compute(buy_value=1_000_000, sell_value=1_000_000)

    # 1,000,000 * 0.03% = 300, capped at 20 per leg -> 40 total
    assert charges.brokerage == pytest.approx(40.0)
    assert charges.stt == pytest.approx(1_000_000 * 0.00025)
    assert charges.exchange_txn_charges == pytest.approx(2_000_000 * 0.0000297)
    assert charges.sebi_charges == pytest.approx(2_000_000 * 0.000001)
    assert charges.stamp_duty == pytest.approx(1_000_000 * 0.00003)
    assert charges.gst == pytest.approx((40.0 + charges.exchange_txn_charges + charges.sebi_charges) * 0.18)
    assert charges.slippage == pytest.approx(2_000_000 * 0.0005)
    assert charges.total == pytest.approx(
        charges.brokerage
        + charges.stt
        + charges.exchange_txn_charges
        + charges.sebi_charges
        + charges.stamp_duty
        + charges.gst
        + charges.slippage
    )


def test_brokerage_uses_rate_when_below_cap():
    model = CostModel()
    charges = model.compute(buy_value=1_000, sell_value=1_000)

    # 1,000 * 0.03% = 0.3 per leg, well under the Rs 20 cap
    assert charges.brokerage == pytest.approx(0.6)


def test_stt_only_applies_to_sell_side():
    model = CostModel()
    charges = model.compute(buy_value=50_000, sell_value=0)
    assert charges.stt == 0.0


def test_stamp_duty_only_applies_to_buy_side():
    model = CostModel()
    charges = model.compute(buy_value=0, sell_value=50_000)
    assert charges.stamp_duty == 0.0
