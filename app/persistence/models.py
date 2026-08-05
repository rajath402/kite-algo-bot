"""Durable state. Every order/position/config change is written here as it
happens, so the DB doubles as an audit trail — but per the plan, the broker
(kite.positions()/kite.orders()) is always treated as ground truth on
restart, never this DB blindly.
"""

from datetime import datetime
from typing import Optional

from sqlmodel import Field, SQLModel

from app.config import InstrumentMode, TradingMode


class RuntimeConfig(SQLModel, table=True):
    """Singleton row (id=1) holding everything the dashboard can change live."""

    id: int = Field(default=1, primary_key=True)

    trading_mode: TradingMode = Field(default=TradingMode.PAPER)
    instrument_mode: InstrumentMode = Field(default=InstrumentMode.EQUITY_INTRADAY)
    active_strategy: str = Field(default="ema_crossover")
    adaptive_mode: bool = Field(default=False)

    # What to trade for the current instrument_mode. For equity this is a
    # plain stock symbol; for index_options/futures this is the exact Kite
    # tradingsymbol (e.g. "NIFTY25JUL24800CE") — the bot does not auto-select
    # a strike/expiry, you specify the exact contract. Changing these takes
    # effect the next time the engine (re)starts, since the running
    # KiteTicker subscription is fixed at startup, not re-read live.
    tradingsymbol: str = Field(default="RELIANCE")
    exchange: str = Field(default="NSE")
    lot_size: int = Field(default=1)  # >1 for futures/options — see NSE's published lot sizes

    max_capital_allocated: float = Field(default=50_000)
    max_capital_per_trade: float = Field(default=10_000)
    max_concurrent_positions: int = Field(default=2)
    daily_loss_limit: float = Field(default=1_000)

    # Opt-in risk-based sizing for equity/legacy single-instrument trades
    # (see app/execution/risk_manager.py::RiskGate.evaluate's risk_per_trade_pct
    # param) — sizes so a stop-loss hit loses at most this fraction of
    # max_capital_allocated, instead of the flat max_capital_per_trade cap
    # (which a strategy's own small default_quantity request almost always
    # satisfies first, making the capital cap a no-op in practice). None
    # (the default) reproduces today's capital-cap-only sizing exactly. Same
    # per-mode-override convention as futures_risk_per_trade_pct/
    # options_risk_per_trade_pct below, just for the shared/equity pool
    # rather than an isolated one.
    risk_per_trade_pct: Optional[float] = Field(default=None)

    circuit_breaker_tripped: bool = Field(default=False)
    circuit_breaker_tripped_on: Optional[str] = Field(default=None)  # date str, reset daily

    # Set when an automated system (startup/periodic broker reconciliation, or
    # the production runner giving up after repeated internal crashes) stops
    # trusting itself enough to open new positions. Unlike circuit_breaker_tripped,
    # this does NOT auto-reset on a new trading day — it signals a trust problem
    # that needs a human look, cleared only via an explicit dashboard action.
    reconciliation_halted: bool = Field(default=False)

    # The engine's candle timeframe. Restart-required to take effect, same
    # category as tradingsymbol/exchange/lot_size below — the live KiteTicker
    # subscription and TradingEngine are both fixed at process startup.
    bar_timeframe_minutes: int = Field(default=5)

    # Auto-selection: when enabled, the bot ignores tradingsymbol/exchange
    # above and instead screens WatchlistInstrument rows, holding positions in
    # up to max_concurrent_instruments of them at once (see app/selection/).
    # Off by default — legacy single-instrument behavior is unchanged unless
    # explicitly opted into from the dashboard.
    auto_select_enabled: bool = Field(default=False)
    max_concurrent_instruments: int = Field(default=4)
    screening_interval_seconds: int = Field(default=120)
    watchlist_min_avg_volume: float = Field(default=500_000)
    watchlist_min_atr_pct: float = Field(default=1.0)
    watchlist_liquidity_lookback_days: int = Field(default=20)
    watchlist_atr_period: int = Field(default=14)

    # Per-position risk rule, independent of any strategy's own stop-loss:
    # a position continuously underwater for stale_loss_minutes without
    # hitting its stop-loss gets force-closed (see app/execution/stale_loss_exit.py).
    stale_loss_exit_enabled: bool = Field(default=True)
    stale_loss_minutes: int = Field(default=5)

    # Index Futures module (see app/selection/futures_selector.py): unlike
    # equity auto-selection, there's no ranking/rotation among alternatives
    # — the user explicitly enables which indices to trade via
    # FuturesIndexWatchlist rows, and this just keeps each one on the
    # correct current-month contract as expiries roll over. Off by default,
    # same convention as auto_select_enabled.
    futures_enabled: bool = Field(default=False)
    futures_rollover_days_before_expiry: int = Field(default=2)

    # Index Options module (see app/selection/options_selector.py and
    # app/options_engine.py): long-option-buying only. strike_selection/
    # strike_offset pick the strike by distance from ATM (no Greeks — Kite
    # doesn't provide delta/IV at all); rollover_days_before_expiry governs
    # the underlying SIGNAL futures contract's own rollover, same rule as
    # the Futures module's own.
    options_enabled: bool = Field(default=False)
    options_strike_selection: str = Field(default="ATM")  # "ATM" | "ITM" | "OTM"
    options_strike_offset: int = Field(default=0)
    options_expiry_preference: str = Field(default="weekly")  # "weekly" | "monthly"
    options_rollover_days_before_expiry: int = Field(default=2)
    # Only consulted when options_strike_selection == "DELTA" (see
    # app/selection/contracts.py::resolve_option_contract) -- the |delta|
    # a strike's own quoted premium should be closest to.
    options_target_delta: float = Field(default=0.4)

    # Per-instrument-mode risk pool overrides (see
    # app/engine.py::risk_pool_scope/_to_risk_limits). None (the default)
    # means "no isolation for this mode" — it competes for the single
    # shared max_capital_allocated/max_concurrent_positions pool above,
    # exactly today's behavior. Setting either field for a mode gives it
    # its own isolated pool instead, so e.g. a runaway Options module can
    # never crowd out equity's or Futures' own capital/slot budget. No
    # equity_* variant exists since equity is already the un-prefixed
    # default pool.
    futures_max_capital_allocated: Optional[float] = Field(default=None)
    futures_max_concurrent_positions: Optional[int] = Field(default=None)
    options_max_capital_allocated: Optional[float] = Field(default=None)
    options_max_concurrent_positions: Optional[int] = Field(default=None)

    # Per-instrument-mode holding-period cap (see
    # app/execution/holding_period_exit.py): a position open longer than
    # this, regardless of P&L, gets force-closed. None means "no override —
    # fall back to InstrumentProfile.default_max_holding_minutes" (itself
    # None/unlimited for equity and futures, 180 for options, since theta
    # decay makes a long option-buying hold a losing habit even without a
    # stop-loss or stale-loss trigger firing). No equity_* field, same
    # convention as the risk-pool overrides above.
    futures_max_holding_minutes: Optional[int] = Field(default=None)
    options_max_holding_minutes: Optional[int] = Field(default=None)

    # Per-instrument-mode risk-based (stop-distance) position sizing (see
    # app/execution/risk_manager.py::RiskGate.evaluate's risk_per_trade_pct
    # param). None means "no override — fall back to
    # InstrumentProfile.default_risk_per_trade_pct" (None for every mode
    # today, i.e. capital-cap-only sizing, exactly current behavior, until
    # one of these is explicitly set). No equity_* field, same convention
    # as every other per-mode override above.
    futures_risk_per_trade_pct: Optional[float] = Field(default=None)
    options_risk_per_trade_pct: Optional[float] = Field(default=None)

    updated_at: datetime = Field(default_factory=datetime.utcnow)


