from unittest.mock import MagicMock, patch

import httpx
import pytest

from app.alerts import telegram as telegram_module


@pytest.fixture(autouse=True)
def _configured_telegram(monkeypatch):
    """Give every test a known-good token/chat_id; individual tests can
    monkeypatch these back to empty to exercise the "alerts disabled" path."""
    monkeypatch.setattr(telegram_module.settings, "telegram_bot_token", "test-token")
    monkeypatch.setattr(telegram_module.settings, "telegram_chat_id", "12345")
    yield


def test_send_alert_posts_and_returns_true_on_success():
    mock_response = MagicMock()
    mock_response.raise_for_status.return_value = None
    mock_response.json.return_value = {"ok": True}

    with patch("app.alerts.telegram.httpx.post", return_value=mock_response) as mock_post:
        result = telegram_module.send_alert("hello world")

    assert result is True
    mock_post.assert_called_once()
    args, kwargs = mock_post.call_args
    url = args[0]
    assert "test-token" in url
    assert url.startswith("https://api.telegram.org/bot")
    assert url.endswith("/sendMessage")
    assert kwargs["json"] == {"chat_id": "12345", "text": "hello world"}
    assert kwargs["timeout"] == 5


def test_send_alert_returns_false_when_request_raises():
    with patch("app.alerts.telegram.httpx.post", side_effect=httpx.ConnectError("boom")):
        result = telegram_module.send_alert("hello")

    assert result is False


def test_send_alert_returns_false_on_non_2xx_response():
    mock_response = MagicMock()
    mock_response.raise_for_status.side_effect = httpx.HTTPStatusError(
        "Bad Request", request=MagicMock(), response=MagicMock()
    )

    with patch("app.alerts.telegram.httpx.post", return_value=mock_response):
        result = telegram_module.send_alert("hello")

    assert result is False


def test_send_alert_returns_false_when_telegram_reports_not_ok():
    mock_response = MagicMock()
    mock_response.raise_for_status.return_value = None
    mock_response.json.return_value = {"ok": False, "description": "chat not found"}
    mock_response.text = '{"ok": false, "description": "chat not found"}'

    with patch("app.alerts.telegram.httpx.post", return_value=mock_response):
        result = telegram_module.send_alert("hello")

    assert result is False


def test_send_alert_skips_http_call_when_bot_token_missing(monkeypatch):
    monkeypatch.setattr(telegram_module.settings, "telegram_bot_token", "")

    with patch("app.alerts.telegram.httpx.post") as mock_post:
        result = telegram_module.send_alert("hello")

    assert result is False
    mock_post.assert_not_called()


def test_send_alert_skips_http_call_when_chat_id_missing(monkeypatch):
    monkeypatch.setattr(telegram_module.settings, "telegram_chat_id", "")

    with patch("app.alerts.telegram.httpx.post") as mock_post:
        result = telegram_module.send_alert("hello")

    assert result is False
    mock_post.assert_not_called()


def test_alert_trade_entry_formats_message():
    with patch("app.alerts.telegram.send_alert", return_value=True) as mock_send:
        result = telegram_module.alert_trade_entry("ema_crossover", "RELIANCE", "BUY", 10, 2500.5)

    assert result is True
    mock_send.assert_called_once()
    message = mock_send.call_args[0][0]
    assert "ema_crossover" in message
    assert "RELIANCE" in message
    assert "BUY" in message
    assert "10" in message
    assert "2500.5" in message


def test_alert_trade_exit_formats_message():
    with patch("app.alerts.telegram.send_alert", return_value=True) as mock_send:
        result = telegram_module.alert_trade_exit("orb", "TCS", -125.5)

    assert result is True
    mock_send.assert_called_once()
    message = mock_send.call_args[0][0]
    assert "orb" in message
    assert "TCS" in message
    assert "-125.5" in message


def test_alert_circuit_breaker_triggered_formats_message():
    with patch("app.alerts.telegram.send_alert", return_value=True) as mock_send:
        result = telegram_module.alert_circuit_breaker_triggered(-1200.0, 3)

    assert result is True
    mock_send.assert_called_once()
    message = mock_send.call_args[0][0]
    assert "-1200.0" in message
    assert "3" in message


def test_alert_auth_failure_formats_message():
    with patch("app.alerts.telegram.send_alert", return_value=True) as mock_send:
        result = telegram_module.alert_auth_failure("TokenException: invalid token")

    assert result is True
    mock_send.assert_called_once()
    message = mock_send.call_args[0][0]
    assert "TokenException" in message
    assert "invalid token" in message
