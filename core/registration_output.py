"""Keep delivery credentials within one registration call, never in job history."""
from __future__ import annotations

import logging
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

from config import push_to_api as _cfg

logger = logging.getLogger(__name__)


@dataclass
class RegistrationOutput:
    ephemeral: bool
    account: dict = field(default_factory=dict)


_CURRENT: ContextVar[RegistrationOutput | None] = ContextVar("registration_output", default=None)


def ephemeral_registration() -> bool:
    current = _CURRENT.get()
    return bool(current and current.ephemeral)


@contextmanager
def registration_output():
    from core.registration_service import StopRequested

    output = RegistrationOutput(bool(_cfg.REGISTER_PUSH_ONLY))
    marker = _CURRENT.set(output)
    try:
        yield output
    except StopRequested as exc:
        # A stopped, already-created account must not be recycled as unused.
        if output.account.get("access_token") and output.account.get("email"):
            exc.registration_success = True
        raise
    finally:
        output.account.clear()
        _CURRENT.reset(marker)


def capture_account(
    *,
    email,
    access_token,
    email_source,
    proxy_used,
    refresh_token=None,
    id_token=None,
    totp_secret=None,
    platform_oauth=None,
) -> bool:
    output = _CURRENT.get()
    if output is None:
        return False
    updates = {
        "email": email,
        "access_token": access_token,
        "email_source": email_source,
        "proxy_used": proxy_used,
    }
    for key, value in (
        ("refresh_token", refresh_token),
        ("id_token", id_token),
        ("totp_secret", totp_secret),
    ):
        if value is not None and str(value).strip():
            updates[key] = value
    if isinstance(platform_oauth, dict):
        updates["platform_oauth"] = dict(platform_oauth)
    output.account.update(updates)
    return output.ephemeral


def deliver_registration(result: dict, output: RegistrationOutput) -> dict:
    """Deliver after the browser closes; preserve registration and push outcomes separately."""
    from core.registration_service import StopRequested, check_stop_requested
    from core.push_to_api import push_account
    from core.email_provider import release_email, resolve_email_source
    from core.platform_oauth import oauth_rt_required, oauth_rt_satisfied

    check_stop_requested()
    account = output.account
    token = account.get("access_token") or result.get("access_token")
    email = account.get("email") or result.get("email")
    if not token or not email:
        return result
    source = account.get("email_source") or resolve_email_source(email)
    refresh_token = str(account.get("refresh_token") or "").strip()
    id_token = str(account.get("id_token") or "").strip()
    reported = result.get("platform_oauth")
    oauth_meta = account.get("platform_oauth")
    if isinstance(oauth_meta, dict):
        result["platform_oauth"] = dict(oauth_meta)
    result["registration_success"] = True

    if isinstance(oauth_meta, dict) and oauth_meta.get("delivery") == "receiver_oauth":
        oauth_required = oauth_rt_required()
        oauth_ok = (not oauth_required) or oauth_rt_satisfied(oauth_meta)
        imported = oauth_meta.get("receiver_import")
        if oauth_ok and isinstance(imported, dict):
            push = dict(imported)
        else:
            reason = str(oauth_meta.get("message") or "接收端 OAuth 未完成")
            push = {
                "ok": False,
                "status": "failed" if isinstance(imported, dict) else "skipped",
                "message": reason[:500],
            }
        result["push"] = push
        logger.info("[Push] %s: %s (%s)", email, push.get("status"), push.get("message"))
        if output.ephemeral:
            succeeded = oauth_ok and push.get("ok") is True and push.get("status") == "success"
            result["success"] = succeeded
            result["error"] = None if succeeded else f"注册成功，OAuth 导入失败: {push.get('message')}"
            try:
                release_email(email, status="used", note=f"接收端 OAuth: {push.get('message')}")
            except Exception:
                logger.warning("[Push] 邮箱结算失败，重启后按任务记录恢复")
            for key in (
                "access_token", "refresh_token", "id_token",
                "totp_secret", "codex", "_post_actions",
            ):
                result.pop(key, None)
            result["account_id"] = None
        else:
            result["success"] = bool(result.get("success")) and oauth_ok
            if not oauth_ok and not result.get("error"):
                result["error"] = f"接收端 OAuth 未完成: {push.get('message')}"
        return result

    oauth_required = oauth_rt_required()
    oauth_ok = oauth_rt_satisfied(oauth_meta) and bool(refresh_token)
    authorization_failed = oauth_required and not oauth_ok
    # A failed or incomplete check must never be mistaken for a network timeout.
    # Preserve both sources of evidence: an earlier checkpoint may lack the final error.
    evidence = [m for m in (reported, oauth_meta) if isinstance(m, dict)]
    security_failure = next((m for m in evidence if m.get("failure_kind") == "security"), None)
    security_error = security_failure is not None
    if security_error:
        result["platform_oauth"] = dict(security_failure)
    fallback_failure_kinds = {"timeout", "transport"}
    blocked = security_error or any(
        m.get("status") == "failed" and m.get("failure_kind") not in fallback_failure_kinds
        for m in evidence
    )
    if authorization_failed:
        blocked = blocked or not (
            isinstance(oauth_meta, dict) and oauth_meta.get("status") == "failed"
            and oauth_meta.get("ok") is False
            and oauth_meta.get("failure_kind") in fallback_failure_kinds
        )
    if blocked:
        reason = "OAuth 身份或安全校验失败，未推送" if security_error else "OAuth 授权未确认，未推送"
        push = {"ok": False, "status": "skipped", "message": reason}
        if output.ephemeral or security_error or any(m.get("status") == "failed" for m in evidence):
            result["success"] = False
            result["error"] = reason if security_error else (result.get("error") or reason)
    else:
        check_stop_requested()
        try:
            push = push_account(
                email=email,
                access_token=token,
                refresh_token=None if authorization_failed else (refresh_token or None),
                id_token=None if authorization_failed else (id_token or None),
                proxy_used=account.get("proxy_used"),
                source_type="outlook_external" if source == "remail" else "web",
            )
        except StopRequested:
            raise
        except Exception:
            push = {"ok": False, "status": "failed", "message": "推送发生异常"}
            logger.warning("[Push] 推送发生异常")
    result["push"] = push
    logger.info("[Push] %s: %s (%s)", email, push["status"], push["message"])
    if output.ephemeral:
        if not blocked:
            result["success"] = push.get("status") == "success" and bool(push.get("ok"))
            result["error"] = None if result["success"] else f"注册成功，推送失败: {push['message']}"
        # Consume the mailbox even when delivery fails: the remote account exists.
        try:
            release_email(email, status="used", note=push["message"] if blocked else "注册成功，已完成推送尝试")
        except Exception:
            logger.warning("[Push] 邮箱结算失败，重启后按任务记录恢复")
        for key in (
            "access_token", "refresh_token", "id_token",
            "totp_secret", "codex", "_post_actions",
        ):
            result.pop(key, None)
        result["account_id"] = None
    return result
