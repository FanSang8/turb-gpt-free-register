# -*- coding: utf-8 -*-
"""账号重新授权后台队列：保存的凭证重新登录，重走 platform OAuth 并推送。"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor

from core import db
from core.push_to_api import push_account

logger = logging.getLogger(__name__)

_WORKERS = 2
_QUEUE_LIMIT = 100
_EXECUTOR = ThreadPoolExecutor(max_workers=_WORKERS, thread_name_prefix="account-reauth")
_SLOTS = threading.BoundedSemaphore(_QUEUE_LIMIT)
_RUNNING: set[int] = set()
_LOCK = threading.Lock()


def _redact(value: object) -> str:
    text = str(value or "").replace("\r", " ").replace("\n", " ")
    text = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._~-]+", r"\1<redacted>", text)
    text = re.sub(r"(?P<scheme>https?|socks5h?)://[^/@\s]+@", r"\g<scheme>://***@", text)
    text = re.sub(r"https?://[^\s?]+\?[^\s]+", "https://<redacted-url>", text)
    text = re.sub(
        r"(?i)\b(access_token|refresh_token|id_token|password|passwd|token|code|otp|authorization)\s*[:=]\s*[^&\s,;\"']+",
        r"\1=<redacted>",
        text,
    )
    text = re.sub(r"(?<!\d)\d{6}(?!\d)", "<otp>", text)
    text = re.sub(r"[A-Za-z0-9._~-]{40,}", "<redacted>", text)
    return text[:500]


def _extra(account: dict) -> dict:
    raw = account.get("extra_json")
    if isinstance(raw, str) and raw.strip():
        try:
            value = json.loads(raw)
        except (TypeError, ValueError):
            return {}
        return value if isinstance(value, dict) else {}
    return raw if isinstance(raw, dict) else {}


def _login_with_retry(email: str, email_source: str | None, *, attempts: int = 3):
    from core.account_liveness import (
        _is_retryable_network_error,
        _login_via_full_web_flow,
    )

    last_error = None
    for attempt in range(1, max(1, int(attempts)) + 1):
        try:
            return _login_via_full_web_flow(
                email,
                None,
                email_source=email_source,
                fingerprint_state={"fingerprint_seed": f"account:{email.lower()}"},
            )
        except Exception as exc:
            last_error = exc
            if attempt >= attempts or not _is_retryable_network_error(exc):
                raise
            delay = min(6, attempt * 2)
            logger.warning(
                "[重新授权] 登录网络失败，保留账号并切换出口重试（%s/%s），%ss 后重试：%s",
                attempt, attempts, delay, _redact(f"{type(exc).__name__}: {exc}"),
            )
            time.sleep(delay)
    assert last_error is not None
    raise last_error


def _run(*, account_id: int, run_id: str) -> dict:
    from core.platform_oauth import (
        attempt_platform_oauth,
        authorize_platform_in_protocol_session,
        oauth_rt_required,
        oauth_rt_satisfied,
    )
    from core.session import close_browser_session

    account_id = int(account_id)
    with _LOCK:
        _RUNNING.add(account_id)

    session = None
    credentials = None
    session_info = None
    push = None
    try:
        if not db.mark_account_reauth_running(account_id, run_id=run_id):
            return {"ok": False, "status": "failed", "error": "重新授权状态已失效"}

        account = db.get_account(account_id)
        if not account:
            raise RuntimeError("账号不存在或已删除")
        email = str(account.get("email") or "").strip()
        if not email:
            raise RuntimeError("账号邮箱为空")
        source = str(account.get("email_source") or "").strip().lower()
        if not source:
            raise RuntimeError("账号缺少注册时保存的邮箱来源，拒绝猜测或领取新邮箱")
        if source == "remail":
            from core.remail_client import restore_account_context

            mail_context = restore_account_context(email)
            if mail_context is None or str(mail_context.email or "").strip().casefold() != email.casefold():
                raise RuntimeError("找不到原邮箱对应的 Remail 订单取件上下文，已停止；不会领取或购买新邮箱")
        password = str(_extra(account).get("registration_password") or account.get("registration_password") or "").strip()
        logger.info(
            "[重新授权] 开始：account_id=%s email=%s source=%s saved_password=%s",
            account_id, email, source or "-", bool(password),
        )

        session, session_info = _login_with_retry(email, source)
        actual_email = (
            (session_info.get("user") or {}).get("email")
            if isinstance(session_info, dict) and isinstance(session_info.get("user"), dict)
            else ""
        )
        if actual_email and str(actual_email).strip().casefold() != email.casefold():
            raise RuntimeError("登录返回的邮箱与原账号不一致，停止 platform OAuth 和推送")
        web_access_token = str((session_info or {}).get("accessToken") or "").strip()
        if not web_access_token:
            raise RuntimeError("重新登录后未获取到 ChatGPT accessToken")

        oauth_required = bool(oauth_rt_required())
        if oauth_required:
            excluded = {
                str(code).strip() for code in (getattr(session, "_last_email_otp", ""),) if str(code).strip()
            }
            tokens, platform_oauth = attempt_platform_oauth(
                lambda: authorize_platform_in_protocol_session(
                    session, email, excluded_otp_codes=excluded
                )
            )
            if not tokens or not oauth_rt_satisfied(platform_oauth):
                detail = str((platform_oauth or {}).get("message") or "未返回 platform AT/RT")
                raise RuntimeError(f"platform OAuth 未成功：{detail}")
            access_token = str(tokens.get("access_token") or "").strip()
            refresh_token = str(tokens.get("refresh_token") or "").strip() or None
            id_token = str(tokens.get("id_token") or "").strip() or None
            if not access_token or not refresh_token:
                raise RuntimeError("platform OAuth 返回的 AT/RT 不完整")
            credentials = {
                "access_token": access_token,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "platform_oauth": platform_oauth,
            }
            authorization_label = "已重新登录并完成 platform OAuth"
        else:
            access_token = web_access_token
            refresh_token = None
            id_token = None
            platform_oauth = {
                "status": "skipped",
                "ok": True,
                "message": "PLATFORM_OAUTH_ENABLED=False",
            }
            credentials = {
                "access_token": access_token,
                "refresh_token": None,
                "id_token": None,
                "platform_oauth": platform_oauth,
            }
            authorization_label = "已重新登录（platform OAuth 未启用）"

        current_proxy = getattr(session, "proxy_target", None)
        if current_proxy is None:
            current_proxy = account.get("proxy_used")
        push = push_account(
            email=email,
            access_token=access_token,
            refresh_token=refresh_token,
            id_token=id_token,
            proxy_used=current_proxy,
            source_type="outlook_external" if source == "remail" else "web",
        )
        pushed = push.get("ok") is True and str(push.get("status") or "") == "success"
        if not pushed:
            error = f"推送失败：{push.get('message') or '接收端未确认导入'}"
            db.finish_account_reauth(
                account_id, run_id=run_id, ok=False, error=error,
                message=f"{authorization_label}，但推送失败",
                credentials=credentials, session_info=session_info, push=push,
            )
            return {
                "ok": False, "status": "failed", "account_id": account_id, "email": email,
                "error": error, "push": push,
            }

        message = f"{authorization_label}，并推送成功"
        finished = db.finish_account_reauth(
            account_id, run_id=run_id, ok=True, message=message,
            credentials=credentials, session_info=session_info, push=push,
        )
        if not finished:
            raise RuntimeError("账号已删除或原始邮箱已变更，未能写回重新授权结果")
        logger.info("[重新授权] 成功：account_id=%s email=%s push=%s", account_id, email, push.get("message"))
        return {
            "ok": True, "status": "success", "account_id": account_id, "email": email,
            "message": message, "push": push,
        }
    except Exception as exc:
        error = _redact(f"{type(exc).__name__}: {exc}")
        push_result = push if isinstance(push, dict) else {
            "ok": False, "status": "skipped", "message": error,
        }
        try:
            db.finish_account_reauth(
                account_id, run_id=run_id, ok=False, error=error,
                message="重新授权失败", credentials=credentials,
                session_info=session_info, push=push_result,
            )
        except Exception:
            logger.exception("[重新授权] 写入失败状态异常：account_id=%s", account_id)
        logger.warning("[重新授权] 失败：account_id=%s error=%s", account_id, error)
        return {
            "ok": False, "status": "failed", "account_id": account_id,
            "error": error, "push": push_result,
        }
    finally:
        try:
            if session is not None:
                close_browser_session(session)
        except Exception:
            pass
        with _LOCK:
            _RUNNING.discard(account_id)
        _SLOTS.release()


def enqueue_account_reauth(
    *, account_id: int, trigger: str = "manual", return_future: bool = False,
    executor: ThreadPoolExecutor | None = None,
) -> dict:
    from core.push_to_api import validate_push_config

    account_id = int(account_id)
    try:
        validate_push_config()
    except ValueError as exc:
        return {"accepted": False, "busy": False, "error": str(exc)}

    account = db.get_account(account_id)
    if not account:
        return {"accepted": False, "busy": False, "error": "账号不存在"}
    email = str(account.get("email") or "").strip()
    if not email:
        return {"accepted": False, "busy": False, "error": "账号邮箱为空"}
    extra = _extra(account)
    if (
        str(extra.get("registration_stage") or "") == "password_registered"
        and not str(account.get("access_token") or "").strip()
    ):
        return {
            "accepted": False, "busy": False,
            "error": "账号尚未完成注册，请先使用“继续注册”完成邮箱验证",
        }

    with _LOCK:
        if account_id in _RUNNING:
            return {"accepted": False, "busy": True, "error": "该账号正在重新授权"}
        _RUNNING.add(account_id)
    if not _SLOTS.acquire(blocking=False):
        with _LOCK:
            _RUNNING.discard(account_id)
        return {"accepted": False, "busy": False, "queue_full": True, "error": "重新授权队列已满，请稍后重试"}

    run_id = uuid.uuid4().hex
    try:
        claimed = db.claim_account_reauth(account_id, trigger=trigger, run_id=run_id)
    except Exception:
        with _LOCK:
            _RUNNING.discard(account_id)
        _SLOTS.release()
        raise
    if not claimed:
        with _LOCK:
            _RUNNING.discard(account_id)
        _SLOTS.release()
        current = db.get_account(account_id) or {}
        for key, label in (
            ("reauth_status", "该账号正在重新授权"),
            ("email_change_status", "该账号正在换绑邮箱"),
            ("live_check_status", "该账号正在查活，请稍后再试"),
            ("totp_setup_status", "该账号正在设置 2FA，请稍后再试"),
        ):
            if current.get(key) in {"queued", "running"}:
                return {"accepted": False, "busy": True, "error": label}
        return {"accepted": False, "busy": False, "error": "账号不存在或当前不能重新授权"}

    try:
        future = (executor or _EXECUTOR).submit(
            _run, account_id=account_id, run_id=run_id,
        )
    except Exception as exc:
        with _LOCK:
            _RUNNING.discard(account_id)
        _SLOTS.release()
        error = _redact(f"重新授权入队失败: {type(exc).__name__}: {exc}")
        db.finish_account_reauth(
            account_id, run_id=run_id, ok=False, error=error, message="重新授权入队失败",
        )
        return {"accepted": False, "busy": False, "error": error}

    return {
        "accepted": True,
        **({"future": future} if return_future else {}),
        "busy": False,
        "account_id": account_id,
        "email": email,
        "status": "queued",
        "trigger": str(trigger or "manual"),
    }


def is_running(account_id: int) -> bool:
    with _LOCK:
        return int(account_id) in _RUNNING


def queue_settings() -> dict:
    return {"workers": _WORKERS, "queue_limit": _QUEUE_LIMIT}