class OrderIntent(SQLModel, table=True):
    """Written BEFORE any call to Kite's place_order — the idempotency anchor.

    The id doubles as Kite's order `tag`, so an ambiguous failure can always be
    resolved by querying kite.orders() for this tag before ever retrying.
    """

    id: str = Field(primary_key=True)  # uuid4 hex, also sent as Kite order tag
    created_at: datetime = Field(default_factory=datetime.utcnow)

    strategy_name: str
    instrument_mode: InstrumentMode
    tradingsymbol: str
    exchange: str
    transaction_type: str  # BUY | SELL
    quantity: int
    order_type: str  # MARKET | LIMIT | SL | SL-M
    product: str  # MIS | NRML | CNC
    price: Optional[float] = Field(default=None)
    trigger_price: Optional[float] = Field(default=None)

    mode: TradingMode
    status: str = Field(default="PENDING")  # PENDING | CONFIRMED | FAILED | UNKNOWN
    kite_order_id: Optional[str] = Field(default=None)
    last_checked_at: Optional[datetime] = Field(default=None)
    raw_request: Optional[str] = Field(default=None)  # JSON text
    raw_response: Optional[str] = Field(default=None)  # JSON text

    # Wall-clock time spent inside the actual Kite API call for this intent
    # (place_order or the equivalent), for the learning subsystem's "broker
    # latency" reporting (see app/learning/portfolio_snapshot.py). None
    # whenever the call never reached Kite (e.g. rejected before submission).
    broker_latency_ms: Optional[float] = Field(default=None)


