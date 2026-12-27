"""接收端 OAuth bridge 的离线回归：start/finish 请求、回调提交和交付分流。"""
from unittest.mock import Mock

import pytest

from config import push_to_api as cfg
from core import push_to_api, registration_output, receiver_oauth_bridge as bridge


@pytest.fixture(autouse=True)
def receiver_config(monkeypatch):
    monkeypatch.setattr(cfg, "PUSH_API_URL", "https://receiver.example/api/accounts")
    monkeypatch.setattr(cfg, "PUSH_API_TOKEN", "test-admin-key")
    monkeypatch.setattr(cfg, "PUSH_API_VERIFY_TLS", True)
    monkeypatch.setattr(cfg, "PLATFORM_OAUTH_ENABLED", True)
    monkeypatch.setattr(cfg, "REGISTER_PUSH_ONLY", True)


def response(body, status=200):
    result = Mock(status_code=status, text="")
    result.json.return_value = body
    return result


def test_start_oauth_posts_email_hint_and_returns_receiver_grant(monkeypatch):
    post = Mock(return_value=response({
        "session_id": "sid-1",
        "authorize_url": "https://auth.openai.com/api/accounts/authorize?state=s1&code_challenge=c1",
        "expires_in": "600",
    }))
    monkeypatch.setattr(push_to_api.requests, "post", post)

    result = push_to_api.start_oauth("user@icloud.com")

    assert result["ok"] is True
    assert result["session_id"] == "sid-1"
    assert result["authorize_url"].startswith("https://auth.openai.com/api/accounts/authorize?")
    assert post.call_args.args[0] == "https://receiver.example/api/accounts/oauth/start"
    assert post.call_args.kwargs["json"] == {"email_hint": "user@icloud.com"}
    assert post.call_args.kwargs["headers"]["Authorization"] == "Bearer test-admin-key"
    assert post.call_args.kwargs["allow_redirects"] is False


def test_start_oauth_rejects_unexpected_authorize_host(monkeypatch):
    monkeypatch.setattr(push_to_api.requests, "post", Mock(return_value=response({
        "session_id": "sid-1",
        "authorize_url": "https://evil.example/api/accounts/authorize",
    })))

    result = push_to_api.start_oauth("user@icloud.com")

    assert result["ok"] is False
    assert "授权链接无效" in result["message"]


def test_finish_oauth_submits_callback_and_uses_import_warning_parser(monkeypatch):
    callback = "https://platform.openai.com/auth/callback?code=abc&state=s1"
    post = Mock(return_value=response({
        "added": 1, "skipped": 0, "refreshed": 0,
        "errors": [{"error": "quota check failed"}],
    }))
    monkeypatch.setattr(push_to_api.requests, "post", post)

    result = push_to_api.finish_oauth("sid-1", callback)

    assert result["ok"] is True
    assert result["status"] == "success"
    assert "后续检查警告=1" in result["message"]
    assert post.call_args.args[0] == "https://receiver.example/api/accounts/oauth/finish"
    assert post.call_args.kwargs["json"] == {"session_id": "sid-1", "callback": callback}


def test_browser_bridge_waits_for_receiver_import_before_success(monkeypatch):
    callback = "https://platform.openai.com/auth/callback?code=abc&state=s1"
    start = Mock(return_value={
        "ok": True, "status": "success", "session_id": "sid-1",
        "authorize_url": "https://auth.openai.com/api/accounts/authorize?state=s1",
    })
    capture = Mock(return_value=callback)
    finish = Mock(return_value={"ok": True, "status": "success", "message": "added=1"})
    monkeypatch.setattr(bridge, "start_oauth", start)
    monkeypatch.setattr(bridge, "_capture_callback_selenium", capture)
    monkeypatch.setattr(bridge, "finish_oauth", finish)

    result = bridge.run_receiver_oauth_in_selenium(
        object(), "user@icloud.com", password="saved-password",
        email_source="remail", excluded_otp_codes={"123456"},
    )

    assert result["ok"] is True
    assert result["delivery"] == "receiver_oauth"
    assert result["has_refresh_token"] is True
    assert result["receiver_import"]["message"] == "added=1"
    start.assert_called_once_with("user@icloud.com")
    capture.assert_called_once()
    finish.assert_called_once_with("sid-1", callback)


