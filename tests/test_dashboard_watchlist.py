def _client():
    from fastapi.testclient import TestClient

    from app.main import app

    return TestClient(app)


def test_watchlist_starts_empty():
    with _client() as client:
        response = client.get("/api/watchlist")
        assert response.status_code == 200
        assert response.json()["watchlist"] == []


def test_add_watchlist_instrument():
    with _client() as client:
        response = client.post("/api/watchlist", json={"tradingsymbol": "reliance", "exchange": "nse"})
        assert response.status_code == 200
        body = response.json()
        assert body["tradingsymbol"] == "RELIANCE"  # normalized upper-case
        assert body["exchange"] == "NSE"
        assert body["enabled"] is True
        assert body["source"] == "manual"

        listing = client.get("/api/watchlist").json()["watchlist"]
        assert len(listing) == 1
        assert listing[0]["active"] is False


def test_add_watchlist_instrument_rejects_blank_symbol():
    with _client() as client:
        response = client.post("/api/watchlist", json={"tradingsymbol": "   "})
        assert response.status_code == 400


def test_add_watchlist_instrument_rejects_duplicate():
    with _client() as client:
        client.post("/api/watchlist", json={"tradingsymbol": "TCS"})
        response = client.post("/api/watchlist", json={"tradingsymbol": "TCS"})
        assert response.status_code == 400


def test_toggle_watchlist_instrument_flips_enabled():
    with _client() as client:
        added = client.post("/api/watchlist", json={"tradingsymbol": "INFY"}).json()
        assert added["enabled"] is True

        toggled = client.post(f"/api/watchlist/{added['id']}/toggle").json()
        assert toggled["enabled"] is False

        toggled_again = client.post(f"/api/watchlist/{added['id']}/toggle").json()
        assert toggled_again["enabled"] is True


def test_toggle_unknown_watchlist_instrument_404s():
    with _client() as client:
        response = client.post("/api/watchlist/999/toggle")
        assert response.status_code == 404


def test_disabling_an_active_watchlist_row_nudges_an_immediate_selection_cycle():
    from unittest.mock import patch

    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument

    with _client() as client:
        added = client.post("/api/watchlist", json={"tradingsymbol": "HDFCBANK"}).json()
        with db_module.get_session() as session:
            row = session.get(WatchlistInstrument, added["id"])
            row.instrument_token = 555
            session.add(row)
            session.add(ActiveInstrument(instrument_token=555, tradingsymbol="HDFCBANK", exchange="NSE", promoted_by_strategy="ema_crossover"))
            session.commit()

        with patch("app.runner.request_immediate_selection_cycle") as mock_nudge:
            response = client.post(f"/api/watchlist/{added['id']}/toggle")

        assert response.status_code == 200
        assert response.json()["enabled"] is False
        mock_nudge.assert_called_once()


def test_disabling_an_inactive_watchlist_row_does_not_nudge_a_selection_cycle():
    from unittest.mock import patch

    with _client() as client:
        added = client.post("/api/watchlist", json={"tradingsymbol": "INFY"}).json()

        with patch("app.runner.request_immediate_selection_cycle") as mock_nudge:
            response = client.post(f"/api/watchlist/{added['id']}/toggle")

        assert response.status_code == 200
        assert response.json()["enabled"] is False
        mock_nudge.assert_not_called()


def test_re_enabling_a_row_does_not_nudge_a_selection_cycle():
    from unittest.mock import patch

    with _client() as client:
        added = client.post("/api/watchlist", json={"tradingsymbol": "INFY"}).json()
        client.post(f"/api/watchlist/{added['id']}/toggle")  # off

        with patch("app.runner.request_immediate_selection_cycle") as mock_nudge:
            response = client.post(f"/api/watchlist/{added['id']}/toggle")  # back on

        assert response.json()["enabled"] is True
        mock_nudge.assert_not_called()


def test_delete_watchlist_instrument():
    with _client() as client:
        added = client.post("/api/watchlist", json={"tradingsymbol": "WIPRO"}).json()
        response = client.delete(f"/api/watchlist/{added['id']}")
        assert response.status_code == 200
        assert client.get("/api/watchlist").json()["watchlist"] == []


def test_delete_unknown_watchlist_instrument_404s():
    with _client() as client:
        response = client.delete("/api/watchlist/999")
        assert response.status_code == 404


def test_delete_refuses_a_currently_active_instrument():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument

    with _client() as client:
        added = client.post("/api/watchlist", json={"tradingsymbol": "HDFCBANK"}).json()

        with db_module.get_session() as session:
            from app.persistence.models import WatchlistInstrument

            row = session.get(WatchlistInstrument, added["id"])
            row.instrument_token = 555
            session.add(row)
            session.add(
                ActiveInstrument(
                    instrument_token=555,
                    tradingsymbol="HDFCBANK",
                    exchange="NSE",
                    promoted_by_strategy="ema_crossover",
                )
            )
            session.commit()

        response = client.delete(f"/api/watchlist/{added['id']}")
        assert response.status_code == 400


def test_delete_all_watchlist_instruments():
    with _client() as client:
        client.post("/api/watchlist", json={"tradingsymbol": "TCS"})
        client.post("/api/watchlist", json={"tradingsymbol": "INFY"})
        client.post("/api/watchlist", json={"tradingsymbol": "WIPRO"})

        response = client.delete("/api/watchlist")
        assert response.status_code == 200
        assert response.json() == {"deleted": 3, "skipped_active": 0}
        assert client.get("/api/watchlist").json()["watchlist"] == []


