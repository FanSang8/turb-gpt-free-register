from unittest.mock import Mock

import pytest

from core import roxy_registration as registration


@pytest.fixture
def stuck_password_page(monkeypatch):
    driver = Mock(current_url="https://fixture.test/create-account/password")
    driver.execute_script.side_effect = [
        {"ok": True, "input": Mock(), "button": Mock()},
        {"ok": True, "button": Mock()},
    ]
    monkeypatch.setattr(registration, "_is_email_verification_page", lambda _: False)
    monkeypatch.setattr(registration, "_has_access_token", lambda _: False)
    monkeypatch.setattr(registration, "_is_signup_password_page", lambda _: True)
    monkeypatch.setattr(registration, "_is_login_password_page", lambda _: False)
    monkeypatch.setattr(registration, "_registration_password", lambda: "Test-password123!")
    monkeypatch.setattr(registration, "_human_type_text", Mock())
    monkeypatch.setattr(registration, "_human_click", Mock())
    monkeypatch.setattr(registration, "human_delay", Mock())
    monkeypatch.setattr(registration.time, "sleep", Mock())
    clock = iter(range(1000))
    monkeypatch.setattr(registration.time, "time", lambda: next(clock))
    monkeypatch.setattr(registration, "_password_page_state", lambda _: {"errors": []})
    return driver


@pytest.mark.parametrize("reason", ["submit_unavailable", "JavascriptException: invalid submitter"])
def test_stuck_password_preserves_failed_recovery_and_attempts_once(
    stuck_password_page, monkeypatch, caplog, reason,
):
    resubmit = Mock(return_value={"ok": False, "reason": reason})
    monkeypatch.setattr(registration, "_resubmit_signup_password_form", resubmit)
    with pytest.raises(RuntimeError, match="resubmit=") as error:
        registration._fill_password_page_if_present(stuck_password_page, "fixture@example.test")
    assert reason in str(error.value)
    assert reason in caplog.text
    resubmit.assert_called_once_with(stuck_password_page)


def test_remote_rejection_does_not_resubmit(stuck_password_page, monkeypatch):
    monkeypatch.setattr(
        registration, "_password_page_state",
        lambda _: {"errors": ["Server rejected submission"]},
    )
    resubmit = Mock()
    monkeypatch.setattr(registration, "_resubmit_signup_password_form", resubmit)
    with pytest.raises(RuntimeError, match="Server rejected submission"):
        registration._fill_password_page_if_present(stuck_password_page, "fixture@example.test")
    resubmit.assert_not_called()