class Order(SQLModel, table=True):
    """Local mirror of a confirmed broker order, for audit/reporting."""

    id: Optional[int] = Field(default=None, primary_key=True)
    intent_id: str = Field(foreign_key="orderintent.id")
    kite_order_id: Optional[str] = Field(default=None, index=True)

    tradingsymbol: str
    exchange: str
    transaction_type: str
    quantity: int
    price: Optional[float] = Field(default=None)
    status: str
    mode: TradingMode

    order_timestamp: datetime = Field(default_factory=datetime.utcnow)
    raw_payload: Optional[str] = Field(default=None)  # JSON text


class Position(SQLModel, table=True):
    """A position's entire life is owned by whichever strategy opened it."""

    id: Optional[int] = Field(default=None, primary_key=True)
    opening_intent_id: str = Field(foreign_key="orderintent.id")

    strategy_name: str
    instrument_mode: InstrumentMode
    tradingsymbol: str
    exchange: str
    direction: str  # LONG | SHORT
    quantity: int
    mode: TradingMode

    entry_price: float
    entry_time: datetime = Field(default_factory=datetime.utcnow)
    stop_loss: Optional[float] = Field(default=None)
    target: Optional[float] = Field(default=None)
    last_price: Optional[float] = Field(default=None)  # updated by the engine each bar close, for mark-to-market

    exit_price: Optional[float] = Field(default=None)
    exit_time: Optional[datetime] = Field(default=None)
    status: str = Field(default="OPEN")  # OPEN | CLOSED

    # When unrealized P&L first went negative, continuously — reset to None
    # the moment it's non-negative again. See app/execution/stale_loss_exit.py,
    # which force-closes a position once (as_of - loss_since) crosses
    # RuntimeConfig.stale_loss_minutes.
    loss_since: Optional[datetime] = Field(default=None)

    # Set only by the Options module (app/options_engine.py): the futures
    # contract whose candles generated the signal that opened this
    # position. Every other position's own `tradingsymbol` already IS its
    # signal instrument (equity, futures — one engine, one instrument), so
    # this stays None for them. Needed because an options position's own
    # tradingsymbol is the CE/PE contract actually bought, not the
    # underlying analyzed for the signal — OptionsTradingEngine looks up
    # "do I already have an open position" by this field, not tradingsymbol.
    underlying_tradingsymbol: Optional[str] = Field(default=None)

    # Set only by the Options module (app/options_engine.py), computed at
    # entry via app/analytics/options_greeks.py (Kite provides no
    # Greeks/IV directly). None for equity/futures positions, same
    # convention as underlying_tradingsymbol above.
    entry_iv: Optional[float] = Field(default=None)
    entry_delta: Optional[float] = Field(default=None)
    entry_gamma: Optional[float] = Field(default=None)
    entry_theta: Optional[float] = Field(default=None)
    entry_vega: Optional[float] = Field(default=None)

    gross_pnl: Optional[float] = Field(default=None)
    costs: Optional[float] = Field(default=None)  # brokerage + STT + exchange/GST/SEBI + slippage
    net_pnl: Optional[float] = Field(default=None)

    # Trade Recorder fields for the AI learning subsystem (app/learning/) —
    # never read by the trading engine itself, purely for export/analysis.
    entry_reason: Optional[str] = Field(default=None)  # the Signal.reason that opened this position
    exit_reason: Optional[str] = Field(default=None)  # the Signal.reason, or forced-close cause, that closed it
    mae: Optional[float] = Field(default=None)  # Maximum Adverse Excursion — most negative unrealized P&L seen
    mfe: Optional[float] = Field(default=None)  # Maximum Favorable Excursion — most positive unrealized P&L seen
    entry_context: Optional[str] = Field(default=None)  # JSON text: {indicator_name: value} snapshot at entry


