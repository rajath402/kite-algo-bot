# kite-algo-bot — Project Overview

This file is a single-page reference: what this project is and why it's built this way, what software you need to run and test it on your own machine, and the plan for eventually going live with real money.

## 1. What this is

A standalone Python application that logs into your own Zerodha account via the Kite Connect API, watches the market live, and decides when to buy/sell intraday — entirely with rule-based/indicator strategies, **no LLM calls in the trading path itself**. It supports multiple switchable strategies, a runtime-configurable instrument (stocks/options/futures), starts in paper-trading mode with live P&L, and only places real orders once explicitly switched to live mode. Optionally (opt-in, off by default) it can instead auto-select and trade a small rotating basket of instruments from a curated watchlist, holding several positions concurrently — see §7. Two more opt-in modules extend this to **Futures** and **Index Options** on a fixed set of 4 index derivatives, each with its own strategy set and dashboard tab — see §8.

Separately, an opt-in **AI Continuous Learning** module (§9) studies completed trades and produces reviewable improvement suggestions using a free-tier LLM — this is the one place an AI model is involved at all, and it is explicitly advisory-only: it never modifies strategies, code, or trades. Every suggestion is a human-in-the-loop hand-off (a Claude Code prompt a developer reviews, edits, and pastes in themselves).

Because real money and SEBI regulation are eventually involved, the whole project treats safety and staged rollout as first-class: paper mode by default, a risk gate with a daily-loss circuit breaker, idempotent order placement, and — critically — going live is not a flag you flip on day one. It's gated on real paper-trading history.

### Key design decisions

