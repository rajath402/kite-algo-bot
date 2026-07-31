"""Models Zerodha's real charge structure so paper P&L is a trustworthy
preview of live performance, not a raw price delta.

Rates below are a best-effort snapshot and WILL drift — brokerage/STT/SEBI
rates and stamp duty have all changed more than once in recent years.
Verify current rates at zerodha.com/charges (or kite.trade/connect for the
API fee) before trusting paper P&L numbers for a real capital decision;
until then treat this as "close enough to be useful," not exact. This
applies to all three segments modeled here — equity intraday AND the F&O
(options/futures) rates below are just as prone to drifting as the equity
ones and should be re-checked before going live with real capital.

Charges modeled (equity intraday, MIS):
- Brokerage: min(rate * turnover, cap) per executed order (both legs)
- STT: sell-side only
- Exchange transaction charges: both legs
- SEBI turnover fee: both legs
- Stamp duty: buy-side only
- GST: 18% on (brokerage + exchange txn charges + SEBI fee)
- Slippage: a flat estimate on both legs, since a paper fill at the exact
  tick price is optimistic compared to a real market order

Charges modeled (index options, and futures) follow the exact same shape
(brokerage / STT / exchange txn / SEBI / stamp duty / GST / slippage) but
with the F&O rate schedule instead of the equity one — see
``ChargeRates.for_options()`` and ``ChargeRates.for_futures()`` below. The
one that's most likely to have moved since this was written is STT: it's
still charged on SELL-side turnover only (same rule as equity intraday),
but at a different, segment-specific rate (options STT is on premium
turnover, futures STT is on contract-value turnover) — double-check that
one first at zerodha.com/charges.

Which rate set applies is selected via ``app.config.InstrumentMode`` (the
enum the rest of the bot already uses to mean "what kind of instrument is
this run trading") rather than a separate segment enum defined here.
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import InstrumentMode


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

    @staticmethod
    def for_equity_intraday() -> "ChargeRates":
        """Equity intraday (MIS) — the original/default rate set."""
        return ChargeRates()

    @staticmethod
    def for_options() -> "ChargeRates":
        """NSE index options, best-effort published-rate snapshot.

        - Brokerage: flat ~Rs 20 per executed order, or 0.03% of premium
          turnover, whichever is lower — modeled with the same
          brokerage_rate/cap mechanism equity already uses, since 0.03% of
          premium turnover exceeds Rs 20 at almost any realistic lot size,
          so the cap dominates in practice.
        - STT: ~0.1% of SELL-side premium turnover. This is the single rate
          most likely to have changed since this was written (it has moved
          more than once) — verify at zerodha.com/charges before trusting
          it for a real capital decision.
        - Exchange transaction charge: ~0.03503% of premium turnover, both
          legs (NSE F&O).
        - SEBI charges: same as equity, ~Rs 10/crore, both legs.
        - Stamp duty: ~0.003% of buy-side premium turnover, same rate as
          equity.
        - GST: 18% on (brokerage + exchange txn + SEBI), same formula as
          equity.
        """
        return ChargeRates(
            brokerage_rate=0.0003,
            brokerage_cap=20.0,
            stt_sell_rate=0.001,
            exchange_txn_rate=0.0003503,
            sebi_rate=0.000001,
            stamp_duty_buy_rate=0.00003,
            gst_rate=0.18,
            slippage_rate=0.0005,
        )

    @staticmethod
    def for_futures() -> "ChargeRates":
        """NSE index/stock futures, best-effort published-rate snapshot.

        - Brokerage: flat ~Rs 20 per executed order — modeled via the same
          rate/cap mechanism (0.03% of a typical futures lot's turnover
          clears Rs 20 almost immediately, so the cap dominates).
        - STT: ~0.02% of SELL-side contract-value turnover.
        - Exchange transaction charge: ~0.0019% of turnover, both legs
          (NSE F&O).
        - SEBI charges: same as equity, ~Rs 10/crore, both legs.
        - Stamp duty: ~0.003% of buy-side turnover, same rate as equity.
        - GST: 18% on (brokerage + exchange txn + SEBI), same formula as
          equity.
        """
        return ChargeRates(
            brokerage_rate=0.0003,
            brokerage_cap=20.0,
            stt_sell_rate=0.0002,
            exchange_txn_rate=0.000019,
            sebi_rate=0.000001,
            stamp_duty_buy_rate=0.00003,
            gst_rate=0.18,
            slippage_rate=0.0005,
        )


_DEFAULT_RATES_BY_MODE: dict[InstrumentMode, ChargeRates] = {
    InstrumentMode.EQUITY_INTRADAY: ChargeRates.for_equity_intraday(),
    InstrumentMode.INDEX_OPTIONS: ChargeRates.for_options(),
    InstrumentMode.FUTURES: ChargeRates.for_futures(),
}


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
        # An explicit `rates` here is a deliberate pin (e.g. "always charge
        # equity rates no matter what segment is actually being traded") and
        # takes precedence over the per-instrument_mode resolution done in
        # compute() below. `self.rates` mirrors the pre-existing public
        # attribute (defaulting to equity rates) so any code that read
        # `CostModel().rates` before this change keeps seeing the same
        # thing; `self._rates_override` is what compute() actually checks
        # to decide whether a pin was requested.
        self._rates_override = rates
        self.rates = rates or ChargeRates.for_equity_intraday()

    def compute(
        self,
        buy_value: float,
        sell_value: float,
        instrument_mode: InstrumentMode = InstrumentMode.EQUITY_INTRADAY,
    ) -> ChargeBreakdown:
        r = self._rates_override or _DEFAULT_RATES_BY_MODE[instrument_mode]

        brokerage = self._brokerage_leg(buy_value, r) + self._brokerage_leg(sell_value, r)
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

    def _brokerage_leg(self, turnover: float, rates: ChargeRates) -> float:
        if turnover <= 0:
            return 0.0
        return min(turnover * rates.brokerage_rate, rates.brokerage_cap)