class ShadowPosition(SQLModel, table=True):
    """A non-active strategy's simulated position, tracked purely for
    scoring (see app/adaptive/). Deliberately has NO foreign key to
    OrderIntent and no relationship to Position — it must never be
    joinable/confusable with real trades in /api/positions or /api/pnl.
    """

    id: Optional[int] = Field(default=None, primary_key=True)

    strategy_name: str = Field(index=True)
    instrument_mode: InstrumentMode
    tradingsymbol: str
    exchange: str
    direction: str  # LONG | SHORT
    quantity: int

    entry_price: float
    entry_time: datetime = Field(default_factory=datetime.utcnow)
    stop_loss: Optional[float] = Field(default=None)
    target: Optional[float] = Field(default=None)

    exit_price: Optional[float] = Field(default=None)
    exit_time: Optional[datetime] = Field(default=None)
    status: str = Field(default="OPEN")  # OPEN | CLOSED

    gross_pnl: Optional[float] = Field(default=None)
    costs: Optional[float] = Field(default=None)
    net_pnl: Optional[float] = Field(default=None)


class WatchlistInstrument(SQLModel, table=True):
    """A candidate the auto-selection layer (app/selection/) is allowed to
    consider promoting into an actively-traded instrument. Purely a curated
    list the user manages from the dashboard — never the full NSE universe.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    tradingsymbol: str = Field(index=True, unique=True)
    exchange: str = Field(default="NSE")
    instrument_token: Optional[int] = Field(default=None)  # resolved lazily on first screen, then cached
    enabled: bool = Field(default=True)
    added_at: datetime = Field(default_factory=datetime.utcnow)
    source: str = Field(default="manual")  # "manual" | "default_populate" — display only
    notes: Optional[str] = Field(default=None)

    # Last screening result — doubles as both the dashboard's "why was this
    # stock (not) selected" explain data AND the cache that lets the
    # selector skip a redundant kite.historical_data() call when a symbol
    # has already been screened today (see app/selection/selector.py).
    last_screened_at: Optional[datetime] = Field(default=None)
    last_avg_volume: Optional[float] = Field(default=None)
    last_atr_pct: Optional[float] = Field(default=None)
    last_decision: Optional[str] = Field(default=None)  # e.g. "failed_liquidity", "promoted", "active"
    last_decision_detail: Optional[str] = Field(default=None)  # human-readable explanation


class ActiveInstrument(SQLModel, table=True):
    """Durable breadcrumb of the currently-promoted instrument set, so a
    process restart can rebuild the engine pool without waiting a full
    screening cycle. NEVER trusted alone on restart — always unioned with
    any instrument_token that has an OPEN Position (see app/runner.py),
    since Position (reconciled against the broker) is ground truth.
    """

    instrument_token: int = Field(primary_key=True)
    tradingsymbol: str
    exchange: str
    promoted_at: datetime = Field(default_factory=datetime.utcnow)
    promoted_by_strategy: str
    last_screened_at: Optional[datetime] = Field(default=None)
    last_avg_volume: Optional[float] = Field(default=None)
    last_atr_pct: Optional[float] = Field(default=None)

    # Current standing in the 2-minutely re-rank against the rest of the
    # watchlist — see app/selection/selector.py. Mirrors WatchlistInstrument's
    # explain fields so the dashboard can show why an active instrument is
    # still holding its slot (or was almost outranked) without cross-referencing logs.
    last_decision: Optional[str] = Field(default=None)
    last_decision_detail: Optional[str] = Field(default=None)


class FuturesIndexWatchlist(SQLModel, table=True):
    """One row per index the Futures module is allowed to consider (NIFTY,
    BANKNIFTY, FINNIFTY, MIDCPNIFTY) — a curated list the user enables from
    the dashboard, mirroring WatchlistInstrument's per-row enable toggle.
    Unlike equity's watchlist there's no ranking/rotation among these: an
    enabled row just gets kept on its correct current-month contract
    (app/selection/contracts.py); tradingsymbol/instrument_token/expiry
    track WHICH contract is currently active for it, refreshed whenever
    app/selection/futures_selector.py runs.
    """

    index_name: str = Field(primary_key=True)  # "NIFTY" | "BANKNIFTY" | "FINNIFTY" | "MIDCPNIFTY"
    enabled: bool = Field(default=False)
    tradingsymbol: Optional[str] = Field(default=None)
    instrument_token: Optional[int] = Field(default=None)
    expiry: Optional[str] = Field(default=None)  # ISO date string — the current contract's expiry
    last_decision: Optional[str] = Field(default=None)
    last_decision_detail: Optional[str] = Field(default=None)

    # Ops visibility (see app/selection/futures_selector.py): incremented
    # every time this index's contract actually rolls to a new one (not on
    # its first-ever activation) -- ops-metrics section 8's "contract
    # rollover statistics" ask.
    rollover_count: int = Field(default=0)
    last_rollover_at: Optional[datetime] = Field(default=None)


class OptionsIndexWatchlist(SQLModel, table=True):
    """One row per index the Options module is allowed to consider — same
    curated, fixed-list convention as FuturesIndexWatchlist. signal_* fields
    track the underlying FUTURES contract currently generating this index's
    trade signals (resolved and rolled exactly like the Futures module's own
    contract — see app/selection/contracts.py::resolve_futures_contract);
    the actual option contracts bought/sold live only in Position rows
    (Position.underlying_tradingsymbol links each one back to signal_tradingsymbol
    here), never in this row — an index can have zero, one, or several
    option positions open across its different strategies at once.
    """

    index_name: str = Field(primary_key=True)  # "NIFTY" | "BANKNIFTY" | "FINNIFTY" | "MIDCPNIFTY"
    enabled: bool = Field(default=False)
    signal_tradingsymbol: Optional[str] = Field(default=None)
    signal_instrument_token: Optional[int] = Field(default=None)
    signal_expiry: Optional[str] = Field(default=None)  # ISO date string
    last_decision: Optional[str] = Field(default=None)
    last_decision_detail: Optional[str] = Field(default=None)

    # Same ops-visibility convention as FuturesIndexWatchlist above --
    # tracks rolls of the underlying SIGNAL contract, not the option
    # contracts actually traded (those have no single "current contract"
    # to roll; each Position is independent).
    rollover_count: int = Field(default=0)
    last_rollover_at: Optional[datetime] = Field(default=None)


class SymbolScreeningCache(SQLModel, table=True):
    """The daily liquidity/volatility screening cache, keyed by symbol
    rather than by a WatchlistInstrument/ActiveInstrument row id — so
    removing a symbol from the watchlist and re-adding it the same day
    doesn't forget today's already-known numbers and trigger a redundant
    kite.historical_data() call just because it's a brand-new row. Purely
    an optimization; WatchlistInstrument/ActiveInstrument remain the
    source of truth the dashboard actually reads from (see
    app/selection/selector.py::_screened_metrics).
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    tradingsymbol: str = Field(index=True, unique=True)
    exchange: str
    last_screened_at: Optional[datetime] = Field(default=None)
    last_avg_volume: Optional[float] = Field(default=None)
    last_atr_pct: Optional[float] = Field(default=None)


