# -*- coding: utf-8 -*-
"""在已登录的注册会话里继续完成 platform OAuth（PKCE）并换出 AT/RT。

这里复用注册完成后已有的 Auth/ChatGPT 登录态，不提交密码、不复用注册回调，
也不设置 ``max_age=0``。每个驱动只负责把当前会话带到 platform 回调地址，
拿到 authorization code 后统一由本模块兑换 token。
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import secrets
import time
import uuid
from urllib.parse import parse_qs, urlencode, urljoin, urlparse

from core import openai_auth as auth
from core.chatgpt_plan import token_claims

logger = logging.getLogger(__name__)

AUTH_BASE = "https://auth.openai.com"
PLATFORM_BASE = "https://platform.openai.com"
PLATFORM_CLIENT_ID = "app_2SKx67EdpoN0G6j64rFvigXD"
PLATFORM_REDIRECT_URI = f"{PLATFORM_BASE}/auth/callback"
PLATFORM_AUDIENCE = "https://api.openai.com/v1"
PLATFORM_AUTH0_CLIENT = "eyJuYW1lIjoiYXV0aDAtc3BhLWpzIiwidmVyc2lvbiI6IjEuMjEuMCJ9"
PLATFORM_SCOPE = "openid profile email offline_access"

_ALLOWED_NAVIGATION_HOSTS = frozenset({"auth.openai.com", "platform.openai.com", "chatgpt.com"})


class PlatformOAuthError(RuntimeError):
    """platform OAuth 未能在当前注册会话中完成。"""


class OAuthSecurityError(PlatformOAuthError):
    """Identity or redirect validation failed. Never downgrade this failure."""


class OAuthDeadlineExceeded(PlatformOAuthError):
    """Only raised by an expired local callback deadline."""


def oauth_success_metadata(tokens: dict) -> dict:
    """推送/任务结果里只保留非敏感授权元数据。"""
    return {
        "status": "success",
        "ok": True,
        "message": "已取得 platform AT/RT",
        "account_id": str(tokens.get("account_id") or ""),
        "expires_at": tokens.get("expires_at"),
        "has_refresh_token": bool(tokens.get("refresh_token")),
        "has_id_token": bool(tokens.get("id_token")),
    }


def oauth_error_metadata(exc: Exception) -> dict:
    message = f"{type(exc).__name__}: {str(exc)}".replace("\r", " ").replace("\n", " ")
    # Never infer a timeout from untrusted exception text or a remote error description.
    if isinstance(exc, OAuthSecurityError):
        kind = "security"
    elif isinstance(exc, (OAuthDeadlineExceeded, TimeoutError)):
        kind = "timeout"
    else:
        kind = "other"
    return {"status": "failed", "ok": False, "failure_kind": kind, "message": message[:360]}


def oauth_rt_required() -> bool:
    """设置里的“需要 platform OAuth RT”开关。"""
    from config.batch_policy import oauth_enabled

    return oauth_enabled()


def oauth_rt_satisfied(metadata: object) -> bool:
    """开关关闭时视为满足；开启时必须成功拿到 platform RT。"""
    if not oauth_rt_required():
        return True
    return (
        isinstance(metadata, dict)
        and metadata.get("status") == "success"
        and bool(metadata.get("ok"))
        and bool(metadata.get("has_refresh_token"))
    )


def attempt_platform_oauth(operation):
    """执行一次授权尝试；手动停止继续向上传播，其余失败转成受控元数据。"""
    from core.registration_service import StopRequested

    try:
        tokens = operation()
    except StopRequested:
        raise
    except Exception as exc:
        metadata = oauth_error_metadata(exc)
        logger.warning("[PlatformOAuth] 授权失败：%s", metadata["message"])
        return None, metadata
    return tokens, oauth_success_metadata(tokens)


def _generate_pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode("ascii")).digest()
    ).rstrip(b"=").decode("ascii")
    return verifier, challenge


def create_platform_oauth_request(email: str = "") -> dict[str, str]:
    """生成一次 platform authorize 请求。

    与参考项目的「手动重新登录」不同，这里不发送 ``max_age=0``，
    让已认证的注册会话直接进入 workspace/consent/callback。
    """
    verifier, challenge = _generate_pkce()
    state = secrets.token_urlsafe(32)
    device_id = str(uuid.uuid4())
    params = {
        "issuer": AUTH_BASE,
        "client_id": PLATFORM_CLIENT_ID,
        "audience": PLATFORM_AUDIENCE,
        "redirect_uri": PLATFORM_REDIRECT_URI,
        "device_id": device_id,
        "screen_hint": "login_or_signup",
        "scope": PLATFORM_SCOPE,
        "response_type": "code",
        "response_mode": "query",
        "state": state,
        "nonce": secrets.token_urlsafe(32),
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "auth0Client": PLATFORM_AUTH0_CLIENT,
    }
    email = str(email or "").strip()
    if email:
        params["login_hint"] = email
    return {
        "authorize_url": f"{AUTH_BASE}/api/accounts/authorize?{urlencode(params)}",
        "state": state,
        "code_verifier": verifier,
        "redirect_uri": PLATFORM_REDIRECT_URI,
    }


def _is_platform_callback(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    return (
        parsed.scheme == "https"
        and parsed.hostname == "platform.openai.com"
        and parsed.port in (None, 443)
        and parsed.path.rstrip("/") == "/auth/callback"
    )


def _url_for_log(url: str) -> str:
    """日志只记录到 path，避免 callback 查询串里的 code 出现在错误信息中。"""
    try:
        parsed = urlparse(str(url or ""))
        return f"{parsed.scheme}://{parsed.netloc}{parsed.path}"[:200]
    except Exception:
        return "-"


def extract_platform_callback_code(callback_url: str, expected_state: str) -> str:
    _normalize_flow_url(callback_url)
    if not _is_platform_callback(callback_url):
        raise OAuthSecurityError("未收到 platform OAuth 回调")
    query = parse_qs(urlparse(str(callback_url)).query, keep_blank_values=True)
    error = str((query.get("error_description") or query.get("error") or [""])[0] or "").strip()
    if error:
        raise PlatformOAuthError(f"platform OAuth 返回错误: {error[:200]}")
    code = str((query.get("code") or [""])[0] or "").strip()
    state = str((query.get("state") or [""])[0] or "").strip()
    if not code:
        raise PlatformOAuthError("platform OAuth 回调缺少 code")
    if len(query.get("state", [])) != 1 or not state or state != str(expected_state or ""):
        raise OAuthSecurityError("platform OAuth state 不匹配")
    return code


def _normalize_flow_url(value: str) -> str:
    raw = str(value or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\\")):
        raise OAuthSecurityError("platform OAuth 包含无效跳转地址")
    parsed = urlparse(raw)
    if (
        parsed.scheme != "https"
        or parsed.hostname not in _ALLOWED_NAVIGATION_HOSTS
        or parsed.username
        or parsed.password
        or parsed.port not in (None, 443)
    ):
        raise OAuthSecurityError("platform OAuth 跳转到非预期域名")
    return raw


def _normalize_exchange_proxy(proxy: str | None) -> str | None:
    """只复用可被 BrowserSession 使用的代理；云端浏览器的伪代理标识回退代理池。"""
    raw = str(proxy or "").strip()
    if not raw:
        return None
    parsed = urlparse(raw)
    if parsed.scheme in ("http", "https", "socks5", "socks5h") and parsed.hostname:
        return raw
    return None


def exchange_platform_code(
    code: str,
    code_verifier: str,
    *,
    session=None,
    proxy: str | None = None,
    email: str = "",
) -> dict:
    """用 authorization code + PKCE verifier 调 platform client 的 token 端点。"""
    code = str(code or "").strip()
    code_verifier = str(code_verifier or "").strip()
    if not code or not code_verifier:
        raise PlatformOAuthError("platform OAuth 缺少 code 或 code_verifier")

    owns_session = session is None
    if owns_session:
        from core.session import BrowserSession

        session = BrowserSession(
            proxy=_normalize_exchange_proxy(proxy),
            detect_exit_geo=False,
        )
    try:
        headers = session.get_auth_headers(referer=f"{PLATFORM_BASE}/")
        headers.update({
            "accept": "*/*",
            "auth0-client": PLATFORM_AUTH0_CLIENT,
            "origin": PLATFORM_BASE,
            "referer": f"{PLATFORM_BASE}/",
        })
        response = session.post(
            f"{AUTH_BASE}/api/accounts/oauth/token",
            headers=headers,
            json={
                "client_id": PLATFORM_CLIENT_ID,
                "code_verifier": code_verifier,
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": PLATFORM_REDIRECT_URI,
            },
            timeout=60,
            allow_redirects=False,
        )
        try:
            data = response.json() if getattr(response, "text", "") else {}
        except Exception:
            data = {}
        if int(getattr(response, "status_code", 0) or 0) != 200 or not isinstance(data, dict):
            detail = ""
            if isinstance(data, dict):
                detail = str(
                    data.get("error_description") or data.get("error") or data.get("message") or ""
                ).strip()
            suffix = f": {detail[:200]}" if detail else ""
            raise PlatformOAuthError(
                f"platform token 兑换失败 (HTTP {getattr(response, 'status_code', 0)}){suffix}"
            )

        access_token = str(data.get("access_token") or "").strip()
        refresh_token = str(data.get("refresh_token") or "").strip()
        id_token = str(data.get("id_token") or "").strip()
        if not access_token:
            raise PlatformOAuthError("platform OAuth 未返回 access_token")
        if not refresh_token:
            raise PlatformOAuthError("platform OAuth 未返回 refresh_token（scope 需要 offline_access）")

        claims = token_claims(access_token)
        id_claims = token_claims(id_token) if id_token else {}
        token_email = str(claims.get("email") or id_claims.get("email") or "").strip()
        identities = {str(c.get("email") or "").strip().casefold() for c in (claims, id_claims)}
        identities.discard("")
        if len(identities) > 1 or (email and identities and str(email).strip().casefold() not in identities):
            raise OAuthSecurityError("platform OAuth 返回的账号邮箱与注册目标不匹配")
        return {
            "access_token": access_token,
            "refresh_token": refresh_token,
            "id_token": id_token,
            "email": token_email or str(email or "").strip(),
            "account_id": str(claims.get("account_id") or id_claims.get("account_id") or ""),
            "expires_at": claims.get("exp") or id_claims.get("exp"),
        }
    finally:
        if owns_session:
            session.close()


def _extract_protocol_callback(session, current: str, referer: str) -> str:
    from core.protocol_registration import select_registration_account, select_registration_workspace

    parsed = urlparse(current)
    host = parsed.hostname or ""
    path = parsed.path.rstrip("/") or "/"
    if host == "auth.openai.com":
        headers = session.get_auth_navigate_headers(referer=referer, user_initiated=False)
    else:
        headers = session.get_chatgpt_navigate_headers(referer=referer, user_initiated=False)
    response = auth._request_with_proxy_retry(
        session,
        "platform oauth",
        lambda: session.get(current, headers=headers, allow_redirects=False),
    )
    status = int(getattr(response, "status_code", 0) or 0)
    if status in (301, 302, 303, 307, 308):
        location = response.headers.get("location") or response.headers.get("Location")
        if not location:
            raise PlatformOAuthError("platform OAuth 重定向缺少 Location")
        return _normalize_flow_url(urljoin(current, location))
    if status != 200:
        raise PlatformOAuthError(f"platform OAuth 导航返回 HTTP {status}")
    html = str(getattr(response, "text", "") or "")
    if host == "auth.openai.com" and path == "/choose-an-account":
        return _normalize_flow_url(select_registration_account(session, referer=current, html=html))
    if host == "auth.openai.com" and (
        path in ("/workspace", "/consent")
        or path.startswith(("/workspace/", "/consent/", "/sign-in-with-chatgpt/"))
    ):
        return _normalize_flow_url(select_registration_workspace(session, referer=current, html=html))
    if host == "auth.openai.com" and path in ("/log-in", "/log-in/password", "/create-account/password"):
        raise PlatformOAuthError("当前注册会话未被 platform OAuth 接受，跳转到了登录页")
    raise PlatformOAuthError(f"platform OAuth 未完成，停在 {host}{path}")


def authorize_platform_in_protocol_session(session, email: str) -> dict:
    """在已登录的 BrowserSession 中走 platform OAuth；不提交密码。"""
    grant = create_platform_oauth_request(email)
    current = _normalize_flow_url(grant["authorize_url"])
    referer = "https://chatgpt.com/"
    for _ in range(24):
        if _is_platform_callback(current):
            code = extract_platform_callback_code(current, grant["state"])
            return exchange_platform_code(
                code, grant["code_verifier"], session=session, email=email
            )
        previous = current
        current = _extract_protocol_callback(session, current, referer)
        referer = previous
    raise PlatformOAuthError("platform OAuth 重定向次数超过上限")


def _callback_from_selenium(driver) -> str:
    try:
        current = str(getattr(driver, "current_url", "") or "")
        if _is_platform_callback(current):
            return current
    except Exception:
        pass
    try:
        urls = driver.execute_script(r"""
        const out = [];
        const push = v => { if (v && typeof v === 'string') out.push(v); };
        try { push(location.href); } catch (e) {}
        try { push(document.URL); } catch (e) {}
        try { push(document.documentURI); } catch (e) {}
        try { for (const e of performance.getEntriesByType('navigation')) push(e.name); } catch (e) {}
        try { for (const e of performance.getEntries()) push(e.name); } catch (e) {}
        return [...new Set(out)];
        """) or []
        for url in urls:
            if _is_platform_callback(str(url)):
                return str(url)
    except Exception:
        pass
    try:
        logging_prefs = (getattr(driver, "capabilities", {}) or {}).get("goog:loggingPrefs") or {}
    except Exception:
        logging_prefs = {}
    if isinstance(logging_prefs, dict) and logging_prefs.get("performance"):
        try:
            for entry in reversed(driver.get_log("performance") or []):
                message = json.loads(str(entry.get("message") or "{}")).get("message") or {}
                params = message.get("params") or {}
                candidates = (
                    (params.get("request") or {}).get("url"),
                    (params.get("response") or {}).get("url"),
                    (params.get("frame") or {}).get("url"),
                )
                for candidate in candidates:
                    if _is_platform_callback(str(candidate or "")):
                        return str(candidate)
        except Exception:
            pass
    try:
        for handle in list(getattr(driver, "window_handles", []) or []):
            try:
                driver.switch_to.window(handle)
                current = str(getattr(driver, "current_url", "") or "")
                if _is_platform_callback(current):
                    return current
            except Exception:
                continue
    except Exception:
        pass
    return ""


def _click_oauth_continue_selenium(driver) -> bool:
    from selenium.webdriver.common.by import By

    selectors = [
        "//button[contains(., 'Allow')]",
        "//button[contains(., 'Authorize')]",
        "//button[contains(., 'Continue')]",
        "//button[contains(., 'Select')]",
        "//button[contains(., 'Use workspace')]",
        "//button[contains(., 'Confirm')]",
        "//button[contains(., '允许')]",
        "//button[contains(., '授权')]",
        "//button[contains(., '继续')]",
        "//button[contains(., '选择')]",
        "//button[contains(., '确认')]",
        "//button[contains(., '同意')]",
        "//button[contains(., '許可')]",
        "//button[contains(., '続行')]",
        "//button[contains(., '選択')]",
        "//button[contains(., '確認')]",
        "//button[@type='submit']",
    ]
    for selector in selectors:
        try:
            elements = driver.find_elements(By.XPATH, selector)
        except Exception:
            continue
        for element in elements[:3]:
            try:
                if not element.is_displayed() or not element.is_enabled():
                    continue
                driver.execute_script(
                    "arguments[0].scrollIntoView({block:'center', inline:'center'});", element
                )
                try:
                    element.click()
                except Exception:
                    driver.execute_script("arguments[0].click();", element)
                return True
            except Exception:
                continue
    return False


def _is_oauth_consent_page(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    if parsed.hostname != "auth.openai.com":
        return False
    path = parsed.path or ""
    return path in ("/workspace", "/consent") or path.startswith(
        ("/workspace/", "/consent/", "/sign-in-with-chatgpt/")
    )


def _is_login_page(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    return parsed.hostname == "auth.openai.com" and (
        parsed.path.rstrip("/") in ("/log-in", "/log-in/password", "/create-account/password")
    )


def authorize_platform_in_selenium(
    driver,
    email: str,
    *,
    proxy: str | None = None,
    timeout: int = 90,
    label: str = "Browser",
) -> dict:
    """在 Roxy/Cloak 当前 Selenium 标签页里继续授权并捕获 platform 回调。"""
    from core.task_control import check_stop_requested

    grant = create_platform_oauth_request(email)
    prefix = f"[{label}][PlatformOAuth]"
    logger.info("%s 使用当前注册会话继续授权：%s", prefix, email)
    check_stop_requested()
    try:
        driver.get(grant["authorize_url"])
    except Exception:
        if not _callback_from_selenium(driver):
            raise
    deadline = time.time() + max(10, int(timeout or 90))
    last_url = ""
    while time.time() < deadline:
        check_stop_requested()
        callback = _callback_from_selenium(driver)
        if callback:
            code = extract_platform_callback_code(callback, grant["state"])
            return exchange_platform_code(
                code, grant["code_verifier"], proxy=proxy, email=email
            )
        try:
            current = str(getattr(driver, "current_url", "") or "")
        except Exception:
            current = ""
        if current and current != "about:blank":
            _normalize_flow_url(current)
        if current != last_url:
            last_url = current
            logger.debug("%s 当前 URL: %s", prefix, _url_for_log(current))
        if _is_login_page(current):
            raise PlatformOAuthError("当前注册会话未被 platform OAuth 接受，跳转到了登录页")
        if _is_oauth_consent_page(current):
            _click_oauth_continue_selenium(driver)
        time.sleep(0.35)
    raise OAuthDeadlineExceeded(f"等待 platform OAuth 回调超时，最后 URL={_url_for_log(last_url)}")


def _callback_from_playwright(page, context, captured: list[str]) -> str:
    for url in reversed(captured):
        if _is_platform_callback(url):
            return url
    pages = []
    if page is not None:
        pages.append(page)
    try:
        pages.extend([item for item in context.pages if item not in pages])
    except Exception:
        pass
    for current_page in pages:
        try:
            current = str(current_page.url or "")
            if _is_platform_callback(current):
                return current
        except Exception:
            pass
        try:
            urls = current_page.evaluate(
                """() => {
                  const out = [];
                  const push = v => { if (v && typeof v === 'string') out.push(v); };
                  try { push(location.href); } catch (e) {}
                  try { push(document.URL); } catch (e) {}
                  try { push(document.documentURI); } catch (e) {}
                  try { for (const e of performance.getEntriesByType('navigation')) push(e.name); } catch (e) {}
                  try { for (const e of performance.getEntries()) push(e.name); } catch (e) {}
                  return [...new Set(out)];
                }"""
            ) or []
            for url in urls:
                if _is_platform_callback(str(url)):
                    return str(url)
        except Exception:
            continue
    return ""


def _click_oauth_continue_playwright(page) -> bool:
    selectors = [
        "button:has-text('Allow')",
        "button:has-text('Authorize')",
        "button:has-text('Continue')",
        "button:has-text('Select')",
        "button:has-text('Use workspace')",
        "button:has-text('Confirm')",
        "button:has-text('允许')",
        "button:has-text('授权')",
        "button:has-text('继续')",
        "button:has-text('选择')",
        "button:has-text('确认')",
        "button:has-text('同意')",
        "button:has-text('許可')",
        "button:has-text('続行')",
        "button:has-text('選択')",
        "button:has-text('確認')",
        "button[type='submit']",
    ]
    for selector in selectors:
        try:
            locator = page.locator(selector)
            for index in range(min(locator.count(), 3)):
                item = locator.nth(index)
                if item.is_visible() and item.is_enabled():
                    item.click(timeout=2500)
                    return True
        except Exception:
            continue
    return False


def authorize_platform_in_playwright(
    page,
    context,
    email: str,
    *,
    proxy: str | None = None,
    timeout: int = 90,
    label: str = "BrowserUse",
) -> dict:
    """在 Browser Use/Skyvern 当前 Playwright 页面里继续授权并捕获回调。"""
    from core.task_control import check_stop_requested

    grant = create_platform_oauth_request(email)
    prefix = f"[{label}][PlatformOAuth]"
    logger.info("%s 使用当前注册会话继续授权：%s", prefix, email)
    captured: list[str] = []

    def remember(request) -> None:
        try:
            url = str(request.url or "")
            if _is_platform_callback(url) and url not in captured:
                captured.append(url)
        except Exception:
            pass

    page.on("request", remember)
    try:
        context.on("request", remember)
    except Exception:
        pass
    try:
        check_stop_requested()
        try:
            page.goto(
                grant["authorize_url"],
                wait_until="domcontentloaded",
                timeout=max(10, int(timeout or 90)) * 1000,
            )
        except Exception:
            if not _callback_from_playwright(page, context, captured):
                raise
        deadline = time.time() + max(10, int(timeout or 90))
        last_url = ""
        while time.time() < deadline:
            check_stop_requested()
            callback = _callback_from_playwright(page, context, captured)
            if callback:
                code = extract_platform_callback_code(callback, grant["state"])
                return exchange_platform_code(
                    code, grant["code_verifier"], proxy=proxy, email=email
                )
            try:
                current = str(page.url or "")
            except Exception:
                current = ""
            if current and current != "about:blank":
                _normalize_flow_url(current)
            if current != last_url:
                last_url = current
                logger.debug("%s 当前 URL: %s", prefix, _url_for_log(current))
            if _is_login_page(current):
                raise PlatformOAuthError("当前注册会话未被 platform OAuth 接受，跳转到了登录页")
            if _is_oauth_consent_page(current):
                _click_oauth_continue_playwright(page)
            time.sleep(0.35)
        raise OAuthDeadlineExceeded(f"等待 platform OAuth 回调超时，最后 URL={_url_for_log(last_url)}")
    finally:
        try:
            page.remove_listener("request", remember)
        except Exception:
            pass
        try:
            context.remove_listener("request", remember)
        except Exception:
            pass
