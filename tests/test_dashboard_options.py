def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def test_get_options_seeds_the_known_indices_on_first_call():
    with _client() as client:
        response = client.get("/api/options")
        assert response.status_code == 200
        body = response.json()

        assert body["options_enabled"] is False
        assert body["options_strike_selection"] == "ATM"
        assert body["options_expiry_preference"] == "weekly"
        assert [row["index_name"] for row in body["indices"]] == ["NIFTY", "BANKNIFTY", "FINNIFTY", "MIDCPNIFTY"]
        assert all(row["enabled"] is False for row in body["indices"])
        assert all(row["open_positions"] == [] for row in body["indices"])


def test_get_options_is_idempotent_and_does_not_duplicate_rows():
    with _client() as client:
        client.get("/api/options")
        response = client.get("/api/options")

    assert len(response.json()["indices"]) == 4


def test_toggle_options_index_flips_enabled():
    with _client() as client:
        client.get("/api/options")
        response = client.post("/api/options/NIFTY/toggle")
        assert response.status_code == 200
        assert response.json()["enabled"] is True

        response = client.post("/api/options/NIFTY/toggle")
        assert response.json()["enabled"] is False


def test_toggle_unknown_options_index_404s():
    with _client() as client:
        response = client.post("/api/options/DOWJONES/toggle")
        assert response.status_code == 404


def test_get_options_reports_open_positions_keyed_by_underlying_not_tradingsymbol():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, OptionsIndexWatchlist, OrderIntent, Position

    with _client() as client:
        client.get("/api/options")  # seed

        with db_module.get_session() as session:
            session.add(
                ActiveInstrument(
                    instrument_token=1001, tradingsymbol="NIFTY26AUGFUT", exchange="NFO", promoted_by_strategy="options_index_signal"
                )
            )
            row = session.get(OptionsIndexWatchlist, "NIFTY")
            row.enabled = True
            row.signal_instrument_token = 1001
            row.signal_tradingsymbol = "NIFTY26AUGFUT"
            session.add(row)
            session.commit()

            intent = OrderIntent(
                id="intent-opt-api", strategy_name="options_orb", instrument_mode="index_options",
                tradingsymbol="NIFTY26AUG24800CE", exchange="NFO", transaction_type="BUY", quantity=50,
                order_type="MARKET", product="MIS", mode="paper", status="CONFIRMED",
            )
            session.add(intent)
            session.commit()
            session.add(
                Position(
                    opening_intent_id=intent.id, strategy_name="options_orb", instrument_mode="index_options",
                    tradingsymbol="NIFTY26AUG24800CE", exchange="NFO", direction="LONG", quantity=50, mode="paper",
                    entry_price=150.0, underlying_tradingsymbol="NIFTY26AUGFUT", status="OPEN",
                    entry_iv=0.15, entry_delta=0.42, entry_gamma=0.001, entry_theta=-2.5, entry_vega=8.0,
                )
            )
            session.commit()

        body = client.get("/api/options").json()
        nifty_row = next(r for r in body["indices"] if r["index_name"] == "NIFTY")

    assert nifty_row["active"] is True
    assert nifty_row["open_positions"] == [
        {
            "tradingsymbol": "NIFTY26AUG24800CE",
            "strategy_name": "options_orb",
            "direction": "LONG",
            "quantity": 50,
            "entry_price": 150.0,
            "entry_iv": 0.15,
            "entry_delta": 0.42,
            "entry_gamma": 0.001,
            "entry_theta": -2.5,
            "entry_vega": 8.0,
        }
    ]
    # Index-level Greeks/premium aggregates (section 8's ops-metrics ask) --
    # one position, so each aggregate equals that position's own values.
    assert nifty_row["avg_entry_premium"] == 150.0
    assert nifty_row["avg_entry_iv"] == 0.15
    assert nifty_row["portfolio_delta_exposure"] == 0.42 * 50


def test_get_options_aggregates_are_none_when_no_position_has_greeks():
    with _client() as client:
        body = client.get("/api/options").json()
        nifty_row = next(r for r in body["indices"] if r["index_name"] == "NIFTY")

    assert nifty_row["avg_entry_premium"] is None  # no open positions at all
    assert nifty_row["avg_entry_iv"] is None
    assert nifty_row["portfolio_delta_exposure"] is None


def test_update_config_changes_options_settings():
    with _client() as client:
        response = client.post(
            "/api/config",
            json={
                "options_enabled": True,
                "options_strike_selection": "OTM",
                "options_strike_offset": 2,
                "options_expiry_preference": "monthly",
                "options_rollover_days_before_expiry": 3,
            },
        )
        assert response.status_code == 200
        body = response.json()
        assert body["options_enabled"] is True
        assert body["options_strike_selection"] == "OTM"
        assert body["options_strike_offset"] == 2
        assert body["options_expiry_preference"] == "monthly"
        assert body["options_rollover_days_before_expiry"] == 3


def test_update_config_rejects_invalid_strike_selection():
    with _client() as client:
        response = client.post("/api/config", json={"options_strike_selection": "BOGUS"})
        assert response.status_code == 400


def test_update_config_rejects_invalid_expiry_preference():
    with _client() as client:
        response = client.post("/api/config", json={"options_expiry_preference": "daily"})
        assert response.status_code == 400


def test_update_config_rejects_negative_strike_offset():
    with _client() as client:
        response = client.post("/api/config", json={"options_strike_offset": -1})
        assert response.status_code == 400
