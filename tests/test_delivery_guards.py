"""Local negative tests: identity failures and cancellation must not start HTTP."""
import threading
from unittest.mock import Mock

import pytest
from curl_cffi.requests.exceptions import SSLError as CurlSSLError

import main
from config import push_to_api as cfg
from core import platform_oauth as oauth, registration_service as jobs
from core import registration_output as output, push_to_api as remote


@pytest.fixture(autouse=True)
def offline(monkeypatch):
    monkeypatch.setattr(cfg, "REGISTER_PUSH_ONLY", True)
    monkeypatch.setattr(cfg, "PLATFORM_OAUTH_ENABLED", True)
    monkeypatch.setattr(cfg, "PUSH_API_URL", "https://invalid.example")
    monkeypatch.setattr(cfg, "PUSH_API_TOKEN", "dummy")
    monkeypatch.setattr("core.email_provider.release_email", Mock())
    http = Mock(side_effect=AssertionError("HTTP not allowed"))
    monkeypatch.setattr(remote.requests, "post", http)
    yield http
    http.assert_not_called()


def capture(meta=None):
    output.capture_account(email="test@example.invalid", access_token="dummy",
                           proxy_used=None, email_source="test", platform_oauth=meta)


@pytest.mark.parametrize("url", [
    "https://platform.openai.com/auth/callback?state=wrong&code=test",
    "https://platform.openai.com/auth/callback?state=ok&state=other&code=test",
    "https://other.invalid/auth/callback?state=ok&code=test",
    "https://user@platform.openai.com/auth/callback?state=ok&code=test",
])
def test_security_errors_not_timeouts(url):
    with pytest.raises(oauth.OAuthSecurityError) as caught:
        oauth.extract_platform_callback_code(url, "ok")
    assert oauth.oauth_error_metadata(caught.value)["failure_kind"] == "security"


@pytest.mark.parametrize("make_error,kind", [
    (lambda: oauth.OAuthDeadlineExceeded("deadline"), "timeout"),
    (lambda: TimeoutError("deadline"), "timeout"),
    (lambda: CurlSSLError("TLS wrong version"), "transport"),
    (lambda: oauth.OAuthSecurityError("timeout"), "security"),
    (lambda: oauth.PlatformOAuthError("timeout"), "other"),
    (lambda: RuntimeError("timeout"), "other"),
])
def test_classification_uses_type_not_untrusted_text(make_error, kind):
    assert oauth.oauth_error_metadata(make_error())["failure_kind"] == kind


@pytest.mark.parametrize("meta", [
    None,
    {"status": "failed", "ok": False, "message": "timeout"},
    {"status": "failed", "ok": False, "failure_kind": "other"},
    {"status": "failed", "ok": False, "failure_kind": "security"},
    {"status": "success", "ok": True, "has_refresh_token": False},
])
def test_unconfirmed_authorization_never_sends(monkeypatch, meta):
    send = Mock(return_value={"ok": True, "status": "success", "message": "unexpected"})
    monkeypatch.setattr(remote, "push_account", send)
    with output.registration_output() as ctx:
        capture(meta)
        result = output.deliver_registration({"success": True}, ctx)
    send.assert_not_called()
    assert result["push"]["status"] == "skipped"
    assert result["success"] is False
    assert "未推送" in result["error"]
    assert not ctx.account


def test_transport_failure_falls_back_to_websession_at(monkeypatch):
    send = Mock(return_value={"ok": True, "status": "success", "message": "added=1"})
    monkeypatch.setattr(remote, "push_account", send)
    release = Mock()
    monkeypatch.setattr("core.email_provider.release_email", release)
    failure = oauth.oauth_error_metadata(CurlSSLError("TLS wrong version"))
    with output.registration_output() as ctx:
        capture(failure)
        result = output.deliver_registration({"success": True}, ctx)

    send.assert_called_once()
    kwargs = send.call_args.kwargs
    assert kwargs["access_token"] == "dummy"
    assert kwargs["refresh_token"] is None
    assert kwargs["id_token"] is None
    assert result["success"] is True
    assert result["platform_oauth"]["failure_kind"] == "transport"


@pytest.mark.parametrize("ephemeral", [True, False])
def test_final_identity_failure_overrides_checkpoint(monkeypatch, ephemeral):
    monkeypatch.setattr(cfg, "REGISTER_PUSH_ONLY", ephemeral)
    with output.registration_output() as ctx:
        capture({"status": "failed", "failure_kind": "timeout", "ok": False})
        denied = oauth.oauth_error_metadata(oauth.OAuthSecurityError("identity"))
        result = output.deliver_registration({"success": False, "platform_oauth": denied}, ctx)
    assert not result["success"]
    assert "安全校验失败" in result["error"]


