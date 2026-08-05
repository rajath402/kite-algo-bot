import os
import uuid

import pytest
from cryptography.fernet import Fernet


@pytest.fixture(autouse=True)
def _isolated_env(tmp_path, monkeypatch):
    """Every test gets its own throwaway DB/env so tests never share state
    or touch the real .env / data directory."""
    monkeypatch.setenv("KITE_API_KEY", "test_key")
    monkeypatch.setenv("KITE_API_SECRET", "test_secret")
    monkeypatch.setenv("SECRET_ENCRYPTION_KEY", Fernet.generate_key().decode())
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / f"{uuid.uuid4().hex}.db"))

    # app.config, app.persistence.db, and app.broker.auth all read settings/paths
    # at import time, so reload them fresh under the patched environment.
    import importlib

    import app.config as config_module

    importlib.reload(config_module)

    import app.persistence.db as db_module

    importlib.reload(db_module)

    import app.broker.auth as auth_module

    importlib.reload(auth_module)

    import app.broker.kite_client as kite_client_module

    importlib.reload(kite_client_module)

    # order_executor binds get_kite at import time, so it must be reloaded
    # after kite_client_module above to pick up the fresh reference.
    import app.execution.order_executor as order_executor_module

    importlib.reload(order_executor_module)

    # engine and the dashboard API/app both bind get_session/get_runtime_config
    # at import time too — same staleness risk, same fix, in dependency order.
    import app.engine as engine_module

    importlib.reload(engine_module)

    import app.dashboard.api as dashboard_api_module

    importlib.reload(dashboard_api_module)

    import app.main as main_module

    importlib.reload(main_module)

    # app.broker.rate_limit's pacing clock is module-level state and must
    # never leak timing between tests — reset rather than reload, since
    # other modules already hold direct `from X import Y` references to it.
    import app.broker.rate_limit as rate_limit_module

    rate_limit_module.reset()

    # app.selection.contracts' daily instrument-master cache is the same
    # kind of module-level state, for the same reason — reset it too.
    import app.selection.contracts as contracts_module

    contracts_module.reset_cache()

    yield