class EventLog(SQLModel, table=True):
    """Generic append-only audit stream: circuit-breaker trips, strategy
    switches, daily-auth failures, reconciliation halts, etc. Kept separate
    from trade logs (Order/Position) per the plan's audit-log requirements.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    created_at: datetime = Field(default_factory=datetime.utcnow)
    event_type: str = Field(index=True)  # e.g. CIRCUIT_BREAKER_TRIGGERED, STRATEGY_SWITCH, AUTH_FAILURE
    message: str
    payload: Optional[str] = Field(default=None)  # JSON text


class AnalysisRun(SQLModel, table=True):
    """One row per daily/manual AI-analysis pipeline execution (see
    app/learning/pipeline.py::run_analysis). Never deleted — this IS the
    execution history the dashboard's Learning tab shows, and what the
    scheduler consults to avoid double-running on a given day.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    started_at: datetime = Field(default_factory=datetime.utcnow)
    finished_at: Optional[datetime] = Field(default=None)
    trigger: str = Field(default="manual")  # "scheduled" | "manual"
    status: str = Field(default="running")  # "running" | "success" | "failed" | "partial"
    dataset_filename: Optional[str] = Field(default=None)
    provider_used: Optional[str] = Field(default=None)
    model_used: Optional[str] = Field(default=None)
    error: Optional[str] = Field(default=None)
    recommendations_created: int = Field(default=0)