def test_selenium_capture_logs_in_with_saved_password_and_original_mailbox_otp(monkeypatch):
    from core import platform_oauth, roxy_registration

    state = {
        "url": "https://auth.openai.com/log-in/password",
        "callback": "",
        "submitted": [],
        "otp_after_ts": None,
    }

    class Driver:
        @property
        def current_url(self):
            return state["url"]

        def get(self, url):
            state["url"] = "https://auth.openai.com/log-in/password"

    callback = "https://platform.openai.com/auth/callback?code=code-1&state=state-1"
    monkeypatch.setattr(platform_oauth, "_callback_from_selenium", lambda driver: state["callback"])
    monkeypatch.setattr(platform_oauth, "_normalize_flow_url", lambda url: url)
    monkeypatch.setattr(platform_oauth, "_url_for_log", lambda url: url.split("?", 1)[0])
    monkeypatch.setattr(platform_oauth, "_is_oauth_consent_page", lambda url: False)
    monkeypatch.setattr(
        platform_oauth, "_is_email_verification_page_selenium",
        lambda driver, url: url.endswith("/email-verification"),
    )
    monkeypatch.setattr(platform_oauth, "_click_oauth_continue_selenium", lambda driver: False)
    monkeypatch.setattr(roxy_registration, "_is_signup_password_page", lambda driver: False)
    monkeypatch.setattr(
        roxy_registration, "_is_login_password_page",
        lambda driver: state["url"].endswith("/log-in/password"),
    )

    def submit_password(driver, selectors, value, *, label):
        state["submitted"].append(("password", value, label))
        state["url"] = "https://auth.openai.com/email-verification"
        return True

    monkeypatch.setattr(bridge, "_submit_selenium_value", submit_password)

    def wait_otp(email, *, after_ts, used_codes, deadline, email_source=None):
        state["otp_after_ts"] = after_ts
        state["otp_used_before"] = set(used_codes)
        state["otp_source"] = email_source
        return "654321"

    monkeypatch.setattr(platform_oauth, "_wait_for_oauth_otp", wait_otp)

    def submit_otp(driver, code):
        state["submitted"].append(("otp", code, None))
        state["callback"] = callback
        return True

    monkeypatch.setattr(platform_oauth, "_fill_and_submit_oauth_otp_selenium", submit_otp)
    monkeypatch.setattr(platform_oauth, "_wait_after_oauth_otp_selenium", lambda driver, deadline: True)
    monkeypatch.setattr(bridge.time, "sleep", lambda *_: None)

    result = bridge._capture_callback_selenium(
        Driver(), "user@icloud.com", "https://auth.openai.com/api/accounts/authorize?state=state-1",
        password="saved-password", email_source="remail", totp_secret=None,
        excluded_otp_codes={"123456"}, timeout=30,
    )

    assert result == callback
    assert state["submitted"] == [
        ("password", "saved-password", "receiver_oauth_password"),
        ("otp", "654321", None),
    ]
    assert state["otp_used_before"] == {"123456"}
    assert state["otp_source"] == "remail"


def test_receiver_oauth_delivery_does_not_push_websession_token_again(monkeypatch):
    send = Mock(side_effect=AssertionError("must not call /api/accounts after oauth/finish"))
    monkeypatch.setattr(push_to_api, "push_account", send)
    monkeypatch.setattr("core.email_provider.release_email", Mock())
    metadata = {
        "status": "success", "ok": True, "message": "added=1",
        "delivery": "receiver_oauth", "has_refresh_token": True,
        "receiver_import": {"ok": True, "status": "success", "message": "added=1"},
    }

    with registration_output.registration_output() as output:
        registration_output.capture_account(
            email="user@icloud.com", access_token="web-session-at",
            email_source="remail", proxy_used="http://proxy.example",
            platform_oauth=metadata,
        )
        result = registration_output.deliver_registration({"success": True}, output)

    assert result["success"] is True
    assert result["registration_success"] is True
    assert result["push"] == {"ok": True, "status": "success", "message": "added=1"}
    assert result["platform_oauth"]["delivery"] == "receiver_oauth"
    send.assert_not_called()


def test_receiver_oauth_failure_blocks_fallback_push(monkeypatch):
    send = Mock(side_effect=AssertionError("must not push web token after receiver OAuth failure"))
    monkeypatch.setattr(push_to_api, "push_account", send)
    monkeypatch.setattr("core.email_provider.release_email", Mock())
    metadata = {
        "status": "failed", "ok": False, "message": "OAuth state mismatch",
        "delivery": "receiver_oauth", "failure_kind": "other",
        "receiver_import": {
            "ok": False, "status": "failed", "message": "OAuth state mismatch",
        },
    }

    with registration_output.registration_output() as output:
        registration_output.capture_account(
            email="user@icloud.com", access_token="web-session-at",
            email_source="remail", proxy_used="http://proxy.example",
            platform_oauth=metadata,
        )
        result = registration_output.deliver_registration({"success": True}, output)

    assert result["success"] is False
    assert result["push"]["status"] == "failed"
    assert "OAuth state mismatch" in result["error"]
    send.assert_not_called()
