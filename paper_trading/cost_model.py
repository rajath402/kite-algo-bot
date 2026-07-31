"""Models Zerodha's real intraday-equity charge structure so paper P&L is a
trustworthy preview of live performance, not a raw price delta.

Rates below are a best-effort snapshot and WILL drift — brokerage/STT/SEBI
rates and stamp duty have all changed more than once in recent years.
Verify current rates at zerodha.com/charges (or kite.trade/connect for the
API fee) before trusting paper P&L numbers for a real capital decision;
until then treat this as "close enough to be useful," not exact.

Charges modeled (equity intraday, MIS):
- Brokerage: min(rate * turnover, cap) per executed order (both legs)
- STT: sell-side only
- Exchange transaction charges: both legs
- SEBI turnover fee: both legs
- Stamp duty: buy-side only
- GST: 18% on (brokerage + exchange txn charges + SEBI fee)
- Slippage: a flat estimate on both legs, since a paper fill at the exact
  tick price is optimistic compared to a real market order
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class ChargeRates:
    brokerage_rate: float = 0.0003  # 0.03% per executed order
    brokerage_cap: float = 20.0  # Zerodha's flat per-order cap
    stt_sell_rate: float = 0.00025  # 0.025% of sell turnover, intraday equity
    exchange_txn_rate: float = 0.0000297  # NSE; BSE differs slightly
    sebi_rate: float = 0.000001  # ~Rs 10 per crore, both legs
    stamp_duty_buy_rate: float = 0.00003  # 0.003% of buy turnover
    gst_rate: float = 0.18
    slippage_rate: float = 0.0005  # 0.05% of turnover per leg, as an estimate


@dataclass
class ChargeBreakdown:
    brokerage: float
    stt: float
    exchange_txn_charges: float
    sebi_charges: float
    stamp_duty: float
    gst: float
    slippage: float

    @property
    def total(self) -> float:
        return (
            self.brokerage
            + self.stt
            + self.exchange_txn_charges
            + self.sebi_charges
            + self.stamp_duty
            + self.gst
            + self.slippage
        )


class CostModel:
    def __init__(self, rates: ChargeRates | None = None):
        self.rates = rates or ChargeRates()

    def compute(self, buy_value: float, sell_value: float) -> ChargeBreakdown:
        r = self.rates

        brokerage = self._brokerage_leg(buy_value) + self._brokerage_leg(sell_value)
        stt = sell_value * r.stt_sell_rate
        exchange_txn = (buy_value + sell_value) * r.exchange_txn_rate
        sebi = (buy_value + sell_value) * r.sebi_rate
        stamp_duty = buy_value * r.stamp_duty_buy_rate
        gst = (brokerage + exchange_txn + sebi) * r.gst_rate
        slippage = (buy_value + sell_value) * r.slippage_rate

        return ChargeBreakdown(
            brokerage=brokerage,
            stt=stt,
            exchange_txn_charges=exchange_txn,
            sebi_charges=sebi,
            stamp_duty=stamp_duty,
            gst=gst,
            slippage=slippage,
        )

    def _brokerage_leg(self, turnover: float) -> float:
        if turnover <= 0:
            return 0.0
        return min(turnover * self.rates.brokerage_rate, self.rates.brokerage_cap)
