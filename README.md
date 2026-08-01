# kite-algo-bot

Standalone Python intraday algo-trading bot for a personal Zerodha account via the Kite Connect API.

Defaults to **paper trading** (simulated fills, real P&L math, no real orders) until explicitly switched to live.

## Status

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

## Plan

The full build plan (architecture, strategy/risk design, phased rollout) lives in this session's plan file and is being executed phase by phase — see commit history for progress against it.
