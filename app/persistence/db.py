"""SQLite (WAL mode) engine/session setup, plus first-boot seeding of the
singleton RuntimeConfig row from app.config.settings.
"""

from pathlib import Path
from contextlib import contextmanager

from sqlalchemy import event, text
from sqlmodel import Session, SQLModel, create_engine, select

from app.config import settings
from app.persistence.models import LearningCredentials, RuntimeConfig

_db_path = Path(settings.database_path)
_db_path.parent.mkdir(parents=True, exist_ok=True)

engine = create_engine(f"sqlite:///{_db_path}", echo=False)

# Columns added to already-existing tables after their initial release, keyed
# by table name. SQLModel.metadata.create_all() only creates missing TABLES,
# not columns on ones that already exist on disk — this project has no real
# migration tool yet, so this is a stopgap. Replace with Alembic before Phase 4
# (going live) if the schema keeps growing.
_ADDED_COLUMNS = {
    "runtimeconfig": [
        ("reconciliation_halted", "BOOLEAN DEFAULT 0"),
        ("bar_timeframe_minutes", "INTEGER DEFAULT 5"),
        ("auto_select_enabled", "BOOLEAN DEFAULT 0"),
        ("max_concurrent_instruments", "INTEGER DEFAULT 4"),
        ("screening_interval_seconds", "INTEGER DEFAULT 120"),
        ("watchlist_min_avg_volume", "REAL DEFAULT 500000"),
        ("watchlist_min_atr_pct", "REAL DEFAULT 1.0"),
        ("watchlist_liquidity_lookback_days", "INTEGER DEFAULT 20"),
        ("watchlist_atr_period", "INTEGER DEFAULT 14"),
        ("stale_loss_exit_enabled", "BOOLEAN DEFAULT 1"),
        ("stale_loss_minutes", "INTEGER DEFAULT 5"),
        ("futures_enabled", "BOOLEAN DEFAULT 0"),
        ("futures_rollover_days_before_expiry", "INTEGER DEFAULT 2"),
        ("options_enabled", "BOOLEAN DEFAULT 0"),
        ("options_strike_selection", "TEXT DEFAULT 'ATM'"),
        ("options_strike_offset", "INTEGER DEFAULT 0"),
        ("options_expiry_preference", "TEXT DEFAULT 'weekly'"),
        ("options_rollover_days_before_expiry", "INTEGER DEFAULT 2"),
        ("futures_max_capital_allocated", "REAL"),
        ("futures_max_concurrent_positions", "INTEGER"),
        ("options_max_capital_allocated", "REAL"),
        ("options_max_concurrent_positions", "INTEGER"),
        ("futures_max_holding_minutes", "INTEGER"),
        ("options_max_holding_minutes", "INTEGER"),
        ("futures_risk_per_trade_pct", "REAL"),
        ("options_risk_per_trade_pct", "REAL"),
        ("options_target_delta", "REAL DEFAULT 0.4"),
        ("risk_per_trade_pct", "REAL"),
    ],
    "watchlistinstrument": [
        ("last_screened_at", "TIMESTAMP"),
        ("last_avg_volume", "REAL"),
        ("last_atr_pct", "REAL"),
        ("last_decision", "TEXT"),
        ("last_decision_detail", "TEXT"),
    ],
    "position": [
        ("loss_since", "TIMESTAMP"),
        ("underlying_tradingsymbol", "TEXT"),
        ("entry_iv", "REAL"),
        ("entry_delta", "REAL"),
        ("entry_gamma", "REAL"),
        ("entry_theta", "REAL"),
        ("entry_vega", "REAL"),
        ("entry_reason", "TEXT"),
        ("exit_reason", "TEXT"),
        ("mae", "REAL"),
        ("mfe", "REAL"),
        ("entry_context", "TEXT"),
    ],
    "orderintent": [
        ("broker_latency_ms", "REAL"),
    ],
    "activeinstrument": [
        ("last_decision", "TEXT"),
        ("last_decision_detail", "TEXT"),
    ],
    "futuresindexwatchlist": [
        ("rollover_count", "INTEGER DEFAULT 0"),
        ("last_rollover_at", "TIMESTAMP"),
    ],
    "optionsindexwatchlist": [
        ("rollover_count", "INTEGER DEFAULT 0"),
        ("last_rollover_at", "TIMESTAMP"),
    ],
}


@event.listens_for(engine, "connect")
def _set_sqlite_pragma(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    cursor.execute("PRAGMA journal_mode=WAL")
    cursor.execute("PRAGMA foreign_keys=ON")
    cursor.close()


def init_db() -> None:
    SQLModel.metadata.create_all(engine)
    with engine.connect() as conn:
        for table_name, columns in _ADDED_COLUMNS.items():
            for column_name, column_def in columns:
                try:
                    conn.execute(text(f"ALTER TABLE {table_name} ADD COLUMN {column_name} {column_def}"))
                    conn.commit()
                except Exception:
                    pass  # column already exists
    with Session(engine) as session:
        if session.get(RuntimeConfig, 1) is None:
            session.add(
                RuntimeConfig(
                    id=1,
                    trading_mode=settings.trading_mode,
                    instrument_mode=settings.instrument_mode,
                    tradingsymbol=settings.tradingsymbol,
                    exchange=settings.exchange,
                    lot_size=settings.lot_size,
                    max_capital_allocated=settings.max_capital_allocated,
                    max_capital_per_trade=settings.max_capital_per_trade,
                    max_concurrent_positions=settings.max_concurrent_positions,
                    daily_loss_limit=settings.daily_loss_limit,
                    bar_timeframe_minutes=settings.bar_timeframe_minutes,
                )
            )
            session.commit()
        if session.get(LearningCredentials, 1) is None:
            session.add(LearningCredentials(id=1))
            session.commit()


@contextmanager
def get_session():
    with Session(engine) as session:
        yield session


def get_runtime_config(session: Session) -> RuntimeConfig:
    config = session.exec(select(RuntimeConfig).where(RuntimeConfig.id == 1)).first()
    if config is None:
        raise RuntimeError("RuntimeConfig row missing — call init_db() before using the DB")
    return config
