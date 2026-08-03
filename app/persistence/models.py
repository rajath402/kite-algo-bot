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

    gross_pnl: Optional[float] = Field(default=None)
    costs: Optional[float] = Field(default=None)  # brokerage + STT + exchange/GST/SEBI + slippage
    net_pnl: Optional[float] = Field(default=None)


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