- **Single Python process, asyncio-based** — market data ingestion, indicator computation, strategy decisions, risk gating, and order execution all run as one process with internally modular pieces, not separate services. Simpler to run and reason about at this scale.
- **Paper trading is the default and the safety net** — simulated fills from live tick prices, with a realistic cost model (brokerage, STT, exchange/GST/SEBI charges, slippage) so the paper P&L is a trustworthy preview of live performance, not an optimistic raw price delta.
- **Built-in strategies, each a pure function of market state → a signal**, so they're fully unit-testable without a live connection. Equity currently runs 5: EMA Crossover (9/21), Opening Range Breakout (ORB), Supertrend, Momentum Breakout, and Equity Trend Following. RSI+VWAP, Bollinger Breakout, and VWAP Pullback are implemented but deliberately unregistered for equity — real trade data (573 closed trades) showed all three losing money even before transaction costs; their code lives untouched in `app/strategy/`, just not in `app/strategy/registry.py::AVAILABLE_STRATEGIES`. Futures and Options each have their own separate strategy sets (§8). None are guaranteed profitable — they're transparent, backtestable starting points.
- **A position belongs to whichever strategy opened it for its entire life.** Switching the "active" strategy only changes which strategy is consulted for brand-new entries — an open position keeps being managed by whatever opened it. When multiple strategies are simultaneously eligible for a new entry (auto-selection, Futures, Options) and more than one fires on the same bar, only the highest-priority one actually opens — a real bug found and fixed (previously each one independently opened its own position on the same symbol).
- **Position sizing has two modes.** By default, quantity is capped by a flat `max_capital_per_trade` rupee amount — but every strategy requests a small, hardcoded default quantity (1 for equity), which is almost always the binding constraint, not the capital cap. Opt-in **risk-per-trade sizing** (`risk_per_trade_pct`, a fraction of allocated capital) sizes instead off the stop-loss distance, and deliberately bypasses both the strategy's own tiny request and the flat per-trade cap — this was also a real bug found and fixed: risk-based sizing used to only ever shrink the flat-cap-derived quantity, never grow past it, making it a no-op for any strategy with a small default quantity (i.e., all of them).
- **Adaptive strategy selection is opt-in and ships inert.** It can run every strategy in shadow/paper mode and auto-promote the best-scoring one once a day, but only once a strategy has ≥20 distinct trading days AND ≥50 trades in a rolling 90-day window. With zero real trading days so far, this layer does nothing regardless of whether it's toggled on — that's deliberate.
- **Multi-instrument auto-selection is opt-in and mirrors that same pattern** (§7): off by default, a curated watchlist rather than the full NSE universe, and a periodic screen (liquidity + volatility filter, then any of the 5 strategies for an entry signal) rather than one-shot configuration.
- **The Risk Gate is the only path from a signal to an order**, checking in order: circuit-breaker-tripped → reconciliation-halted → position-sizing cap → max-open-positions → total-capital-allocated → rate limiter (SEBI's 10 orders/sec retail ceiling). Exactly one `RiskGate` (and its rate limiter) is shared across every concurrently-traded instrument, never one per instrument — otherwise N instruments could each independently burst 10 orders/sec, blowing past the SEBI ceiling in aggregate.
- **The daily-loss circuit breaker is portfolio-wide, not per-instrument.** It aggregates every open position's P&L across the whole account (marking each to its own latest known price) before deciding whether to trip, and squares off every open position across every instrument at once when it does — a single instrument's loss can't hide inside an otherwise-healthy portfolio, and a trip can't leave other instruments' positions open.
- **Order placement is idempotent** — a PENDING intent row (UUID, also sent as Kite's order `tag`) is written before any real order call, so an ambiguous failure is resolved by querying the broker for that tag rather than ever blind-retrying.
- **The broker is ground truth, never the local database.** On startup and periodically while running, local state is reconciled against `kite.positions()`/`kite.orders()`; any disagreement halts new entries and alerts, fail-safe rather than fail-open.
- **One misbehaving symbol/strategy can never silently zero out an entire screening cycle.** A real bug found and fixed: equity auto-selection's per-symbol strategy evaluation had no exception isolation — one strategy raising on one symbol's real (non-test) candle shape propagated all the way up and discarded that whole cycle's promote/demote decision for every other symbol too, with only a Python logger line to show for it. Every per-symbol/per-strategy step is now individually isolated, and a fully unexpected failure also writes an `EventLog` row (`SELECTION_CYCLE_FAILED`) so it's diagnosable from the dashboard, not just a terminal.
- **The AI Learning connector is vendor-agnostic by construction.** A plain `AIProvider` interface with an OpenAI-chat-completions-shaped implementation (covers OpenRouter, Groq, and — at zero extra code — a locally-run Ollama) plus a structurally different Gemini implementation, so "any free model" is a config/key change, not a code change. The connector tries providers in priority order and only fails a run if every configured provider does.

## 2. Architecture at a glance

```
app/
├── main.py              FastAPI app + lifespan (starts the scheduler(s) and the production runner)
├── runner.py             Production wiring: builds an EnginePool (one TradingEngine per instrument,
│                         sharing one MarketDataIngestor and one RiskGate) from RuntimeConfig, feeds
│                         live ticks in, survives crashes (connectivity vs internal failure
│                         classification), runs periodic broker reconciliation + instrument selection
├── engine.py             TradingEngine — ties ingestion, strategies, Risk Gate, and Order Executor
│                         together for one instrument (equity or futures), one bar-close decision
│                         pass at a time. Only the active strategy opens new entries UNLESS auto-
│                         selection (§7)/Futures is on, in which case any of its strategies may open
│                         one — but only the highest-priority one that fires wins a given bar
├── options_engine.py     OptionsTradingEngine — the Options module's own engine (not a TradingEngine
│                         subclass: its signal instrument, the underlying's future, and its execution
│                         instrument, whichever CE/PE a signal resolves to, are different instruments)
├── config.py             Deploy-time settings (.env) — API keys, DB path, seed values. AI Learning
│                         provider keys are NOT here — see app/learning/secrets.py
├── broker/               kite_client.py (shared KiteConnect client + resolve_instrument_token),
│                         auth.py (manual + the daily-login contract), headless_login.py (Playwright
│                         + pyotp automation), rate_limit.py (Kite API pacing)
├── ingestion/            candles.py (tick → OHLCV aggregation), ticker.py (KiteTicker wrapper, with
│                         dynamic subscribe()/unsubscribe() for a changing instrument set),
│                         kite_history.py (shared kite.historical_data() fetching)
├── strategy/             base.py (Strategy interface), indicators.py, registry.py (3 registries —
│                         equity/futures/options each get their own strategy set), evaluate.py
│                         (shared indicator→snapshot→signal evaluation, reused by the live engine,
│                         the selection screener's candidate probe, and backtesting), stop_loss.py/
│                         trailing_stop.py (shared trailing-stop kinds), market_filter.py
├── execution/            risk_manager.py (Risk Gate — flat capital-cap or risk-per-trade sizing),
│                         order_executor.py (idempotent order writer — the single Trade Recorder
│                         choke point every close path flows through), reconciliation.py
│                         (broker-vs-local mismatch detection + halt), circuit_breaker.py
│                         (portfolio-wide daily-loss check + square-off), holding_period_exit.py,
│                         stale_loss_exit.py (per-position forced-exit rules)
├── adaptive/             shadow.py, scoring.py, selector.py, scheduler.py — the opt-in auto-
│                         strategy-selection layer
├── selection/            screener.py + selector.py (equity watchlist screening/ranking/promotion),
│                         futures_selector.py/options_selector.py (fixed 4-index enable/disable +
│                         contract rollover, no ranking), contracts.py (shared futures/options
│                         contract resolution), default_watchlist.py (Nifty50-style convenience seed)
├── instruments/          profile.py — per-InstrumentMode defaults (holding cap, risk-per-trade, tick size)
├── analytics/            options_greeks.py — local Black-Scholes IV/Greeks (Kite provides none)
├── learning/             The opt-in AI Continuous Learning module (§9) — trade_export.py,
│                         portfolio_snapshot.py, providers/ (AIProvider implementations), connector.py,
│                         prompting.py, response_parser.py, pipeline.py, secrets.py (encrypted API
│                         keys), scheduling.py — a one-way dependency (engine → recorder), never the
│                         other way around
├── scheduling/           scheduler.py (daily login + auto-square-off + learning-analysis cron jobs),
│                         squareoff.py
├── alerts/telegram.py    One-way Telegram notifications (trade entries/exits, circuit breaker,
│                         auth/reconciliation failures) — never raises, alerting is a side channel
├── persistence/          models.py (SQLModel tables — WatchlistInstrument/ActiveInstrument for
│                         auto-selection, FuturesIndexWatchlist/OptionsIndexWatchlist,
│                         AnalysisRun/Recommendation/LearningCredentials for the Learning module),
│                         db.py (SQLite/WAL engine + seeding + the ALTER-TABLE migration stopgap)
└── dashboard/            api.py (REST + WebSocket — /api/watchlist*, /api/futures*, /api/options*,
                          /api/selection/status, /api/learning/*), templates/dashboard.html (tabbed
                          UI — Overview/Positions/Watchlist/Futures/Options/Strategy & Config/
                          Risk & Safety/Learning/Kite Login — server-rendered, vanilla JS, no
                          separate frontend build)
paper_trading/            simulator.py (fills + MAE/MFE tracking), cost_model.py — realistic simulated
                          fills and charges, per instrument mode
backtesting/              cli.py, runner.py, replay.py, data_sources.py — offline strategy replay
tests/                    pytest suite, one file per module, SDK boundary mocked (below)
```

## 3. Current status

| Phase | What it covers | Status |
|---|---|---|
| 0 | Scaffold, config, manual Kite auth, persistence models | ✅ Done |
| 1–2 | Market data ingestion, equity strategies, Risk Gate, Order Executor, dashboard, cost model, Telegram alerts | ✅ Done |
| 3 | Adaptive strategy selection (shadow mode, scoring, daily selector) — ships inert until real trade history exists | ✅ Done |
| 7 | Production runner (the piece that actually starts the engine/ticker), daily headless login, startup + periodic broker reconciliation, auto square-off | ✅ Done |
| — | Multi-instrument auto-selection: curated watchlist, liquidity/volatility screening, concurrent positions via a shared-RiskGate EnginePool, portfolio-wide circuit breaker (see §7) | ✅ Done |
| — | Futures & Index Options modules: fixed 4-index enable/disable, contract rollover, own strategy sets, isolated risk pools (see §8) | ✅ Done |
| — | Trade Recorder: entry/exit reason, entry indicator snapshot, MAE/MFE, broker latency, risk-gate rejection logging — all additive to `Position`/`OrderIntent`/`EventLog` | ✅ Done |
| — | AI Continuous Learning module: CSV export, vendor-agnostic free-LLM connector, daily/on-demand analysis, reviewable recommendations with prompt-edit history (see §9) | ✅ Done |
| — | Risk-per-trade position sizing, and the fix that made it actually able to size past a strategy's own tiny default quantity | ✅ Done |
| — | Positions/Watchlist segregated by asset class (Equity/Futures/Options) in the dashboard, plus estimated close-cost/net-P&L columns on open positions | ✅ Done |
| 4 | Go live with a small capital cap | ⏳ Not started — see §5 below |

Nothing has been deployed anywhere yet — everything so far has been built and tested against a mocked Kite Connect SDK. The bot has **zero real trading days** of history. One live-adjacent caveat found while building risk-based sizing: capital-headroom accounting currently treats a futures position's cost as its full notional value, not the margin actually required — a real fix needs margin/SPAN-aware capital accounting, tracked as future work, not yet done.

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
  As of this writing: 604 tests, all passing — including dedicated coverage for the multi-instrument work (§7): the shared-rate-limiter regression, the portfolio-wide circuit breaker aggregating across instruments, watchlist screener/selector logic, dynamic ticker subscribe/unsubscribe, and the watchlist dashboard endpoints; the Futures/Options modules (§8); a deliberately-broken fake strategy proving one bad symbol can't discard a whole selection cycle; two strategies agreeing on the same bar resulting in exactly one position, not two; risk-per-trade sizing actually growing past a strategy's own request; and the AI Learning module (§9) end to end with every provider mocked, so tests never make real network calls.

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
- You curate a **watchlist** (`WatchlistInstrument` table) from the dashboard's Watchlist tab — add symbols manually, or one-click-populate a Nifty50-style starter list (`app/selection/default_watchlist.py`, a convenience seed, not a maintained index feed). The bot never considers a stock outside this list. **Disable** on an already-active symbol now actually stops trading it (force-demotes within one screening cycle, closing any open position) — it used to only exclude it from *future* promotion, leaving an already-active-and-disabled symbol trading indefinitely.
- On a periodic cycle (`screening_interval_seconds`, default 120s, dashboard-editable with no restart) `app/selection/selector.py::evaluate_watchlist()` runs:
  1. **Re-rank pass** — every currently-active instrument is re-screened exactly like a fresh candidate (no incumbency protection): disabled → demoted immediately; fails the liquidity/volatility filter → demoted; otherwise thrown into the same ranked pool as fresh candidates below.
  2. **Promotion pass** — for each enabled, not-yet-active watchlist symbol: resolve its instrument token (cached after the first lookup), run the liquidity (avg daily volume) + volatility (ATR%) filter (`app/selection/screener.py`, pure functions, no DB/Kite), and if it passes, check all strategies for an entry signal using the same evaluation path (`app/strategy/evaluate.py`) the live engine itself uses — so the screening probe can never drift from real bar-close behavior.
  3. **Ranking** — active holdings and fresh candidates compete on equal footing: more strategies agreeing first (conviction), then INR turnover, then ATR% as a tiebreak. The top `max_concurrent_instruments` (default 4) win a slot; anyone else — including an already-active instrument — is demoted/outranked. There's no incumbency bonus, by design: a marginally-better-ranked new candidate can close out an already-open position.
  4. **Per-symbol/per-strategy isolation** — a strategy raising an exception on one symbol's real candle data (or any other unexpected per-symbol failure) is caught, logged, and treated as "didn't fire"/"skip this symbol" — it can never again discard the whole cycle's decision for every other symbol too (a real bug found and fixed: this used to propagate all the way up and silently zero out promotions for hours).
- Promoted/demoted instruments are tracked in `ActiveInstrument`, and `app/runner.py`'s `EnginePool` applies the decision: builds/tears down a `TradingEngine` per instrument, subscribes/unsubscribes it on the one shared `MarketDataIngestor` (`app/ingestion/ticker.py`'s `subscribe()`/`unsubscribe()`), and — since a promotion already has fresh historical candles in hand — runs one `on_bar_close()` immediately rather than waiting for the next live tick. The dashboard's "Close all & re-evaluate" nudges this cycle (and Futures'/Options', §8) to run immediately instead of waiting out the rest of the interval.
- **Restart recovery is broker-anchored, not DB-anchored:** on startup, the pool seeds itself from `ActiveInstrument` **union** any instrument with an `OPEN` `Position` row — an open position (which reconciliation keeps honest against the broker) can never be silently dropped just because its `ActiveInstrument` breadcrumb is missing.
- **One `RiskGate` (and its SEBI-rate-limit token bucket) is shared across every engine in the pool**, not one per instrument — this was a genuine bug caught and fixed while building this: naively giving each per-instrument `TradingEngine` its own default `RiskGate` would let N instruments each burst 10 orders/sec independently, blowing past the retail ceiling in aggregate.
- **The daily-loss circuit breaker (`app/execution/circuit_breaker.py`) is portfolio-wide**, not per-engine — another real gap this closed: the original single-instrument design only ever looked at one instrument's unrealized P&L, so two positions each losing less than the daily limit individually — but more than it combined — would never have tripped it. It now marks every open position (any instrument) to its own latest known price, sums realized + unrealized across the whole account, and on trip squares off everything at once.

**Explicitly out of scope (v1):** `backtesting/` has no multi-instrument replay/selection support — it still replays one strategy against one symbol at a time. Extending it to backtest the watchlist-screening behavior itself is future work, not part of this feature.

## 8. Futures & Index Options modules

Two more opt-in modules (`RuntimeConfig.futures_enabled`/`options_enabled`, each off by default), each with its own dashboard tab. Deliberately much simpler than equity auto-selection (§7): the tradeable universe is a **fixed list of 4 index derivatives** (NIFTY/BANKNIFTY/FINNIFTY/MIDCPNIFTY) — enable/disable per index, no adding/removing, no liquidity/volatility screening, no ranking among alternatives. Extending either to a screened universe of individual NSE stock F&O contracts ("top movers," mirroring equity's own screener) is real future work, not yet started.

- **Futures** (`app/selection/futures_selector.py`): for each enabled index, resolves and keeps exactly one `TradingEngine` running on its current-month NFO contract (`app/selection/contracts.py::resolve_futures_contract`), rolling automatically as expiry approaches (`futures_rollover_days_before_expiry`). Its own 5 strategies (ORB, VWAP Pullback, Supertrend Trend, EMA Alignment, Momentum Breakout) compete to open positions on it exactly like legacy single-instrument mode. Disabling an index (or a contract roll) closes any open position first, vetoing the swap if the close doesn't go through — an unclosable live position keeps its engine watching it rather than being orphaned.
- **Index Options** (`app/selection/options_selector.py`, `app/options_engine.py`): long-option-buying only, never writes/sells. Each enabled index's signal instrument is the underlying's own futures contract (resolved the same way as the Futures module); its 4 strategies (ORB, VWAP Pullback, Volatility Expansion, Trend Following) analyze *that* contract's candles. A bullish signal buys an ATM/ITM/OTM/delta-targeted CE, a bearish one buys a PE — `app/analytics/options_greeks.py` computes IV/Greeks locally via Black-Scholes at entry (Kite provides neither directly).
- **Both share the equity engine's fixes**: the single-winner-per-bar rule (§1) applies identically — `OptionsTradingEngine.on_bar_close()` got the same fix as `TradingEngine`'s, since multiple strategies agreeing on the same bar would otherwise each buy their own (likely identical) option contract. Both can be given an **isolated capital pool + risk-per-trade sizing** instead of sharing equity's pool (`futures_max_capital_allocated`/`options_max_capital_allocated`, Advanced section on each tab) — doing this for Futures specifically matters in practice, since the flat `max_capital_per_trade` rupee cap (sized for equity share prices) otherwise rejects essentially every index-futures-level trade outright; risk-per-trade sizing bypasses that flat cap entirely once configured (see the sizing-bug note in §1). Both also get their own `request_immediate_futures_cycle()`/`request_immediate_options_cycle()` nudge, so "Close all & re-evaluate" (Positions tab) re-checks all three modules, not just equity.
- **Known gap, not yet fixed**: capital-headroom accounting values a position at its full notional (`entry_price × quantity`), which is correct for equity (no leverage) but not for futures (margin-traded) — a realistically-sized isolated pool can still fail the headroom check even when risk-per-trade sizing itself would allow a real lot. Worked around today by sizing the isolated pool to a notional-equivalent amount rather than a realistic margin amount; a proper fix needs real margin/SPAN rates per instrument.

## 9. AI Continuous Learning module

An opt-in, deliberately **non-authoritative** subsystem (`app/learning/`, its own Learning dashboard tab) that studies completed trades and produces reviewable improvement suggestions. It never modifies strategies, code, or trades — every recommendation is a human-in-the-loop hand-off to a developer, who reviews/edits/approves it and pastes the resulting prompt into a separate Claude Code session themselves.

**Data flow:**
1. **Trade Recorder** (additive fields on the existing `Position`/`OrderIntent` tables, populated at the single choke point every close path already flows through — `app/execution/order_executor.py::close_position()`): `entry_reason`/`exit_reason` (the strategy's own `Signal.reason`), `entry_context` (a flattened snapshot of whatever indicators the firing strategy already computed — no new indicator pipeline), `mae`/`mfe` (running worst/best unrealized excursion, updated at the two existing per-bar `last_price` update points, reusing `PaperTradingSimulator.mark_to_market()`), and `broker_latency_ms` on `OrderIntent`. Risk-gate rejections are logged to the existing `EventLog` table (`SIGNAL_REJECTED`) rather than silently discarded.
2. **Export** (`app/learning/trade_export.py`): one CSV row per closed position, plus a portfolio/risk JSON snapshot (`portfolio_snapshot.py` — open positions, capital utilization, strategy rankings, a coarse market-regime label, order-book stats, recent risk-gate rejections) — all built by querying existing tables, no duplicate data capture.
3. **AI Connector** (`app/learning/providers/`, `connector.py`): a vendor-agnostic `AIProvider` interface — an OpenAI-chat-completions-shaped implementation covers OpenRouter and Groq (and, at zero extra code, a locally-run Ollama), plus a structurally different Gemini implementation. The connector tries configured providers in priority order with retry-then-fallback, so "any free model" is a config change, not a code change.
4. **Pipeline** (`pipeline.py`, `scheduling.py`): runs once a day (dedup'd so a restart never double-runs) or on demand via the dashboard's "Run AI analysis now." The model's response is parsed defensively (`response_parser.py`) — malformed output is preserved under `category="unparsed"` rather than dropped.
5. **Recommendation store**: two SQLModel tables, `AnalysisRun` (execution history) and `Recommendation` (summary, priority, confidence, affected modules, the raw JSON, and a Claude-ready Markdown prompt) — rows are only ever inserted or status/prompt-updated, never deleted, so the history is permanent. The prompt is editable from the dashboard with full revision history (`prompt_revisions`).
6. **Credentials**: provider API keys are set from the dashboard (Strategy & Config tab), not `.env` — encrypted at rest (`app/learning/secrets.py`, the same Fernet-keyed-by-`SECRET_ENCRYPTION_KEY` scheme already used for the Kite access token) in their own `LearningCredentials` table, kept separate from `RuntimeConfig` specifically so a key is never serialized into the generic `/api/config`/`/api/status` responses the dashboard already polls every few seconds. The dashboard only ever shows a configured/not-configured badge per provider, never the key itself.

**Explicitly out of scope (v1):** any custom-trained ML model, automated walk-forward/Monte Carlo validation, strategy versioning or automated deployment of a recommendation, and SHAP/feature-importance dashboards — none of these have anything to attach to until a recommendation becomes an automated code change, which is explicitly not this module's job.
