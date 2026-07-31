# kite-algo-bot

Standalone Python intraday algo-trading bot for a personal Zerodha account via the Kite Connect API.

Defaults to **paper trading** (simulated fills, real P&L math, no real orders) until explicitly switched to live.

## Status

Phase 1 in progress: project scaffold, runtime config, Kite auth (manual `request_token` login), and persistence models are in place. Market data ingestion, strategies, the risk gate, and the full dashboard come next.

## Setup

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"

cp .env.example .env
# fill in KITE_API_KEY / KITE_API_SECRET from developers.kite.trade,
# and generate SECRET_ENCRYPTION_KEY:
python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"

uvicorn app.main:app --reload
```

Then:
1. `GET /auth/login-url` for the Kite login link, log in in your browser.
2. Copy the `request_token` from the redirect URL.
3. `POST /auth/exchange {"request_token": "..."}` to complete login. The access token is encrypted at rest and refreshed daily (manual for now; automated in a later phase).

## Plan

The full build plan (architecture, strategy/risk design, phased rollout) lives in this session's plan file and is being executed phase by phase — see commit history for progress against it.
