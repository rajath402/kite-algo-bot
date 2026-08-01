from contextlib import contextmanager
from unittest.mock import MagicMock, patch


def _make_factory(page):
    browser = MagicMock()
    browser.new_page.return_value = page
    playwright_obj = MagicMock()
    playwright_obj.chromium.launch.return_value = browser

    @contextmanager
    def factory():
        yield playwright_obj

    return factory, browser


def _configure(monkeypatch):
    monkeypatch.setenv("KITE_LOGIN_ID", "someuser")
    monkeypatch.setenv("KITE_LOGIN_PASSWORD", "somepass")
    monkeypatch.setenv("KITE_TOTP_SECRET", "JBSWY3DPEHPK3PXP")
    import importlib

    import app.config as config_module

    importlib.reload(config_module)


def test_not_configured_is_a_noop_and_never_touches_playwright(monkeypatch):
    from app.broker import headless_login

    factory = MagicMock()
    result = headless_login.run_daily_login(playwright_factory=factory)

    assert result == {"skipped": True, "reason": "not configured"}
    factory.assert_not_called()


def test_selector_stage_failure_alerts_and_never_reaches_exchange(monkeypatch):
    _configure(monkeypatch)
    from app.broker import headless_login

    page = MagicMock()
    page.fill.side_effect = TimeoutError("field not found")
    factory, browser = _make_factory(page)

    with patch("app.broker.headless_login._alert_and_log_failure") as mock_alert, patch(
        "app.broker.auth.exchange_request_token"
    ) as mock_exchange, patch("app.broker.auth.clear_access_token"):
        result = headless_login.run_daily_login(playwright_factory=factory)

    assert result["success"] is False
    assert result["stage"] == "SELECTOR"
    mock_alert.assert_called_once()
    assert mock_alert.call_args[0][0] == "SELECTOR"
    mock_exchange.assert_not_called()
    browser.close.assert_called_once()


def test_credentials_stage_failure(monkeypatch):
    _configure(monkeypatch)
    from app.broker import headless_login

    page = MagicMock()
    page.wait_for_selector.side_effect = TimeoutError("totp field never appeared")
    factory, browser = _make_factory(page)

    with patch("app.broker.headless_login._alert_and_log_failure") as mock_alert, patch(
        "app.broker.auth.exchange_request_token"
    ) as mock_exchange, patch("app.broker.auth.clear_access_token"):
        result = headless_login.run_daily_login(playwright_factory=factory)

    assert result["stage"] == "CREDENTIALS"
    assert mock_alert.call_args[0][0] == "CREDENTIALS"
    mock_exchange.assert_not_called()
    browser.close.assert_called_once()


def test_totp_stage_failure(monkeypatch):
    _configure(monkeypatch)
    from app.broker import headless_login

    page = MagicMock()
    page.wait_for_url.side_effect = TimeoutError("never redirected")
    factory, browser = _make_factory(page)

    with patch("app.broker.headless_login._alert_and_log_failure") as mock_alert, patch(
        "app.broker.auth.exchange_request_token"
    ) as mock_exchange, patch("app.broker.auth.clear_access_token"):
        result = headless_login.run_daily_login(playwright_factory=factory)

    assert result["stage"] == "TOTP"
    assert mock_alert.call_args[0][0] == "TOTP"
    mock_exchange.assert_not_called()
    browser.close.assert_called_once()


def test_flow_stage_failure_when_no_request_token_in_redirect(monkeypatch):
    _configure(monkeypatch)
    from app.broker import headless_login

    page = MagicMock()
    page.url = "https://kite.zerodha.com/connect/finish?status=success"
    factory, browser = _make_factory(page)

    with patch("app.broker.headless_login._alert_and_log_failure") as mock_alert, patch(
        "app.broker.auth.exchange_request_token"
    ) as mock_exchange, patch("app.broker.auth.clear_access_token"):
        result = headless_login.run_daily_login(playwright_factory=factory)

    assert result["stage"] == "FLOW"
    assert mock_alert.call_args[0][0] == "FLOW"
    mock_exchange.assert_not_called()
    browser.close.assert_called_once()


def test_success_path_calls_exchange_reset_and_notify(monkeypatch):
    _configure(monkeypatch)
    from app.broker import headless_login

    page = MagicMock()
    page.url = "https://kite.zerodha.com/connect/finish?request_token=fake-token-123&status=success"
    factory, browser = _make_factory(page)

    with patch("app.broker.auth.clear_access_token") as mock_clear, patch(
        "app.broker.auth.exchange_request_token"
    ) as mock_exchange, patch("app.broker.kite_client.reset_client") as mock_reset, patch(
        "app.runner.notify_auth_refreshed"
    ) as mock_notify, patch(
        "app.broker.headless_login._log_success"
    ) as mock_log_success:
        result = headless_login.run_daily_login(playwright_factory=factory)

    assert result == {"ran": True, "success": True}
    mock_clear.assert_called_once()
    mock_exchange.assert_called_once_with("fake-token-123")
    mock_reset.assert_called_once()
    mock_notify.assert_called_once()
    mock_log_success.assert_called_once()
    browser.close.assert_called_once()
