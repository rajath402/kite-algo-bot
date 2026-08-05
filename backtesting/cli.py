"""CLI entry point: python -m backtesting.cli (or python -m backtesting).

Deliberately does not start the FastAPI app, touch app.persistence.db, or
require any .env setup beyond what --source kite needs (Kite auth). The
CSV path works in a bare checkout with just `pip install -e .`.
"""

from __future__ import annotations

import argparse
import sys
import time
from datetime import datetime, timedelta

from app.config import InstrumentMode
from app.strategy.registry import AVAILABLE_FUTURES_STRATEGIES, AVAILABLE_STRATEGIES
from backtesting.data_sources import TIMEFRAME_TO_KITE_INTERVAL, CSVDataSource, DataSource, KiteHistoricalDataSource
from backtesting.results import BacktestSummary
from backtesting.runner import run_backtest

SUPPORTED_TIMEFRAME_MINUTES = sorted(int(td.total_seconds() // 60) for td in TIMEFRAME_TO_KITE_INTERVAL)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backtesting.cli",
        description="Replay historical candles through the built-in strategies.",
        epilog=(
            "Known limitations: each strategy is backtested as if it had the whole "
            "capital pool to itself (no cross-strategy contention in one run); the "
            "daily-loss circuit breaker is never replayed; indicators recompute from "
            "the full window every bar (O(n^2) — fine for a few months of 5-min+ "
            "bars, slower for a year of 1-minute data)."
        ),
    )
    parser.add_argument("--symbol", required=True, dest="tradingsymbol")
    parser.add_argument("--exchange", required=True)
    parser.add_argument("--from", required=True, dest="from_date", type=_parse_date)
    parser.add_argument("--to", required=True, dest="to_date", type=_parse_date)
    parser.add_argument("--timeframe", required=True, type=int, choices=SUPPORTED_TIMEFRAME_MINUTES, help="minutes")
    parser.add_argument("--source", required=True, help="csv:<path> or kite")
    # Union of every registry's names here — the actual name<->instrument_mode
    # match is enforced by run_backtest() (via app.strategy.registry's two
    # separate registries), so an invalid combination like
    # "--strategy futures_orb --instrument-mode equity_intraday" still fails
    # clearly, just a little later (at run_backtest(), not argparse).
    all_strategy_names = sorted({*AVAILABLE_STRATEGIES.keys(), *AVAILABLE_FUTURES_STRATEGIES.keys()})
    parser.add_argument("--strategy", default="all", choices=[*all_strategy_names, "all"])
    parser.add_argument("--instrument-mode", default="equity_intraday", choices=[m.value for m in InstrumentMode])
    parser.add_argument("--instrument-token", type=int, default=None, help="skips symbol->token lookup for --source kite")
    parser.add_argument("--lot-size", type=int, default=1)
    parser.add_argument("--max-capital-allocated", type=float, default=50_000)
    parser.add_argument("--max-capital-per-trade", type=float, default=10_000)
    parser.add_argument("--max-concurrent-positions", type=int, default=2)
    parser.add_argument("--no-risk-gate", action="store_true", help="use raw strategy signal quantities, skip sizing")
    return parser


def _parse_date(value: str) -> datetime:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return datetime.strptime(value, "%Y-%m-%d")


def _build_data_source(args, kite_factory=None) -> tuple[DataSource, int]:
    """Returns (data_source, instrument_token). instrument_token is only
    meaningful/used for --source kite; CSVDataSource ignores it."""
    if args.source.startswith("csv:"):
        return CSVDataSource(args.source[len("csv:") :]), args.instrument_token or 0

    if args.source == "kite":
        from app.broker.kite_client import get_kite
        from app.runner import resolve_instrument_token

        kite = (kite_factory or get_kite)()
        token = args.instrument_token or resolve_instrument_token(kite, args.tradingsymbol, args.exchange)
        return KiteHistoricalDataSource(kite), token

    raise ValueError(f"Unrecognized --source '{args.source}' — expected 'csv:<path>' or 'kite'")


def _print_summary_table(summaries: dict[str, BacktestSummary]) -> None:
    header = f"{'Strategy':<20}{'Trades':>8}{'Win Rate':>10}{'Net P&L':>14}{'Max DD':>12}{'Score':>9}{'Eligible':>10}"
    print(header)
    print("-" * len(header))
    for name, summary in summaries.items():
        result, card = summary.result, summary.score_card
        score_str = f"{card.score:.2f}" if card.eligible else "-"
        print(
            f"{name:<20}{result.trade_count:>8}{result.win_rate * 100:>9.1f}%"
            f"{result.total_net_pnl:>14,.2f}{result.max_drawdown:>12,.2f}{score_str:>9}{str(card.eligible):>10}"
        )
    print()

    eligible = {name: s for name, s in summaries.items() if s.score_card.eligible}
    if eligible:
        best_name = max(eligible, key=lambda n: eligible[n].score_card.score)
        print(f"Best eligible: {best_name} (score {eligible[best_name].score_card.score:.2f})")
    print(
        "Note: Eligible=False means this window didn't clear the 20-trading-day / "
        "50-trade floor from app/adaptive/scoring.py — treat its score as informational."
    )


def main(argv: list[str] | None = None, kite_factory=None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        data_source, instrument_token = _build_data_source(args, kite_factory=kite_factory)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    timeframe = timedelta(minutes=args.timeframe)
    started_at = time.monotonic()
    summaries = run_backtest(
        args.strategy,
        data_source,
        instrument_token=instrument_token,
        tradingsymbol=args.tradingsymbol,
        exchange=args.exchange,
        timeframe=timeframe,
        from_date=args.from_date,
        to_date=args.to_date,
        instrument_mode=InstrumentMode(args.instrument_mode),
        max_capital_allocated=args.max_capital_allocated,
        max_capital_per_trade=args.max_capital_per_trade,
        max_concurrent_positions=args.max_concurrent_positions,
        lot_size=args.lot_size,
        use_risk_gate=not args.no_risk_gate,
    )
    elapsed = time.monotonic() - started_at
    candle_count = len(next(iter(summaries.values())).result.equity_curve) if summaries else 0

    print(
        f"Backtest: {args.tradingsymbol} ({args.exchange})  {args.timeframe}-min bars  "
        f"{args.from_date.date()} -> {args.to_date.date()}  ({candle_count} candles loaded)"
    )
    print(
        f"Instrument mode: {args.instrument_mode} | Capital: {args.max_capital_allocated:g} allocated / "
        f"{args.max_capital_per_trade:g} per trade | Risk Gate: {'OFF' if args.no_risk_gate else 'ON'}\n"
    )
    _print_summary_table(summaries)
    print(f"\n{len(summaries)} strategy(s), {candle_count} candles in {elapsed:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