def test_delete_all_is_a_noop_on_an_empty_watchlist():
    with _client() as client:
        response = client.delete("/api/watchlist")
        assert response.status_code == 200
        assert response.json() == {"deleted": 0, "skipped_active": 0}


def test_delete_all_skips_currently_active_instruments():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument, WatchlistInstrument

    with _client() as client:
        added_active = client.post("/api/watchlist", json={"tradingsymbol": "HDFCBANK"}).json()
        client.post("/api/watchlist", json={"tradingsymbol": "TCS"})

        with db_module.get_session() as session:
            row = session.get(WatchlistInstrument, added_active["id"])
            row.instrument_token = 555
            session.add(row)
            session.add(
                ActiveInstrument(
                    instrument_token=555,
                    tradingsymbol="HDFCBANK",
                    exchange="NSE",
                    promoted_by_strategy="ema_crossover",
                )
            )
            session.commit()

        response = client.delete("/api/watchlist")
        assert response.status_code == 200
        assert response.json() == {"deleted": 1, "skipped_active": 1}

        remaining = client.get("/api/watchlist").json()["watchlist"]
        assert len(remaining) == 1
        assert remaining[0]["tradingsymbol"] == "HDFCBANK"


def test_populate_defaults_is_idempotent():
    from app.selection.default_watchlist import NIFTY50_SYMBOLS

    with _client() as client:
        first = client.post("/api/watchlist/populate-defaults").json()
        assert len(first["added"]) == len(NIFTY50_SYMBOLS)
        assert first["skipped"] == 0

        second = client.post("/api/watchlist/populate-defaults").json()
        assert second["added"] == []
        assert second["skipped"] == len(NIFTY50_SYMBOLS)

        listing = client.get("/api/watchlist").json()["watchlist"]
        assert len(listing) == len(NIFTY50_SYMBOLS)  # no duplicates


def test_watchlist_response_includes_current_thresholds():
    with _client() as client:
        body = client.get("/api/watchlist").json()
        assert body["thresholds"] == {
            "min_avg_volume": 500000.0,
            "min_atr_pct": 1.0,
            "liquidity_lookback_days": 20,
            "atr_period": 14,
        }


def test_watchlist_row_includes_diagnostic_fields():
    with _client() as client:
        row = client.post("/api/watchlist", json={"tradingsymbol": "RELIANCE"}).json()
        assert row["last_screened_at"] is None
        assert row["last_avg_volume"] is None
        assert row["last_atr_pct"] is None
        assert row["last_decision"] is None
        assert row["last_decision_detail"] is None


def test_watchlist_row_reports_has_open_position():
    """The watchlist's own Position label, independent of the 'active'
    (ActiveInstrument) flag — a symbol can hold an open position from a
    strategy while its WatchlistInstrument row is unrelated/manual."""
    from app.persistence import db as db_module

    db_module.init_db()
    with _client() as client:
        client.post("/api/watchlist", json={"tradingsymbol": "RELIANCE"})
        client.post("/api/watchlist", json={"tradingsymbol": "TCS"})

        listing = client.get("/api/watchlist").json()["watchlist"]
        assert {row["tradingsymbol"]: row["has_open_position"] for row in listing} == {
            "RELIANCE": False,
            "TCS": False,
        }

    with db_module.get_session() as session:
        from tests.test_circuit_breaker import _open_position

        _open_position(session, "RELIANCE", entry_price=100, quantity=1, last_price=100)

    with _client() as client:
        listing = client.get("/api/watchlist").json()["watchlist"]
        assert {row["tradingsymbol"]: row["has_open_position"] for row in listing} == {
            "RELIANCE": True,
            "TCS": False,
        }


def test_selection_status_shape_with_nothing_configured():
    with _client() as client:
        response = client.get("/api/selection/status")
        assert response.status_code == 200
        body = response.json()
        assert body["auto_select_enabled"] is False
        assert body["watchlist_count"] == 0
        assert body["watchlist_enabled_count"] == 0
        assert body["active"] == []
        assert body["last_cycle"] is None


def test_selection_status_reports_active_instruments_and_open_position_flag():
    from app.persistence import db as db_module
    from app.persistence.models import ActiveInstrument
    from tests.test_circuit_breaker import _open_position

    with _client() as client:
        with db_module.get_session() as session:
            session.add(
                ActiveInstrument(
                    instrument_token=111,
                    tradingsymbol="RELIANCE",
                    exchange="NSE",
                    promoted_by_strategy="ema_crossover",
                    last_decision="active",
                    last_decision_detail="ranked #1 of 3 this cycle",
                )
            )
            session.commit()
            _open_position(session, "RELIANCE", entry_price=100, quantity=1, last_price=100)

        body = client.get("/api/selection/status").json()
        assert len(body["active"]) == 1
        assert body["active"][0]["tradingsymbol"] == "RELIANCE"
        assert body["active"][0]["has_open_position"] is True
        assert body["active"][0]["last_decision"] == "active"
        assert body["active"][0]["last_decision_detail"] == "ranked #1 of 3 this cycle"