class Recommendation(SQLModel, table=True):
    """A single AI-generated improvement suggestion. Rows are only ever
    inserted or have their status/prompt fields updated — never deleted —
    per the "never overwrite history" requirement. Deliberately lives in
    the same DB as everything else (not a separate file) so the dashboard
    gets filter/search/sort for free via ordinary SQL.
    """

    id: Optional[int] = Field(default=None, primary_key=True)
    run_id: int = Field(foreign_key="analysisrun.id")
    created_at: datetime = Field(default_factory=datetime.utcnow)

    provider: str
    model: str
    dataset_filename: Optional[str] = Field(default=None)

    confidence: Optional[float] = Field(default=None)
    priority: str = Field(default="Medium")  # "High" | "Medium" | "Low"
    category: str = Field(default="other")
    affected_modules: Optional[str] = Field(default=None)  # JSON text list[str]
    summary: str = Field(default="")
    recommendation_json: str = Field(default="{}")  # JSON text — the full Output-1 object, verbatim

    markdown_prompt: str = Field(default="")  # current/edited Claude-ready prompt (Output-2)
    original_markdown_prompt: str = Field(default="")  # immutable, set once at creation
    prompt_revisions: Optional[str] = Field(default=None)  # JSON text list[{edited_at, text, note}]

    status: str = Field(default="new")  # "new" | "approved" | "rejected" | "implemented" | "archived"
    notes: Optional[str] = Field(default=None)


class LearningCredentials(SQLModel, table=True):
    """Singleton row (id=1), same convention as RuntimeConfig -- but kept as
    its OWN table rather than columns on RuntimeConfig specifically so these
    secrets never ride along in the generic /api/config and /api/status
    responses that RuntimeConfig is serialized wholesale into. Values are
    Fernet ciphertext (see app/learning/secrets.py), never plaintext at
    rest, and only ever read back by the learning pipeline -- never
    returned to the dashboard (see app/dashboard/api.py's
    /api/learning/credentials routes, which expose a configured/not-configured
    boolean only).
    """

    id: int = Field(default=1, primary_key=True)
    openrouter_api_key_encrypted: Optional[str] = Field(default=None)
    groq_api_key_encrypted: Optional[str] = Field(default=None)
    gemini_api_key_encrypted: Optional[str] = Field(default=None)
