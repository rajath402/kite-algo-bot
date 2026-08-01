# kite-algo-bot

Standalone Python intraday algo-trading bot for a personal Zerodha account via the Kite Connect API.

Defaults to **paper trading** (simulated fills, real P&L math, no real orders) until explicitly switched to live.

## Status

Paper-trading MVP is complete: all 5 strategies (EMA crossover, RSI+VWAP, Supertrend, Bollinger breakout, ORB), the dashboard, the risk gate + circuit breaker, adaptive strategy selection (off by default until real trade history exists), the production runner (daily login automation, startup/periodic broker reconciliation, auto square-off), and an offline backtesting CLI are all built and merged. Going live with real orders is intentionally not yet enabled; that's gated on accumulating real paper-trading days first.
Paper-trading MVP is complete: all 5 strategies (EMA crossover, RSI+VWAP, Supertrend, Bollinger breakout, ORB), the dashboard, the risk gate + circuit breaker, adaptive strategy selection (off by default until real trade history exists), and the production runner — daily login automation, startup/periodic broker reconciliation, and auto square-off — are all built and merged. Going live with real orders is intentionally not yet enabled; that's gated on accumulating real paper-trading days first.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# fill in KITE_API_KEY / KITE_API_SECRET from developers.kite.trade,
# and generate SECRET_ENCRYPTION_KEY:
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

# Optional — only needed if you want to try automated daily login (set
# KITE_LOGIN_ID/KITE_LOGIN_PASSWORD/KITE_TOTP_SECRET in .env). The manual
# login flow below never touches Playwright.
playwright install chromium

uvicorn app.main:app --reload
```

Then open `http://127.0.0.1:8000/` in a browser for the dashboard:

1. Use the "Kite login" card: click **Get login link**, log in on Kite's site, copy the `request_token` from the redirect URL, paste it in and click **Submit**.
2. The access token is encrypted at rest and refreshed daily (automatically, if `KITE_LOGIN_ID`/`KITE_LOGIN_PASSWORD`/`KITE_TOTP_SECRET` are set; otherwise repeat step 1 each trading morning).

Trading mode, instrument/tradingsymbol/exchange/lot size/bar timeframe, active strategy, adaptive mode, and risk limits are all editable from the same dashboard page without restarting the app — except tradingsymbol/exchange/lot size/bar timeframe, which need a restart to take effect since the live market-data subscription is fixed at startup (see the note under the dashboard's Controls card).

### Running tests

```bash
pytest
```

## Backtesting

Replays historical OHLCV candles through the same `Strategy` interface live/paper trading uses, so you can evaluate a strategy in minutes instead of waiting months for real trade history. It's a standalone CLI — no dashboard, no database, and (with a local CSV) no `.env` setup at all.

```bash
python -m backtesting.cli \
    --symbol RELIANCE --exchange NSE \
    --from 2025-01-01 --to 2025-06-30 --timeframe 5 \
    --source csv:path/to/reliance_5min.csv --strategy all
```

- `--source csv:<path>` reads a local CSV with a `date,open,high,low,close,volume` header (matches Kite's own historical-data export, and Yahoo Finance/stooq exports with no pre-processing) — the primary path, since Kite's historical-data API carries its own separate monthly fee. `--source kite` uses a real Kite account instead, if you have that subscription.
- `--strategy all` (default) runs all 5 built-in strategies over the same data and prints a summary table (trades, win rate, net P&L, max drawdown, and the same risk-adjusted score/eligibility floor the live adaptive-selection layer uses — see `backtesting/fixtures/sample_candles.csv` for a tiny example file, or `--strategy ema_crossover` etc. for just one).
- Known limitations (by design, not bugs): each strategy is backtested as if it had the whole capital pool to itself — no cross-strategy capital contention within one run; the daily-loss circuit breaker is never replayed; indicators recompute from the full candle window every bar, so a full year of 1-minute data across all 5 strategies can take tens of seconds to minutes.

## Plan

The full build plan (architecture, strategy/risk design, phased rollout) lives in this session's plan file and is being executed phase by phase — see commit history for progress against it.
