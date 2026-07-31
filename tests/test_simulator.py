from datetime import datetime

import pytest

from paper_trading.cost_model import CostModel
from paper_trading.simulator import PaperTradingSimulator


def test_close_long_position_computes_net_pnl_after_costs():
    sim = PaperTradingSimulator()
    position = sim.open_position(
        strategy_name="ema_crossover",
        tradingsymbol="RELIANCE",
        direction="LONG",
        quantity=10,
        entry_price=100.0,
        entry_time=datetime(2026, 7, 31, 9, 30),
    )

    closed = sim.close_position(position, exit_price=110.0, exit_time=datetime(2026, 7, 31, 10, 0))

    expected_charges = CostModel().compute(buy_value=1000.0, sell_value=1100.0)
    assert closed.status == "CLOSED"
    assert closed.gross_pnl == pytest.approx(100.0)
    assert closed.costs == pytest.approx(expected_charges.total)
    assert closed.net_pnl == pytest.approx(100.0 - expected_charges.total)


def test_close_short_position_swaps_buy_sell_legs():
    sim = PaperTradingSimulator()
    position = sim.open_position(
        strategy_name="orb",
        tradingsymbol="RELIANCE",
        direction="SHORT",
        quantity=10,
        entry_price=100.0,
        entry_time=datetime(2026, 7, 31, 9, 30),
    )

    closed = sim.close_position(position, exit_price=90.0, exit_time=datetime(2026, 7, 31, 10, 0))

    # short: sell first at entry (1000), buy to cover at exit (900)
    expected_charges = CostModel().compute(buy_value=900.0, sell_value=1000.0)
    assert closed.gross_pnl == pytest.approx(100.0)
    assert closed.costs == pytest.approx(expected_charges.total)


def test_closing_an_already_closed_position_raises():
    sim = PaperTradingSimulator()
    position = sim.open_position(
        strategy_name="ema_crossover",
        tradingsymbol="RELIANCE",
        direction="LONG",
        quantity=1,
        entry_price=100.0,
        entry_time=datetime(2026, 7, 31, 9, 30),
    )
    sim.close_position(position, exit_price=105.0, exit_time=datetime(2026, 7, 31, 9, 45))

    with pytest.raises(ValueError):
        sim.close_position(position, exit_price=106.0, exit_time=datetime(2026, 7, 31, 9, 46))


def test_mark_to_market_long_and_short():
    sim = PaperTradingSimulator()
    long_position = sim.open_position(
        "ema_crossover", "RELIANCE", "LONG", 10, entry_price=100.0, entry_time=datetime(2026, 7, 31, 9, 30)
    )
    short_position = sim.open_position(
        "ema_crossover", "RELIANCE", "SHORT", 10, entry_price=100.0, entry_time=datetime(2026, 7, 31, 9, 30)
    )

    assert sim.mark_to_market(long_position, last_price=105.0) == pytest.approx(50.0)
    assert sim.mark_to_market(short_position, last_price=95.0) == pytest.approx(50.0)
    assert sim.mark_to_market(short_position, last_price=105.0) == pytest.approx(-50.0)
