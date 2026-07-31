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

    yield
