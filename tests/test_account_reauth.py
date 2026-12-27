"""重新授权队列的离线回归：原邮箱、新 OAuth 令牌、推送和失败状态。"""
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from config import push_to_api as push_cfg
from core import account_reauth_service as service
from core import db


EMAIL = "user@icloud.com"
PASSWORD = "saved-registration-password"


class ImmediateExecutor:
    def __init__(self):
        self.results = []

    def submit(self, fn, *args, **kwargs):
        self.results.append(fn(*args, **kwargs))
        return Mock()


@pytest.fixture(autouse=True)
def isolated_reauth(tmp_path, monkeypatch):
    path = tmp_path / "reauth.sqlite3"
    monkeypatch.setattr(db, "_SQLITE_PATH", path)
    monkeypatch.setattr(db, "_DEFAULT_SQLITE_PATH", path)
    monkeypatch.setattr(db, "_SQLITE_READY", False)
    monkeypatch.setattr(db, "_SQLITE_READY_PATH", None)
    monkeypatch.setattr(db, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(push_cfg, "PUSH_API_URL", "https://receiver.example/api/accounts")
    monkeypatch.setattr(push_cfg, "PLATFORM_OAUTH_ENABLED", True)


def seed_account(*, email_source="remail", with_token=True):
    extra = {
        "registration_stage": "password_registered" if not with_token else "complete",
        "registration_password": PASSWORD,
        "refresh_token": "old-refresh-token",
        "id_token": "old-id-token",
        "platform_oauth": {
            "status": "success", "ok": True, "has_refresh_token": True,
        },
        "email_service": {
            "source": "remail", "email": EMAIL,
            "service_token": "saved-service-token", "order_no": "saved-order",
        },
        "historical": "keep-me",
    }
    return db.insert_account(
        email=EMAIL,
        access_token="old-access-token" if with_token else "",
        totp_secret="JBSWY3DPEHPK3PXP",
        email_source=email_source,
        proxy_used="http://old-proxy.example:8080",
        extra=extra,
    )


def run_reauth(account_id, monkeypatch, *, login=None, oauth=None, push=None, restore=None,
               proxy_target="http://new-proxy.example:9090"):
    session = SimpleNamespace(proxy_target=proxy_target, _last_email_otp="123456")
    session_info = {
        "accessToken": "fresh-web-at",
        "user": {"email": EMAIL, "id": "user-fresh", "name": "Fresh Name"},
        "account": {"planType": "plus"},
        "expires": "2027-01-01T00:00:00Z",
    }
    login = login or Mock(return_value=(session, session_info))
    if oauth is None:
        oauth = Mock(return_value={
            "access_token": "fresh-platform-at",
            "refresh_token": "fresh-platform-rt",
            "id_token": "fresh-platform-id",
            "account_id": "acct-fresh",
        })
    push = push or Mock(return_value={"ok": True, "status": "success", "message": "added=1"})
    restore = restore or Mock(return_value=SimpleNamespace(email=EMAIL))
    monkeypatch.setattr(service, "_login_with_retry", login)
    monkeypatch.setattr("core.remail_client.restore_account_context", restore)
    monkeypatch.setattr("core.platform_oauth.authorize_platform_in_protocol_session", oauth)
    monkeypatch.setattr(service, "push_account", push)
    monkeypatch.setattr("core.session.close_browser_session", Mock())
    executor = ImmediateExecutor()
    queued = service.enqueue_account_reauth(
        account_id=account_id, executor=executor, return_future=True,
    )
    return queued, executor.results[0], {
        "login": login, "oauth": oauth, "push": push, "restore": restore,
        "session": session, "session_info": session_info,
    }


def test_reauth_uses_original_mailbox_relogs_oauth_pushes_and_updates_account(monkeypatch):
    account_id = seed_account()
    acquire = Mock(side_effect=AssertionError("must not allocate another mailbox"))
    pick = Mock(side_effect=AssertionError("must not buy another Remail order"))
    monkeypatch.setattr("core.email_provider.acquire_email", acquire)
    monkeypatch.setattr("core.remail_client.pick_account", pick)

    queued, result, calls = run_reauth(account_id, monkeypatch)

    assert queued["accepted"] is True
    assert result["ok"] is True
    calls["restore"].assert_called_once_with(EMAIL)
    calls["login"].assert_called_once_with(EMAIL, "remail")
    calls["oauth"].assert_called_once()
    assert calls["oauth"].call_args.args == (calls["session"], EMAIL)
    assert calls["oauth"].call_args.kwargs["excluded_otp_codes"] == {"123456"}
    calls["push"].assert_called_once_with(
        email=EMAIL,
        access_token="fresh-platform-at",
        refresh_token="fresh-platform-rt",
        id_token="fresh-platform-id",
        proxy_used="http://new-proxy.example:9090",
        source_type="outlook_external",
    )
    acquire.assert_not_called()
    pick.assert_not_called()

    saved = db.get_account(account_id)
    extra = service._extra(saved)
    assert saved["access_token"] == "fresh-platform-at"
    assert saved["reauth_status"] == "success"
    assert saved["reauth_ok"] is True
    assert saved["reauth_message"] == "已重新登录并完成 platform OAuth，并推送成功"
    assert saved["reauth_push_status"] == "success"
    assert saved["reauth_error"] is None
    assert saved["user_name"] == "Fresh Name"
    assert saved["plan_type"] == "plus"
    assert extra["refresh_token"] == "fresh-platform-rt"
    assert extra["id_token"] == "fresh-platform-id"
    assert extra["platform_oauth"]["has_refresh_token"] is True
    assert extra["registration_password"] == PASSWORD
    assert extra["email_service"]["order_no"] == "saved-order"
    assert extra["historical"] == "keep-me"


def test_reauth_oauth_failure_does_not_push_or_replace_old_tokens(monkeypatch):
    account_id = seed_account()
    push = Mock(side_effect=AssertionError("must not push without fresh OAuth"))
    oauth = Mock(side_effect=RuntimeError("callback timeout"))

    queued, result, calls = run_reauth(account_id, monkeypatch, oauth=oauth, push=push)

    assert queued["accepted"] is True
    assert result["ok"] is False
    assert "platform OAuth 未成功" in result["error"]
    push.assert_not_called()
    saved = db.get_account(account_id)
    extra = service._extra(saved)
    assert saved["access_token"] == "old-access-token"
    assert saved["reauth_status"] == "failed"
    assert saved["reauth_ok"] is False
    assert saved["reauth_push_status"] == "skipped"
    assert extra["refresh_token"] == "old-refresh-token"
    assert extra["id_token"] == "old-id-token"
    assert extra["registration_password"] == PASSWORD


def test_reauth_direct_session_does_not_reuse_old_push_proxy(monkeypatch):
    account_id = seed_account()

    queued, result, calls = run_reauth(account_id, monkeypatch, proxy_target="")

    assert queued["accepted"] is True
    assert result["ok"] is True
    assert calls["push"].call_args.kwargs["proxy_used"] == ""


def test_reauth_push_failure_keeps_fresh_tokens_and_marks_failed(monkeypatch):
    account_id = seed_account()
    push = Mock(return_value={"ok": False, "status": "failed", "message": "HTTP 503"})

    queued, result, _ = run_reauth(account_id, monkeypatch, push=push)

    assert queued["accepted"] is True
    assert result["ok"] is False
    assert "推送失败" in result["error"]
    saved = db.get_account(account_id)
    extra = service._extra(saved)
    assert saved["access_token"] == "fresh-platform-at"
    assert saved["reauth_status"] == "failed"
    assert saved["reauth_push_status"] == "failed"
    assert saved["reauth_push_message"] == "HTTP 503"
    assert extra["refresh_token"] == "fresh-platform-rt"
    assert extra["id_token"] == "fresh-platform-id"


@pytest.mark.parametrize("case", ["missing_source", "remail_context_missing"])
def test_reauth_never_guesses_provider_or_allocates_replacement_mailbox(monkeypatch, case):
    account_id = seed_account(email_source=None if case == "missing_source" else "remail")
    login = Mock(side_effect=AssertionError("must not attempt login without original mailbox context"))
    acquire = Mock(side_effect=AssertionError("must not allocate a replacement mailbox"))
    pick = Mock(side_effect=AssertionError("must not buy a replacement Remail order"))
    restore = Mock(return_value=None)
    monkeypatch.setattr("core.email_provider.acquire_email", acquire)
    monkeypatch.setattr("core.remail_client.pick_account", pick)

    queued, result, _ = run_reauth(
        account_id, monkeypatch, login=login,
        restore=restore,
    )

    assert queued["accepted"] is True
    assert result["ok"] is False
    assert "原" in result["error"] or "邮箱来源" in result["error"]
    login.assert_not_called()
    acquire.assert_not_called()
    pick.assert_not_called()
    saved = db.get_account(account_id)
    assert saved["access_token"] == "old-access-token"
    assert saved["reauth_status"] == "failed"
    assert service._extra(saved)["registration_password"] == PASSWORD


def test_reauth_rejects_unfinished_registration_before_queueing(monkeypatch):
    account_id = seed_account(with_token=False)
    login = Mock(side_effect=AssertionError("unfinished registration must use resume flow"))
    monkeypatch.setattr(service, "_login_with_retry", login)

    result = service.enqueue_account_reauth(account_id=account_id)

    assert result["accepted"] is False
    assert "继续注册" in result["error"]
    login.assert_not_called()
    saved = db.get_account(account_id)
    assert not saved.get("reauth_status")


def test_reauth_claim_blocks_conflicting_tasks_and_recovers_interrupted_state():
    account_id = seed_account()
    assert db.claim_account_reauth(account_id, run_id="run-one") is True
    assert db.claim_account_reauth(account_id, run_id="run-two") is False
    assert db.claim_account_live_check(account_id) is False
    assert db.claim_account_email_change(account_id, "outlook") is False
    assert db.claim_account_totp_setup(account_id) is False

    assert db.recover_interrupted_reauths() == 1
    recovered = db.get_account(account_id)
    assert recovered["reauth_status"] == "failed"
    assert "重启" in recovered["reauth_error"]
    assert recovered["access_token"] == "old-access-token"
    assert recovered["reauth_ok"] is False


def test_reauth_endpoint_queues_account(monkeypatch):
    from webui.app import create_app

    account_id = seed_account()
    enqueue = Mock(return_value={
        "accepted": True, "status": "queued", "account_id": account_id, "email": EMAIL,
    })
    monkeypatch.setattr(service, "enqueue_account_reauth", enqueue)
    client = create_app(auth_code="test-auth").test_client()
    response = client.post(
        f"/api/accounts/{account_id}/reauth",
        headers={"X-Auth-Code": "test-auth"},
    )
    assert response.status_code == 202
    assert response.get_json()["started"] is True
    enqueue.assert_called_once_with(account_id=account_id, trigger="manual")


def test_reauth_error_redaction_masks_otp_and_credentials():
    message = (
        "等待 platform OAuth 新验证码超时: 123456 "
        "proxy=https://user:secret@proxy.example:8080 token=short-secret "
        "Bearer bearer-secret"
    )

    redacted = service._redact(message)

    assert "123456" not in redacted
    assert "user:secret" not in redacted
    assert "short-secret" not in redacted
    assert "bearer-secret" not in redacted
    assert "<otp>" in redacted
