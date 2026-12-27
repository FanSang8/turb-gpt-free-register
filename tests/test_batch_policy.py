"""Configuration-only tests. No browser, real jobs or external requests."""
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock
import runpy

import pytest

from config import batch_policy as policy, env_loader, push_to_api as cfg
from core import registration_service as svc
from webui import config_editor

KEY = "PLATFORM_OAUTH_ENABLED"
LEGACY = "REGISTER_" + KEY


@pytest.fixture
def isolated_env(monkeypatch, tmp_path):
    path = tmp_path / ".env"
    path.touch()
    monkeypatch.setattr(env_loader, "_ENV_PATH", path)
    monkeypatch.delenv(KEY, raising=False)
    monkeypatch.delenv(LEGACY, raising=False)
    return path


def check_setting(expected):
    ui = {item["key"]: item["value"] for item in config_editor.get_config()}
    assert ui[KEY] is expected
    assert runpy.run_path(str(Path(cfg.__file__)))[KEY] is expected


@pytest.mark.parametrize("key,legacy,expected", [
    (None, None, False), (None, "true", True), ("", "true", True),
    ("false", "true", False), ("true", "false", True), ("invalid", None, False),
])
def test_legacy_precedence(isolated_env, monkeypatch, key, legacy, expected):
    if key is not None:
        monkeypatch.setenv(KEY, key)
    if legacy is not None:
        monkeypatch.setenv(LEGACY, legacy)
    check_setting(expected)


def test_ui_save_wins_over_legacy(isolated_env, monkeypatch):
    monkeypatch.setenv(LEGACY, "true")
    monkeypatch.setenv(KEY, "")
    for setting in (False, True, False):
        config_editor.update_config({KEY: setting})
        check_setting(setting)


@pytest.mark.parametrize("initial", [False, True])
@pytest.mark.parametrize("grouped", [False, True], ids=["plain", "webui-batch"])
def test_queue_keeps_submission_setting_across_batches(monkeypatch, initial, grouped):
    queue = []
    def submit(fn, *args):
        queue.append((fn, args))
        # Change while the first batch is still being submitted.
        monkeypatch.setattr(cfg, KEY, not initial)
    executor = Mock(submit=submit)
    monkeypatch.setattr(svc, "get_executor", lambda **kw: executor)
    monkeypatch.setattr(svc, "get_executor_workers", lambda: 1)
    monkeypatch.setattr(svc.db, "create_jobs", lambda count, **kw: [
        {"id": i, "log_file": "unused"} for i in range(count)])
    monkeypatch.setattr(svc.db, "get_jobs_by_ids", lambda ids: [])
    monkeypatch.setattr(svc, "_run_one_job", lambda *args: policy.oauth_enabled())
    monkeypatch.setattr(cfg, KEY, initial)
    submit_jobs = svc.submit_registration
    if grouped:
        def create_batch(count, **kw):
            return {"id": 7}, svc.db.create_jobs(count=count)
        monkeypatch.setattr(svc.db, "create_registration_batch", create_batch)
        monkeypatch.setattr(svc.db, "get_registration_batch", lambda batch_id: {"id": batch_id})
        submit_jobs = svc.submit_registration_batch
    submit_jobs(count=2, email_source="mock")
    submit_jobs(count=1, email_source="mock")
    with ThreadPoolExecutor(max_workers=1) as pool:
        values = [pool.submit(fn, *args).result() for fn, args in queue]
        assert pool.submit(policy.oauth_enabled).result() is not initial
    assert values == [initial, initial, not initial]


def test_policy_restored_after_error(monkeypatch):
    monkeypatch.setattr(cfg, KEY, False)
    def fail():
        assert not policy.oauth_enabled()
        raise RuntimeError("sample")
    task = policy.bind_batch_policy(fail)
    monkeypatch.setattr(cfg, KEY, True)
    with pytest.raises(RuntimeError, match="sample"):
        task()
    assert policy.oauth_enabled()


def test_bulk_resume_uses_one_setting(monkeypatch):
    seen = []
    def resume(account_id, **kwargs):
        seen.append(policy.oauth_enabled())
        monkeypatch.setattr(cfg, KEY, True)
        return {"ok": True, "created": True, "job": {"id": account_id}}
    monkeypatch.setattr(cfg, KEY, False)
    monkeypatch.setattr(svc, "submit_registration_resume", resume)
    assert svc.submit_registration_resume_bulk([11, 12])["created_count"] == 2
    assert seen == [False, False]


@pytest.mark.parametrize("parallel", [False, True])
def test_cli_batch_uses_one_setting(monkeypatch, parallel):
    import main
    seen = []
    def item(*args):
        seen.append(policy.oauth_enabled())
        monkeypatch.setattr(cfg, KEY, False)
        return {"success": True}
    monkeypatch.setattr(cfg, KEY, True)
    monkeypatch.setattr(main, "run_one_batch_item", item)
    if parallel:
        main.run_parallel_batch(3, workers=1, delay=0, continue_on_fail=True)
    else:
        main.run_serial_batch(3, delay=0, continue_on_fail=True)
    assert seen == [True] * 3
    assert not policy.oauth_enabled()
