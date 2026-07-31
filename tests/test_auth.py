from unittest.mock import MagicMock, patch

import pytest


def test_exchange_and_load_round_trip():
    from app.broker import auth as auth_module

    with patch("app.broker.auth.KiteConnect") as mock_kite_cls:
        mock_kite = MagicMock()
        mock_kite.generate_session.return_value = {"access_token": "fake-token-abc"}
        mock_kite_cls.return_value = mock_kite

        token = auth_module.exchange_request_token("fake-request-token")

    assert token == "fake-token-abc"
    assert auth_module.load_access_token() == "fake-token-abc"


def test_clear_access_token_removes_it():
    from app.broker import auth as auth_module

    with patch("app.broker.auth.KiteConnect") as mock_kite_cls:
        mock_kite = MagicMock()
        mock_kite.generate_session.return_value = {"access_token": "fake-token-abc"}
        mock_kite_cls.return_value = mock_kite
        auth_module.exchange_request_token("fake-request-token")

    auth_module.clear_access_token()
    assert auth_module.load_access_token() is None


def test_load_access_token_returns_none_when_missing():
    from app.broker import auth as auth_module

    assert auth_module.load_access_token() is None


def test_exchange_request_token_wraps_kite_errors():
    from app.broker import auth as auth_module

    with patch("app.broker.auth.KiteConnect") as mock_kite_cls:
        mock_kite = MagicMock()
        mock_kite.generate_session.side_effect = Exception("bad token")
        mock_kite_cls.return_value = mock_kite

        with pytest.raises(auth_module.AuthError):
            auth_module.exchange_request_token("bad-token")


def test_kite_client_reads_persisted_token():
    from app.broker import auth as auth_module
    from app.broker import kite_client

    with patch("app.broker.auth.KiteConnect") as mock_kite_cls:
        mock_kite = MagicMock()
        mock_kite.generate_session.return_value = {"access_token": "fake-token-abc"}
        mock_kite_cls.return_value = mock_kite
        auth_module.exchange_request_token("fake-request-token")

    with patch("app.broker.kite_client.KiteConnect") as mock_kite_cls2:
        mock_kite2 = MagicMock()
        mock_kite_cls2.return_value = mock_kite2
        kite_client.reset_client()

        client = kite_client.get_kite()

        mock_kite2.set_access_token.assert_called_once_with("fake-token-abc")
        assert client is mock_kite2
        assert kite_client.is_authenticated() is True


def test_kite_client_not_authenticated_when_no_token():
    from app.broker import kite_client

    kite_client.reset_client()
    assert kite_client.is_authenticated() is False


def test_exchange_request_token_alerts_on_kite_error():
    from app.broker import auth as auth_module

    with patch("app.broker.auth.KiteConnect") as mock_kite_cls, patch(
        "app.broker.auth.alert_auth_failure"
    ) as mock_alert:
        mock_kite = MagicMock()
        mock_kite.generate_session.side_effect = Exception("bad token")
        mock_kite_cls.return_value = mock_kite

        with pytest.raises(auth_module.AuthError):
            auth_module.exchange_request_token("bad-token")

    mock_alert.assert_called_once()
    assert "bad token" in mock_alert.call_args[0][0]


def test_exchange_request_token_alerts_when_credentials_missing(monkeypatch):
    from app.broker import auth as auth_module

    monkeypatch.setattr(auth_module.settings, "kite_api_key", "")

    with patch("app.broker.auth.alert_auth_failure") as mock_alert:
        with pytest.raises(auth_module.AuthError):
            auth_module.exchange_request_token("irrelevant-token")

    mock_alert.assert_called_once()