def test_stop_exception_after_capture_not_cleanup(monkeypatch):
    def stopped(**kw):
        capture()
        raise jobs.StopRequested("stop")
    monkeypatch.setattr(main, "_run_registration", stopped)
    deliver = Mock(return_value={})
    monkeypatch.setattr(output, "deliver_registration", deliver)
    with pytest.raises(jobs.StopRequested) as caught:
        main.run_registration(None, "Test")
    assert caught.value.registration_success is True
    deliver.assert_not_called()
    assert not output.ephemeral_registration()


@pytest.mark.parametrize("status", ["stopping", "stopped", "cancelled"])
def test_db_stop_blocks_delivery(monkeypatch, status):
    monkeypatch.setattr(jobs._THREAD_CTX, "job_id", 891, raising=False)
    monkeypatch.setattr(jobs.db, "get_job", lambda job_id: {"status": status})
    monkeypatch.setattr(cfg, "PLATFORM_OAUTH_ENABLED", False)
    send = Mock(return_value={"ok": True, "status": "success", "message": "unexpected"})
    monkeypatch.setattr(remote, "push_account", send)
    with pytest.raises(jobs.StopRequested), output.registration_output() as ctx:
        capture()
        output.deliver_registration({}, ctx)
    send.assert_not_called()
    assert not ctx.account


def test_local_stop_during_status_read(monkeypatch):
    event = threading.Event()
    monkeypatch.setitem(jobs._STOP_EVENTS, 892, event)
    def stale(job_id):
        event.set()
        return {"status": "running"}
    monkeypatch.setattr(jobs.db, "get_job", stale)
    assert jobs.is_stop_requested(892)


def test_stop_during_request_preparation(monkeypatch):
    monkeypatch.setattr(cfg, "PLATFORM_OAUTH_ENABLED", False)
    event = threading.Event()
    monkeypatch.setattr(jobs._THREAD_CTX, "job_id", 893, raising=False)
    monkeypatch.setitem(jobs._STOP_EVENTS, 893, event)
    monkeypatch.setattr(jobs.db, "get_job", lambda job_id: {"status": "running"})
    original = remote.validate_push_config
    def stop_before_transport():
        url = original()
        event.set()
        return url
    monkeypatch.setattr(remote, "validate_push_config", stop_before_transport)
    with pytest.raises(jobs.StopRequested), output.registration_output() as ctx:
        capture()
        output.deliver_registration({}, ctx)
    assert not ctx.account


@pytest.mark.parametrize("in_flight", [False, True])
def test_worker_stop_boundary(monkeypatch, tmp_path, in_flight):
    from contextlib import nullcontext
    from core import db
    monkeypatch.setattr(db, "_SQLITE_PATH", tmp_path / "jobs.sqlite3")
    monkeypatch.setattr(db, "_SQLITE_READY", False)
    monkeypatch.setattr(db, "_SQLITE_READY_PATH", None)
    monkeypatch.setattr(db, "_DATA_DIR", tmp_path)
    monkeypatch.setattr(db, "_LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr(cfg, "PLATFORM_OAUTH_ENABLED", False)
    monkeypatch.setattr(jobs, "_JobLogContext", lambda _: nullcontext())
    monkeypatch.setattr(jobs, "_prepare_registration_args",
                        lambda: ("test@example.invalid", "Test", "2000-01-01"))
    recycle = Mock()
    monkeypatch.setattr(jobs, "_release_unconsumed_job_email", recycle)
    job = db.create_job("test")

    def register(**kwargs):
        capture()
        if not in_flight:
            assert jobs.request_stop_job(job["id"])["state"] == "stopping"
        return {"success": True, "email": "test@example.invalid"}

    def transport(*args, **kwargs):
        assert jobs.request_stop_job(job["id"])["state"] == "stopping"
        response = Mock(status_code=200)
        response.json.return_value = {"ok": True}
        return response

    sent = Mock(side_effect=transport)
    monkeypatch.setattr(remote.requests, "post", sent)
    monkeypatch.setattr(main, "_run_registration", register)
    jobs._run_one_job(job["id"], job["log_file"])
    row = db.get_job(job["id"])
    assert row["status"] == "stopped"
    assert row["registration_success"] is True
    recycle.assert_not_called()
    assert sent.call_count == int(in_flight)
    if in_flight:
        assert row["push"]["status"] == "success"
    else:
        assert not row.get("push")
