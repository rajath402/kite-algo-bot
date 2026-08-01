# kite-algo-bot — Project Overview

This file is a single-page reference: what this project is and why it's built this way, what software you need to run and test it on your own machine, and the plan for eventually going live with real money.

## 1. What this is

A standalone Python application that logs into your own Zerodha account via the Kite Connect API, watches the market live, and decides when to buy/sell intraday — entirely with rule-based/indicator strategies, **no LLM calls at runtime**. It supports multiple switchable strategies, a runtime-configurable instrument (stocks/options/futures), starts in paper-trading mode with live P&L, and only places real orders once explicitly switched to live mode. Optionally (opt-in, off by default) it can instead auto-select and trade a small rotating basket of instruments from a curated watchlist, holding several positions concurrently — see §7.

Because real money and SEBI regulation are eventually involved, the whole project treats safety and staged rollout as first-class: paper mode by default, a risk gate with a daily-loss circuit breaker, idempotent order placement, and — critically — going live is not a flag you flip on day one. It's gated on real paper-trading history.

### Key design decisions

- **Single Python process, asyncio-based** — market data ingestion, indicator computation, strategy decisions, risk gating, and order execution all run as one process with internally modular pieces, not separate services. Simpler to run and reason about at this scale.
- **Paper trading is the default and the safety net** — simulated fills from live tick prices, with a realistic cost model (brokerage, STT, exchange/GST/SEBI charges, slippage) so the paper P&L is a trustworthy preview of live performance, not an optimistic raw price delta.
- **5 built-in strategies**, each a pure function of market state → a signal, so they're fully unit-testable without a live connection: EMA Crossover (9/21), RSI+VWAP confirmation, Supertrend, Bollinger Band breakout, and Opening Range Breakout (ORB). None are guaranteed profitable — they're transparent, backtestable starting points.
- **A position belongs to whichever strategy opened it for its entire life.** Switching the "active" strategy only changes which strategy is consulted for brand-new entries — an open position keeps being managed by whatever opened it.
- **Adaptive strategy selection is opt-in and ships inert.** It can run every strategy in shadow/paper mode and auto-promote the best-scoring one once a day, but only once a strategy has ≥20 distinct trading days AND ≥50 trades in a rolling 90-day window. With zero real trading days so far, this layer does nothing regardless of whether it's toggled on — that's deliberate.
- **Multi-instrument auto-selection is opt-in and mirrors that same pattern** (§7): off by default, a curated watchlist rather than the full NSE universe, and a periodic screen (liquidity + volatility filter, then any of the 5 strategies for an entry signal) rather than one-shot configuration.
- **The Risk Gate is the only path from a signal to an order**, checking in order: circuit-breaker-tripped → reconciliation-halted → position-sizing cap → max-open-positions → total-capital-allocated → rate limiter (SEBI's 10 orders/sec retail ceiling). Exactly one `RiskGate` (and its rate limiter) is shared across every concurrently-traded instrument, never one per instrument — otherwise N instruments could each independently burst 10 orders/sec, blowing past the SEBI ceiling in aggregate.
- **The daily-loss circuit breaker is portfolio-wide, not per-instrument.** It aggregates every open position's P&L across the whole account (marking each to its own latest known price) before deciding whether to trip, and squares off every open position across every instrument at once when it does — a single instrument's loss can't hide inside an otherwise-healthy portfolio, and a trip can't leave other instruments' positions open.
- **Order placement is idempotent** — a PENDING intent row (UUID, also sent as Kite's order `tag`) is written before any real order call, so an ambiguous failure is resolved by querying the broker for that tag rather than ever blind-retrying.
- **The broker is ground truth, never the local database.** On startup and periodically while running, local state is reconciled against `kite.positions()`/`kite.orders()`; any disagreement halts new entries and alerts, fail-safe rather than fail-open.

## 2. Architecture at a glance

```
app/
├── main.py              FastAPI app + lifespan (starts the scheduler(s) and the production runner)
├── runner.py             Production wiring: builds an EnginePool (one TradingEngine per instrument,
│                         sharing one MarketDataIngestor and one RiskGate) from RuntimeConfig, feeds
│                         live ticks in, survives crashes (connectivity vs internal failure
│                         classification), runs periodic broker reconciliation + instrument selection
├── engine.py             TradingEngine — ties ingestion, strategies, Risk Gate, and Order Executor
│                         together for one instrument, one bar-close decision pass at a time. Only
│                         the active strategy opens new entries UNLESS auto-selection (§7) is on, in
│                         which case any of its strategies may open one
├── config.py             Deploy-time settings (.env) — API keys, DB path, seed values
├── broker/               kite_client.py (shared KiteConnect client + resolve_instrument_token),
│                         auth.py (manual + the daily-login contract), headless_login.py (Playwright
│                         + pyotp automation)
├── ingestion/            candles.py (tick → OHLCV aggregation), ticker.py (KiteTicker wrapper, with
│                         dynamic subscribe()/unsubscribe() for a changing instrument set),
│                         kite_history.py (shared kite.historical_data() fetching)
├── strategy/             base.py (Strategy interface), the 5 strategies, indicators.py, registry.py,
│                         evaluate.py (shared indicator→snapshot→signal evaluation, reused by both
│                         the live engine and the selection screener's candidate probe)
├── execution/            risk_manager.py (Risk Gate), order_executor.py (idempotent order writer),
│                         reconciliation.py (broker-vs-local mismatch detection + halt),
│                         circuit_breaker.py (portfolio-wide daily-loss check + square-off)
├── adaptive/             shadow.py, scoring.py, selector.py, scheduler.py — the opt-in auto-
│                         strategy-selection layer
├── selection/            screener.py (liquidity/volatility filter), selector.py (evaluate_watchlist
│                         — screens candidates, decides promote/demote), default_watchlist.py
│                         (Nifty50-style convenience seed) — the opt-in auto-instrument-selection
│                         layer (§7), a sibling of adaptive/ but for "which stock" rather than
│                         "which strategy"
├── scheduling/           scheduler.py (daily login + auto-square-off cron jobs), squareoff.py
├── alerts/telegram.py    One-way Telegram notifications (trade entries/exits, circuit breaker,
│                         auth/reconciliation failures) — never raises, alerting is a side channel
├── persistence/          models.py (SQLModel tables, including WatchlistInstrument/ActiveInstrument
│                         for auto-selection), db.py (SQLite/WAL engine + seeding)
└── dashboard/            api.py (REST + WebSocket, including /api/watchlist* + /api/selection/status),
                          templates/dashboard.html (tabbed UI — Overview/Positions/Watchlist/
                          Strategy & Config/Risk & Safety/Kite Login — server-rendered, vanilla JS,
                          no separate frontend build)
paper_trading/            simulator.py, cost_model.py — realistic simulated fills and charges
tests/                    pytest suite, one file per module, SDK boundary mocked (below)
```

## 3. Current status

| Phase | What it covers | Status |
|---|---|---|
| 0 | Scaffold, config, manual Kite auth, persistence models | ✅ Done |
| 1–2 | Market data ingestion, all 5 strategies, Risk Gate, Order Executor, dashboard, cost model, Telegram alerts | ✅ Done |
| 3 | Adaptive strategy selection (shadow mode, scoring, daily selector) — ships inert until real trade history exists | ✅ Done |
| 7 | Production runner (the piece that actually starts the engine/ticker), daily headless login, startup + periodic broker reconciliation, auto square-off | ✅ Done |
| — | Multi-instrument auto-selection: curated watchlist, liquidity/volatility screening, concurrent positions via a shared-RiskGate EnginePool, portfolio-wide circuit breaker (see §7) | ✅ Done |
| 4 | Go live with a small capital cap | ⏳ Not started — see §5 below |

Nothing has been deployed anywhere yet — everything so far has been built and tested against a mocked Kite Connect SDK. The bot has **zero real trading days** of history.

## 4. Software you need to run this on your own machine

- **Python 3.11+** (the project requires `>=3.11`, matches the Docker base image `python:3.11-slim`).
- **A Zerodha Kite Connect developer account** — `KITE_API_KEY`/`KITE_API_SECRET` from [developers.kite.trade](https://developers.kite.trade). Verify the current data API pricing there before committing (it's changed more than once).
- **Python dependencies** (installed via `pip install -e ".[dev]"`, from `pyproject.toml`):
  - `kiteconnect` — the official Zerodha SDK (REST + WebSocket ticker)
  - `fastapi` + `uvicorn[standard]` — the dashboard/API server
  - `sqlmodel` — SQLite persistence (WAL mode)
  - `apscheduler` — the daily login / auto-square-off / adaptive-selection cron jobs
  - `httpx` — Telegram alerts (plain HTTPS POST, no bot framework)
  - `pyotp` + `playwright` — automated daily login (TOTP + headless browser); **optional** at runtime, only exercised if `KITE_LOGIN_ID`/`KITE_LOGIN_PASSWORD`/`KITE_TOTP_SECRET` are set
  - `pydantic-settings` — `.env`-backed configuration
  - `cryptography` — Fernet encryption for the access token at rest
  - `jinja2` — server-rendered dashboard template
  - `websockets` — the dashboard's live-push `/ws` endpoint
  - Dev-only: `pytest`, `pytest-asyncio`
- **Playwright's Chromium browser** (`playwright install chromium`) — only needed if you want to try the automated daily-login job locally. The manual "paste request_token" flow in the dashboard never touches Playwright.
- **No separate database server** — SQLite is bundled with Python; the DB file and encrypted token file live under `./data/` (already gitignored).

See `README.md` for the exact copy-pasteable setup commands.

## 5. How this was tested (so you can run the same checks)

Every test in `tests/` runs with **zero live network access and zero real Kite account** — the Kite Connect SDK is mocked at its boundary (`unittest.mock.patch` on `KiteConnect`/`KiteTicker`), not stubbed internally, so the tests exercise the real integration code up to the point of an actual HTTP/WebSocket call.

- `tests/conftest.py` has an autouse fixture that gives every test its own throwaway SQLite DB and a fresh Fernet encryption key, so tests never share state or touch a real `.env`/`data/` directory.
- Async code (the ticker, the production runner) is tested with `pytest-asyncio` (`asyncio_mode = "auto"`), using fake/injectable collaborators (a `FakeKiteTicker` test double, injectable `sleep_fn` for the crash-restart supervisor's backoff logic) so nothing needs a real timer or socket.
- Playwright is never actually launched in tests — `headless_login.py` accepts an injectable `playwright_factory`, and tests substitute a fake context manager yielding mock browser/page objects.
- Run the whole suite with:
  ```bash
  pytest
  ```
  As of this writing: 240 tests, all passing — including dedicated coverage for the multi-instrument work (§7): the shared-rate-limiter regression, the portfolio-wide circuit breaker aggregating across instruments, watchlist screener/selector logic, dynamic ticker subscribe/unsubscribe, and the watchlist dashboard endpoints.

## 6. Go-live plan

**Nothing here has been enabled yet.** This is the sequence to actually get to placing real orders, in order — do not skip ahead:

1. **Get the bot running continuously in paper mode against live market data.** Right now it's only ever been run in short-lived local sessions. It needs to run unattended, during real market hours, for real consecutive trading days — which in practice means deploying it somewhere always-on (a small VPS; the Docker/Caddy/systemd scaffolding for this already exists in the repo but hasn't been used yet — ask for the deployment runbook when you're ready for this step).
2. **Accumulate real paper-trading history.** The same floor the adaptive-selection layer already enforces in code (≥20 distinct trading days AND ≥50 trades) is a reasonable bar for trusting *any* strategy's numbers, adaptive mode or not. Watch the dashboard's P&L, open/closed positions, and the adaptive scoring card (even with adaptive mode off, `/api/adaptive` shows each strategy's live score once it has data) over this period.
3. **Deliberately try to break the safety mechanisms**, per the plan's own verification checklist, before trusting them with real money:
   - Temporarily lower `daily_loss_limit` to force the circuit breaker to trip on purpose, and confirm it actually blocks new entries and squares off open positions.
   - Kill the process mid-session and confirm on restart it reconciles against `kite.positions()`/`kite.orders()` rather than trusting its own DB blindly (this requires a real Kite account and at least one live-mode test position, or careful manual DB/broker state seeding).
   - Confirm the auto-square-off job actually fires at its scheduled time and closes everything.
   - Confirm a forced WebSocket disconnect triggers the reconnect + history-refill path, not silent staleness.
4. **Compliance/infrastructure checklist before any live order:**
   - A **static IP address whitelisted** in the Kite Connect developer console — required for live order placement, not for paper mode. A VPS gives you this by default; a home connection usually doesn't.
   - Confirm you're staying under SEBI's 10 orders/sec retail ceiling (the Risk Gate's token bucket already enforces this, but it's worth understanding why it's there).
   - Since Aug 1 2025, retail algo trading under this rate for your own account (or spouse/dependent children/parents) doesn't require formal algo-provider registration — but you cannot trade on behalf of anyone else.
5. **Flip `trading_mode` to `live` from the dashboard with a small, explicit capital cap** (`max_capital_allocated`/`max_capital_per_trade` set conservatively) — not a full-size allocation on day one.
6. **Keep paper mode's shadow comparison running.** The adaptive layer's shadow-tracking mechanism already runs non-active strategies in parallel; the same idea applies at the account level — watch live fills against what paper mode would have done, for a while, before scaling capital up.
7. **Only after that**, consider raising capital limits, enabling adaptive mode (once strategies are individually eligible), or enabling multi-instrument auto-selection (§7) — ideally only after you've already trusted the bot running one instrument live for a while.

Nothing in the codebase auto-advances through these steps — every one of them is a manual decision made from the dashboard or `.env`, by design.

## 7. Multi-instrument auto-selection

Opt-in (`RuntimeConfig.auto_select_enabled`, off by default) and built as a sibling to the adaptive strategy-selection layer (§1) — same philosophy (ships inert, promotes only on real signal, fully dashboard-configurable), applied to *which instrument(s)* to trade instead of *which strategy*.

**How it works:**
- You curate a **watchlist** (`WatchlistInstrument` table) from the dashboard's Watchlist tab — add symbols manually, or one-click-populate a Nifty50-style starter list (`app/selection/default_watchlist.py`, a convenience seed, not a maintained index feed). The bot never considers a stock outside this list.
- On a periodic cycle (`screening_interval_seconds`, default 120s, dashboard-editable with no restart) `app/selection/selector.py::evaluate_watchlist()` runs:
  1. **Demotion pass** — any currently-active instrument with no open position is re-screened; if it now fails the liquidity/volatility filter, it's demoted. An instrument with an open position is structurally excluded from this check — it can never be demoted while still holding one.
  2. **Promotion pass** — for each enabled, not-yet-active watchlist symbol: resolve its instrument token (cached after the first lookup), run the liquidity (avg daily volume) + volatility (ATR%) filter (`app/selection/screener.py`, pure functions, no DB/Kite), and if it passes, check all 5 strategies for an entry signal using the same evaluation path (`app/strategy/evaluate.py`) the live engine itself uses — so the screening probe can never drift from real bar-close behavior. Whichever strategy fires first promotes the instrument and owns the resulting position.
  3. Promotions are capped at `max_concurrent_instruments` (default 4), first-come-first-served over watchlist order — there's no ranking/eviction of an already-active-but-flat instrument to make room for a "better" new signal yet (a natural extension of the adaptive layer's `ScoreCard` pattern, deliberately deferred).
- Promoted/demoted instruments are tracked in `ActiveInstrument`, and `app/runner.py`'s `EnginePool` applies the decision: builds/tears down a `TradingEngine` per instrument, subscribes/unsubscribes it on the one shared `MarketDataIngestor` (`app/ingestion/ticker.py`'s `subscribe()`/`unsubscribe()`), and — since a promotion already has fresh historical candles in hand — runs one `on_bar_close()` immediately rather than waiting for the next live tick.
- **Restart recovery is broker-anchored, not DB-anchored:** on startup, the pool seeds itself from `ActiveInstrument` **union** any instrument with an `OPEN` `Position` row — an open position (which reconciliation keeps honest against the broker) can never be silently dropped just because its `ActiveInstrument` breadcrumb is missing.
- **One `RiskGate` (and its SEBI-rate-limit token bucket) is shared across every engine in the pool**, not one per instrument — this was a genuine bug caught and fixed while building this: naively giving each per-instrument `TradingEngine` its own default `RiskGate` would let N instruments each burst 10 orders/sec independently, blowing past the retail ceiling in aggregate.
- **The daily-loss circuit breaker (`app/execution/circuit_breaker.py`) is portfolio-wide**, not per-engine — another real gap this closed: the original single-instrument design only ever looked at one instrument's unrealized P&L, so two positions each losing less than the daily limit individually — but more than it combined — would never have tripped it. It now marks every open position (any instrument) to its own latest known price, sums realized + unrealized across the whole account, and on trip squares off everything at once.

**Explicitly out of scope (v1):** `backtesting/` has no multi-instrument replay/selection support — it still replays one strategy against one symbol at a time. Extending it to backtest the watchlist-screening behavior itself is future work, not part of this feature.
