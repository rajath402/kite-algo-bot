# kite-algo-bot

Standalone Python intraday algo-trading bot for a personal Zerodha account via the Kite Connect API.

Defaults to **paper trading** (simulated fills, real P&L math, no real orders) until explicitly switched to live.

## Status

Paper-trading MVP is complete: all 5 strategies (EMA crossover, RSI+VWAP, Supertrend, Bollinger breakout, ORB), a tabbed dashboard (Overview, Positions, Watchlist, Strategy & Config, Risk & Safety, Kite Login), the risk gate + portfolio-wide circuit breaker, adaptive strategy selection (off by default until real trade history exists), multi-instrument auto-selection (off by default — see below), the production runner (daily login automation, startup/periodic broker reconciliation, auto square-off), and an offline backtesting CLI are all built and merged. Going live with real orders is intentionally not yet enabled; that's gated on accumulating real paper-trading days first.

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

Then open `http://127.0.0.1:8000/` in a browser for the dashboard, organized into tabs — Overview, Positions, Watchlist, Strategy & Config, Risk & Safety, Kite Login:

1. On the **Kite Login** tab: click **Get login link**, log in on Kite's site, copy the `request_token` from the redirect URL, paste it in and click **Submit**.
2. The access token is encrypted at rest and refreshed daily (automatically, if `KITE_LOGIN_ID`/`KITE_LOGIN_PASSWORD`/`KITE_TOTP_SECRET` are set; otherwise repeat step 1 each trading morning).

Trading mode, instrument/tradingsymbol/exchange/lot size/bar timeframe, active strategy, adaptive mode, auto-selection settings, and risk limits are all editable from the dashboard without restarting the app — except tradingsymbol/exchange/lot size/bar timeframe, which need a restart to take effect since the live market-data subscription is fixed at startup (see the note on the **Strategy & Config** tab).

### Multi-instrument auto-selection (optional)

By default the bot trades exactly one instrument (the `tradingsymbol`/`exchange` on the **Strategy & Config** tab). Turn on **Auto-selection** from the **Watchlist** tab to instead let the bot manage a small rotating basket of instruments itself:

1. Populate the watchlist — click **Populate Nifty50 defaults** for a starter list, or add symbols yourself. It's always a curated list; the bot never considers a stock outside it.
2. Flip **Auto-selection** to On and set the concurrency cap (default 4 instruments) and screening interval (default 120s) — both dashboard-editable, no restart needed.
3. On each screening cycle, the bot pre-filters the watchlist by liquidity (avg daily volume) and volatility (ATR%), then checks all 5 strategies against the survivors — whichever fires first promotes that stock and manages the resulting position, up to the concurrency cap.
4. The Watchlist tab shows which symbols are currently active, which strategy promoted them, and whether each already holds an open position — a symbol is never dropped from the active set while it's still holding one.

Every existing risk limit (`max_capital_allocated`, `max_capital_per_trade`, `max_concurrent_positions`, `daily_loss_limit`) applies globally across every instrument at once, including the daily-loss circuit breaker, which checks the whole portfolio's P&L rather than any single instrument's.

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
