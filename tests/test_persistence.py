def test_init_db_seeds_default_runtime_config():
    from app.persistence import db as db_module
    from app.persistence.models import RuntimeConfig

    db_module.init_db()

    with db_module.get_session() as session:
        config = db_module.get_runtime_config(session)

    assert config.id == 1
    assert config.trading_mode.value == "paper"
    assert config.circuit_breaker_tripped is False
    assert isinstance(config, RuntimeConfig)


def test_init_db_is_idempotent_and_preserves_edits():
    from sqlmodel import Session

    from app.persistence import db as db_module

    db_module.init_db()

    with Session(db_module.engine) as session:
        config = db_module.get_runtime_config(session)
        config.max_capital_allocated = 123_456
        session.add(config)
        session.commit()

    # re-running init_db (e.g. on process restart) must not clobber existing config
    db_module.init_db()

    with Session(db_module.engine) as session:
        config = db_module.get_runtime_config(session)
        assert config.max_capital_allocated == 123_456
