from datetime import date, timedelta


def _trades(pnls, start=date(2026, 1, 1)):
    return [(start + timedelta(days=i), pnl) for i, pnl in enumerate(pnls)]


def test_empty_trades_produce_zeroed_new_metrics():
    from app.adaptive.scoring import score_card_from_trades

    card = score_card_from_trades("s", [], max_capital_per_trade=10_000)

    assert card.profit_factor == 0.0
    assert card.expectancy == 0.0
    assert card.sortino_ratio == 0.0
    assert card.largest_win == 0.0
    assert card.largest_loss == 0.0


def test_profit_factor_is_gross_wins_over_gross_losses():
    from app.adaptive.scoring import score_card_from_trades

    card = score_card_from_trades("s", _trades([100, -50, 200, -25]), max_capital_per_trade=10_000)

    assert card.profit_factor == 300 / 75  # (100+200) / (50+25)


def test_profit_factor_is_infinite_with_wins_and_zero_losses():
    from app.adaptive.scoring import score_card_from_trades

    card = score_card_from_trades("s", _trades([100, 200]), max_capital_per_trade=10_000)

    assert card.profit_factor == float("inf")


def test_profit_factor_is_zero_with_no_wins_and_no_losses():
    from app.adaptive.scoring import score_card_from_trades

    card = score_card_from_trades("s", _trades([0, 0]), max_capital_per_trade=10_000)

    assert card.profit_factor == 0.0


def test_expectancy_is_mean_pnl_per_trade():
    from app.adaptive.scoring import score_card_from_trades

    card = score_card_from_trades("s", _trades([100, -50, 200, -25]), max_capital_per_trade=10_000)

    assert card.expectancy == (100 - 50 + 200 - 25) / 4


def test_largest_win_and_largest_loss():
    from app.adaptive.scoring import score_card_from_trades

    card = score_card_from_trades("s", _trades([100, -50, 200, -25]), max_capital_per_trade=10_000)

    assert card.largest_win == 200
    assert card.largest_loss == -50


def test_largest_win_is_zero_when_every_trade_lost():
    from app.adaptive.scoring import score_card_from_trades

    card = score_card_from_trades("s", _trades([-10, -20]), max_capital_per_trade=10_000)

    assert card.largest_win == 0.0
    assert card.largest_loss == -20


def test_sortino_ignores_upside_volatility_unlike_score():
    from app.adaptive.scoring import score_card_from_trades

    # Two days, one big win one small win -- upside-only volatility.
    # `score` (total-stdev-based) is dragged down by it; `sortino_ratio`
    # (downside-only) should not be, since downside deviation is 0.
    card = score_card_from_trades("s", _trades([500, 10]), max_capital_per_trade=10_000)

    mean_daily = (500 + 10) / 2
    assert card.sortino_ratio == mean_daily / (0.0 + 1.0)
    assert card.sortino_ratio > card.score  # score is penalized by upside stdev + drawdown; sortino isn't
