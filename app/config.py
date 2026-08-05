"""Deploy-time settings, loaded once from the environment/.env at process start.

Anything the user should be able to change *without restarting* (trading mode,
instrument mode, risk limits, active strategy) is NOT here — it lives in the
RuntimeConfig DB table (see app/persistence/models.py) and is edited from the
dashboard. This module only holds things that legitimately require a restart
(API credentials, DB path, timezone) plus the seed values used to populate
RuntimeConfig the very first time the bot runs.
"""

from enum import Enum

from pydantic_settings import BaseSettings, SettingsConfigDict


class TradingMode(str, Enum):
    PAPER = "paper"
    LIVE = "live"


class InstrumentMode(str, Enum):
    EQUITY_INTRADAY = "equity_intraday"
    INDEX_OPTIONS = "index_options"
    FUTURES = "futures"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # Kite Connect API
    kite_api_key: str = ""
    kite_api_secret: str = ""
    kite_access_token: str = ""

    # Seed values for RuntimeConfig on first boot only — after that, the DB wins
    trading_mode: TradingMode = TradingMode.PAPER
    instrument_mode: InstrumentMode = InstrumentMode.EQUITY_INTRADAY
    tradingsymbol: str = "RELIANCE"
    exchange: str = "NSE"
    lot_size: int = 1
    max_capital_allocated: float = 50_000
    max_capital_per_trade: float = 10_000
    max_concurrent_positions: int = 2
    daily_loss_limit: float = 1_000
    bar_timeframe_minutes: int = 5

    # Used only by app/analytics/options_greeks.py's Black-Scholes solver
    # (see RuntimeConfig has no equivalent field — this one genuinely is a
    # rarely-changed deploy-time constant, not something to flip live from
    # the dashboard). Approximate current Indian G-Sec yield; Greeks are
    # not sensitive enough to small drifts in this to need it kept exact.
    risk_free_rate: float = 0.07

    # Dashboard
    dashboard_username: str = "admin"
    dashboard_password: str = "change-me"

    # Telegram alerts
    telegram_bot_token: str = ""
    telegram_chat_id: str = ""

    # Daily login automation (optional — manual request_token fallback always works)
    kite_login_id: str = ""
    kite_login_password: str = ""
    kite_totp_secret: str = ""

    # Secrets at rest
    secret_encryption_key: str = ""

    # AI Continuous Learning subsystem (app/learning/) — non-secret knobs
    # only. The actual provider API keys are NOT here: they're set from the
    # dashboard's Strategy & Config tab and stored encrypted in the DB (see
    # app/learning/secrets.py) so a live deployment never needs .env edited
    # after initial setup. ai_provider_priority controls fallback order —
    # a provider with no key configured (in the DB) is silently skipped.
    openrouter_model: str = "meta-llama/llama-3.1-8b-instruct:free"
    groq_model: str = "llama-3.1-8b-instant"
    gemini_model: str = "gemini-1.5-flash"
    ai_provider_priority: str = "openrouter,groq,gemini"
    learning_analysis_hour: int = 17

    # Storage / scheduling
    database_path: str = "./data/kite_algo_bot.db"
    timezone: str = "Asia/Kolkata"


settings = Settings()
