"""Push registered accounts to a configured HTTP endpoint."""
from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import requests

from config import push_to_api as _cfg

logger = logging.getLogger(__name__)


def _response_count(body: dict, key: str) -> int:
    try:
        return max(0, int(body.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _warning_count(value: Any) -> int:
    if isinstance(value, list):
        return len(value)
    return 1 if value else 0


def _warning_summary(value: Any) -> str:
    items = value if isinstance(value, list) else [value]
    parts = []
    for item in items[:3]:
        if isinstance(item, dict):
            item = item.get("error") or item.get("message") or item.get("detail")
        text = str(item or "").strip()
        if not text:
            continue
        text = re.sub(r"(?P<scheme>https?|socks5h?)://[^/@\s]+@", r"\g<scheme>://***@", text)
        text = re.sub(r"[A-Za-z0-9._~-]{40,}", "<redacted>", text)
        parts.append(text[:160])
    return "; ".join(parts)


def validate_push_config() -> str:
    url = str(getattr(_cfg, "PUSH_API_URL", "") or "").strip()
    parsed = urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc or parsed.query or parsed.fragment:
        raise ValueError("请先配置有效的 PUSH_API_URL，再开始注册")
    return url


def _receiver_base_url() -> str:
    url = validate_push_config()
    parsed = urlsplit(url)
    path = parsed.path.rstrip("/")
    if path.endswith("/api/accounts"):
        path = path[:-len("/api/accounts")]
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


def _receiver_headers() -> dict[str, str]:
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    token = str(getattr(_cfg, "PUSH_API_TOKEN", "") or "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _receiver_detail(body: Any) -> str:
    if not isinstance(body, dict):
        return ""
    detail = body.get("error") or body.get("detail") or body.get("message")
    return _warning_summary(detail) if detail else ""


def _parse_import_result(body: Any, status_code: int) -> dict[str, Any]:
    if not isinstance(body, dict):
        return {"ok": False, "status": "failed", "message": "接收端未返回导入结果"}
    if not any(key in body for key in ("added", "refreshed", "skipped", "ok", "success")):
        return {"ok": False, "status": "failed", "message": "接收端未返回导入结果"}
    if body.get("error") or body.get("ok") is False or body.get("success") is False:
        return {"ok": False, "status": "failed", "message": "接收端拒绝导入账号"}
    added = _response_count(body, "added")
    skipped = _response_count(body, "skipped")
    refreshed = _response_count(body, "refreshed")
    imported = added + skipped + refreshed
    warnings = body.get("errors")
    warning_count = _warning_count(warnings)
    if warning_count and not imported:
        return {"ok": False, "status": "failed", "message": "接收端拒绝导入账号"}
    if body.get("added") is not None and not imported and not warning_count:
        return {"ok": False, "status": "failed", "message": "接收端未导入账号"}
    if warning_count:
        detail = _warning_summary(warnings)
        message = f"added={added}; 后续检查警告={warning_count}"
        if detail:
            message += f": {detail}"
        return {"ok": True, "status": "success", "message": message[:500]}
    return {
        "ok": True,
        "status": "success",
        "message": f"added={added}" if body.get("added") is not None else f"HTTP {status_code}",
    }


def start_oauth(email: str = "") -> dict[str, Any]:
    """让接收端生成 platform OAuth 链接；PKCE verifier 留在接收端。"""
    from core.registration_service import check_stop_requested

    try:
        base = _receiver_base_url()
    except ValueError as exc:
        return {"ok": False, "status": "failed", "message": str(exc)}
    check_stop_requested()
    try:
        response = requests.post(
            f"{base}/api/accounts/oauth/start",
            headers=_receiver_headers(),
            json={"email_hint": str(email or "").strip()},
            timeout=max(30, int(getattr(_cfg, "PUSH_API_TIMEOUT", 15) or 15)),
            verify=bool(getattr(_cfg, "PUSH_API_VERIFY_TLS", True)),
            allow_redirects=False,
        )
    except Exception as exc:
        return {"ok": False, "status": "failed", "message": f"OAuth 启动请求失败: {type(exc).__name__}"}
    try:
        body = response.json()
    except Exception:
        body = None
    if not (200 <= response.status_code < 300) or not isinstance(body, dict):
        detail = _receiver_detail(body)
        message = f"OAuth 启动失败: HTTP {response.status_code}"
        if detail:
            message += f": {detail}"
        return {"ok": False, "status": "failed", "message": message[:500]}
    session_id = str(body.get("session_id") or "").strip()
    authorize_url = str(body.get("authorize_url") or "").strip()
    parsed = urlsplit(authorize_url)
    if (
        not session_id
        or not authorize_url
        or parsed.scheme != "https"
        or parsed.hostname != "auth.openai.com"
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
        or parsed.path.rstrip("/") != "/api/accounts/authorize"
    ):
        return {"ok": False, "status": "failed", "message": "接收端返回的 OAuth 授权链接无效"}
    return {
        "ok": True,
        "status": "success",
        "session_id": session_id,
        "authorize_url": authorize_url,
        "expires_in": str(body.get("expires_in") or ""),
    }


def finish_oauth(session_id: str, callback: str) -> dict[str, Any]:
    """把浏览器回调提交给接收端；由接收端校验 state、换 token 并导入账号。"""
    from core.registration_service import check_stop_requested

    session_id = str(session_id or "").strip()
    callback = str(callback or "").strip()
    if not session_id or not callback:
        return {"ok": False, "status": "failed", "message": "OAuth 回调信息不完整"}
    try:
        base = _receiver_base_url()
    except ValueError as exc:
        return {"ok": False, "status": "failed", "message": str(exc)}
    check_stop_requested()
    try:
        response = requests.post(
            f"{base}/api/accounts/oauth/finish",
            headers=_receiver_headers(),
            json={"session_id": session_id, "callback": callback},
            timeout=min(180, max(60, int(getattr(_cfg, "PUSH_API_TIMEOUT", 15) or 15))),
            verify=bool(getattr(_cfg, "PUSH_API_VERIFY_TLS", True)),
            allow_redirects=False,
        )
    except Exception as exc:
        return {"ok": False, "status": "failed", "message": f"OAuth 完成请求失败: {type(exc).__name__}"}
    try:
        body = response.json()
    except Exception:
        body = None
    if 200 <= response.status_code < 300:
        return _parse_import_result(body, response.status_code)
    detail = _receiver_detail(body)
    message = f"OAuth 完成失败: HTTP {response.status_code}"
    if detail:
        message += f": {detail}"
    return {"ok": False, "status": "failed", "message": message[:500]}


def push_account(
    *,
    email: str,
    access_token: str,
    refresh_token: str | None = None,
    id_token: str | None = None,
    proxy_used: str | None = None,
    source_type: str = "web",
) -> dict[str, Any]:
    url = str(getattr(_cfg, "PUSH_API_URL", "") or "").strip()
    if not url:
        message = "PUSH_API_URL is not configured"
        return {"ok": True, "status": "skipped", "message": message}
    if not access_token:
        message = "access_token is empty"
        return {"ok": False, "status": "failed", "message": message}
    try:
        url = validate_push_config()
    except ValueError as exc:
        return {"ok": False, "status": "failed", "message": str(exc)}

    headers = _receiver_headers()

    # The chatgpt2api account import endpoint accepts a batch-shaped payload.
    # Keep accepting either a base URL or a full /api/accounts URL in panel
    # configuration so existing instances can be migrated without rewriting it.
    parsed = urlsplit(url)
    api_url = url.rstrip("/")
    if not parsed.path.rstrip("/").endswith("/api/accounts"):
        api_url += "/api/accounts"

    account = {
        "email": email,
        "access_token": access_token,
        "type": "free",
        "source_type": str(source_type or "web").strip() or "web",
    }
    if refresh_token:
        account["refresh_token"] = str(refresh_token)
    if id_token:
        account["id_token"] = str(id_token)
    if proxy_used and _cfg.PUSH_API_INCLUDE_PROXY:
        account["proxy"] = proxy_used
    payload = {"accounts": [account]}
    # Last cancellation checkpoint before handing the request to the transport.
    from core.registration_service import check_stop_requested
    check_stop_requested()
    try:
        response = requests.post(
            api_url,
            headers=headers,
            json=payload,
            timeout=max(1, int(getattr(_cfg, "PUSH_API_TIMEOUT", 15))),
            verify=bool(getattr(_cfg, "PUSH_API_VERIFY_TLS", True)),
            allow_redirects=False,
        )
        if 200 <= response.status_code < 300:
            try:
                body = response.json()
            except Exception:
                return {"ok": False, "status": "failed", "message": "接收端未返回导入结果"}
            return _parse_import_result(body, response.status_code)
        message = f"HTTP {response.status_code}"
    except Exception as exc:
        # Receiver bodies and exception URLs may echo tokens or credentials.
        message = f"推送请求失败: {type(exc).__name__}"

    message = message[:500]
    return {"ok": False, "status": "failed", "message": message}
