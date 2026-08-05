from datetime import datetime


def test_snapshot_reports_open_positions_and_capital_utilization():
    from app.config import InstrumentMode, TradingMode
    from app.learning.portfolio_snapshot import build_portfolio_snapshot
    from app.persistence import db as db_module
    from app.persistence.db import get_runtime_config
    from app.persistence.models import Position

    db_module.init_db()
    with db_module.get_session() as session:
        from app.persistence.models import OrderIntent

        session.add(
            OrderIntent(
                id="i1",
                strategy_name="ema_crossover",
                instrument_mode=InstrumentMode.EQUITY_INTRADAY,
                tradingsymbol="RELIANCE",
                exchange="NSE",
                transaction_type="BUY",
                quantity=2,
                order_type="MARKET",
                product="MIS",
                mode=TradingMode.PAPER,
                status="CONFIRMED",
            )
        )
        config = get_runtime_config(session)
        config.max_capital_allocated = 1000.0
        session.add(config)
        session.add(
            Position(
                opening_intent_id="i1",
                strategy_name="ema_crossover",
                instrument_mode=InstrumentMode.EQUITY_INTRADAY,
                tradingsymbol="RELIANCE",
                exchange="NSE",
                direction="LONG",
                quantity=2,
                mode=TradingMode.PAPER,
                entry_price=100.0,
                status="OPEN",
            )
        )
        session.commit()

        snapshot = build_portfolio_snapshot(session)

    assert snapshot["open_positions"]["count"] == 1
    assert snapshot["open_positions"]["capital_deployed"] == 200.0
    assert snapshot["open_positions"]["capital_utilization_pct"] == 20.0
    assert "strategy_rankings" in snapshot
    assert "order_book" in snapshot
    assert "risk_gate" in snapshot


def test_snapshot_counts_recent_risk_gate_rejections_by_reason():
    from app.learning.portfolio_snapshot import build_portfolio_snapshot
    from app.persistence import db as db_module
    from app.persistence.models import EventLog

    db_module.init_db()
    with db_module.get_session() as session:
        session.add(EventLog(event_type="SIGNAL_REJECTED", message="max concurrent positions reached"))
        session.add(EventLog(event_type="SIGNAL_REJECTED", message="max concurrent positions reached"))
        session.add(EventLog(event_type="OTHER_EVENT", message="irrelevant"))
        session.commit()

        snapshot = build_portfolio_snapshot(session)

    assert snapshot["risk_gate"]["total_rejections"] == 2
    assert snapshot["risk_gate"]["rejections_by_reason"]["max concurrent positions reached"] == 2
