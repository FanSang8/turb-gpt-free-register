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
    type_names = {cls.__name__ for cls in type(exc).__mro__}
    # Never infer a timeout from untrusted exception text or a remote error description.
    if isinstance(exc, OAuthSecurityError):
        kind = "security"
    elif isinstance(exc, (OAuthDeadlineExceeded, TimeoutError)) or "Timeout" in type_names:
        kind = "timeout"
    elif type_names & {"SSLError", "ConnectionError", "ProxyError", "RequestException", "CurlError"}:
        kind = "transport"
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
    """只复用可被 BrowserSession 使用的代理；空字符串表示显式直连。"""
    if proxy is None:
        return None
    raw = str(proxy).strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    if parsed.scheme in ("http", "https", "socks5", "socks5h") and parsed.hostname:
        return raw
    return None


def resolve_browser_oauth_proxy(raw, fallback_proxy: str | None = None) -> tuple[str | None, str | None]:
    """返回 (换 token 使用的实际代理, 记录/推送用的目标代理)。

    Camoufox/Cloak 的 raw["proxy"] 是实际传输代理或本地中继，可能仍在运行；
    raw["proxy_pool_target"] 是原始目标代理，只适合作为账号元数据保存。
    """
    info = raw if isinstance(raw, dict) else {}
    recorded = str(info.get("proxy_pool_target") or fallback_proxy or "").strip() or None
    if "proxy" in info:
        transport = info.get("proxy")
    elif info.get("proxy_transport"):
        transport = info.get("proxy_transport")
    else:
        transport = recorded
    if transport is None:
        return None, recorded
    return str(transport).strip(), recorded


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


def _complete_protocol_oauth_otp(
    session,
    email: str,
    *,
    used_codes: set[str],
    otp_after_ts: float,
    deadline: float,
) -> str:
    from config import openai_protocol as protocol_cfg
    from core.openai_auth import (
        EmailOtpInvalidError,
        build_sentinel_header,
        request_sentinel_token,
        validate_email_otp,
    )
    from core.protocol_registration import resend_registration_otp, step_info

    for attempt in range(1, 4):
        code = _wait_for_oauth_otp(
            email,
            after_ts=otp_after_ts,
            used_codes=used_codes,
            deadline=deadline,
        )
        used_codes.add(code)
        sentinel_header = None
        so_header = None
        if bool(getattr(protocol_cfg, "SEND_SENTINEL_ON_EMAIL_OTP_VALIDATE", False)):
            challenge = request_sentinel_token(session, "email_otp_validate")
            sentinel_header, so_header = build_sentinel_header(
                session, challenge, "email_otp_validate"
            )
        try:
            data = validate_email_otp(session, code, sentinel_header, so_header)
        except EmailOtpInvalidError:
            if attempt >= 3:
                raise
            resend_registration_otp(session, existing=True)
            otp_after_ts = time.time()
            continue
        _, next_url = step_info(data)
        if not next_url:
            raise PlatformOAuthError("platform OAuth 邮箱验证码通过后缺少继续地址")
        return _normalize_flow_url(next_url)
    raise PlatformOAuthError("platform OAuth 邮箱验证码连续失败")


def authorize_platform_in_protocol_session(
    session,
    email: str,
    *,
    excluded_otp_codes=None,
) -> dict:
    """在已登录的 BrowserSession 中走 platform OAuth；不提交密码。"""
    from config import push_to_api as push_cfg

    grant = create_platform_oauth_request(email)
    current = _normalize_flow_url(grant["authorize_url"])
    referer = "https://chatgpt.com/"
    oauth_started_at = time.time()
    used_otp_codes = {
        str(code).strip() for code in (excluded_otp_codes or ()) if str(code).strip()
    }
    deadline = time.time() + max(
        10, int(getattr(push_cfg, "PLATFORM_OAUTH_TIMEOUT", 90) or 90)
    )
    for _ in range(24):
        if _is_platform_callback(current):
            code = extract_platform_callback_code(current, grant["state"])
            logger.info("[PlatformOAuth] callback captured, state_match=True, exchanging code")
            return exchange_platform_code(
                code, grant["code_verifier"], session=session, email=email
            )
        if _is_email_verification_url(current):
            current = _complete_protocol_oauth_otp(
                session,
                email,
                used_codes=used_otp_codes,
                otp_after_ts=oauth_started_at,
                deadline=deadline,
            )
            continue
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
    selectors = [
        "//button[contains(., 'Allow')]",
        "//button[contains(., 'Authorize')]",
        "//button[contains(., 'Continue')]",
        "//button[contains(., 'Select')]",
        "//button[contains(., 'Use workspace')]",
        "//button[contains(., 'Confirm')]",
        "//button[contains(., 'Permitir')]",
        "//button[contains(., 'Autorizar')]",
        "//button[contains(., 'Continuar')]",
        "//button[contains(., 'Seleccionar')]",
        "//button[contains(., 'Confirmar')]",
        "//button[contains(., 'Autoriser')]",
        "//button[contains(., 'Continuer')]",
        "//button[contains(., 'Sélectionner')]",
        "//button[contains(., 'Confirmer')]",
        "//button[contains(., 'Zulassen')]",
        "//button[contains(., 'Weiter')]",
        "//button[contains(., 'Auswählen')]",
        "//button[contains(., 'Bestätigen')]",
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
            elements = driver.find_elements("xpath", selector)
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
                    if getattr(driver, "_native_navigation_click", False) is True:
                        continue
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


_OTP_INPUT_SELECTORS = (
    'input[autocomplete="one-time-code"]',
    'input[name="code"]',
    'input[name="otp"]',
    'input[inputmode="numeric"]',
    'input[placeholder*="验证码"]',
    'input[placeholder*="code" i]',
    'input[aria-label*="code" i]',
    'input[aria-label*="验证码"]',
    '//input[@type="text" or @type="tel" or @type="number"]',
)
_OTP_SUBMIT_SELECTORS_SELENIUM = (
    'button[type="submit"]',
    'button[data-dd-action-name="Continue"]',
    "//button[normalize-space(.)='Continue' or normalize-space(.)='继续' or normalize-space(.)='Continuar' "
    "or normalize-space(.)='Continuer' or normalize-space(.)='Weiter' or normalize-space(.)='Продолжить' "
    "or normalize-space(.)='続行']",
)
_OTP_RESEND_SELECTORS_SELENIUM = (
    "//button[contains(., 'Resend') or contains(., '重新发送') or contains(., 'Reenviar') "
    "or contains(., 'Renvoyer') or contains(., 'Erneut senden') or contains(., '再送信')]",
)
_OTP_SUBMIT_SELECTORS_PLAYWRIGHT = (
    'button[type="submit"]',
    'button[data-dd-action-name="Continue"]',
    "button:text-is('Continue')",
    "button:text-is('继续')",
    "button:text-is('Continuar')",
    "button:text-is('Continuer')",
    "button:text-is('Weiter')",
    "button:text-is('Продолжить')",
    "button:text-is('続行')",
)
_OTP_RESEND_SELECTORS_PLAYWRIGHT = (
    "button:has-text('Resend')",
    "button:has-text('重新发送')",
    "button:has-text('Reenviar')",
    "button:has-text('Renvoyer')",
    "button:has-text('Erneut senden')",
    "button:has-text('再送信')",
)


def _is_email_verification_url(url: str) -> bool:
    try:
        parsed = urlparse(str(url or ""))
    except Exception:
        return False
    if parsed.hostname != "auth.openai.com":
        return False
    path = parsed.path.rstrip("/") or "/"
    return (
        "email-verification" in path
        or path in ("/email-otp", "/email-otp-verification")
        or path.endswith("/email-otp")
    )


def _first_visible_selenium(driver, selectors):
    for selector in selectors:
        by = "xpath" if selector.startswith("//") else "css selector"
        try:
            elements = driver.find_elements(by, selector)
        except Exception:
            continue
        for element in list(elements or [])[:8]:
            try:
                if element.is_displayed() and element.is_enabled():
                    return element
            except Exception:
                continue
    return None


def _is_email_verification_page_selenium(driver, current_url: str) -> bool:
    if _is_email_verification_url(current_url):
        return True
    try:
        host = urlparse(str(current_url or "")).hostname
    except Exception:
        host = ""
    if host not in ("auth.openai.com", "platform.openai.com"):
        return False
    try:
        text = str(driver.execute_script(
            "return document.body ? (document.body.innerText || document.body.textContent || '') : '';"
        ) or "")
    except Exception:
        text = ""
    markers = (
        "check your inbox", "verification code", "código de verificación",
        "verificar tu correo", "检查你的收件箱", "验证码", "認証コード",
        "確認コード", "code de vérification", "bestätigungscode", "código",
    )
    if not any(marker in text.casefold() for marker in markers):
        return False
    return _first_visible_selenium(driver, _OTP_INPUT_SELECTORS) is not None


def _fill_and_submit_oauth_otp_selenium(driver, code: str) -> bool:
    input_element = _first_visible_selenium(driver, _OTP_INPUT_SELECTORS)
    if input_element is None:
        return False
    try:
        input_element.clear()
    except Exception:
        pass
    try:
        input_element.click()
    except Exception:
        pass
    try:
        input_element.send_keys(str(code))
    except Exception:
        try:
            driver.execute_script(
                "const el=arguments[0], value=arguments[1];"
                "const setter=Object.getOwnPropertyDescriptor(HTMLInputElement.prototype,'value')?.set;"
                "if(setter) setter.call(el,value); else el.value=value;"
                "el.dispatchEvent(new InputEvent('input',{bubbles:true,inputType:'insertText',data:value}));"
                "el.dispatchEvent(new Event('change',{bubbles:true}));",
                input_element,
                str(code),
            )
        except Exception:
            return False
    button = _first_visible_selenium(driver, _OTP_SUBMIT_SELECTORS_SELENIUM)
    if button is None:
        return False
    try:
        button.click()
    except Exception:
        if getattr(driver, "_native_navigation_click", False) is True:
            return False
        try:
            driver.execute_script("arguments[0].click();", button)
        except Exception:
            return False
    return True


def _click_resend_oauth_otp_selenium(driver) -> bool:
    button = _first_visible_selenium(driver, _OTP_RESEND_SELECTORS_SELENIUM)
    if button is None:
        return False
    try:
        button.click()
        return True
    except Exception:
        if getattr(driver, "_native_navigation_click", False) is True:
            return False
        try:
            driver.execute_script("arguments[0].click();", button)
            return True
        except Exception:
            return False


def _wait_after_oauth_otp_selenium(driver, deadline: float, max_wait: float = 12.0) -> bool:
    end = min(deadline, time.time() + max_wait)
    while time.time() < end:
        if _callback_from_selenium(driver):
            return True
        try:
            current = str(getattr(driver, "current_url", "") or "")
        except Exception:
            current = ""
        if current and not _is_email_verification_page_selenium(driver, current):
            return True
        time.sleep(0.35)
    return False


def _wait_for_oauth_otp(
    email: str,
    *,
    after_ts: float,
    used_codes: set[str],
    deadline: float,
    email_source: str | None = None,
) -> str:
    from core.email_provider import wait_for_otp
    from core.task_control import check_stop_requested

    last_code = ""
    while True:
        check_stop_requested()
        remaining = deadline - time.time()
        if remaining <= 0:
            raise OAuthDeadlineExceeded("等待 platform OAuth 邮箱验证码超时")
        try:
            wait_kwargs = {}
            if email_source:
                wait_kwargs["email_source"] = email_source
            code = str(wait_for_otp(
                email,
                after_ts=after_ts,
                max_wait=max(1, int(min(60, remaining))),
                **wait_kwargs,
            ) or "").strip()
        except Exception as exc:
            if time.time() >= deadline - 1.0:
                raise OAuthDeadlineExceeded("等待 platform OAuth 邮箱验证码超时") from exc
            raise
        if code and code not in used_codes:
            return code
        last_code = code or last_code
        if deadline - time.time() <= 0:
            raise OAuthDeadlineExceeded(
                f"等待 platform OAuth 新验证码超时: {last_code or '-'}"
            )
        time.sleep(0.5)


def authorize_platform_in_selenium(
    driver,
    email: str,
    *,
    proxy: str | None = None,
    timeout: int = 90,
    label: str = "Browser",
    excluded_otp_codes=None,
) -> dict:
    """在 Roxy/Cloak 当前 Selenium 标签页里继续授权并捕获 platform 回调。"""
    from core.task_control import check_stop_requested

    grant = create_platform_oauth_request(email)
    prefix = f"[{label}][PlatformOAuth]"
    logger.info("%s 使用当前注册会话继续授权：%s", prefix, email)
    oauth_started_at = time.time()
    otp_after_ts = oauth_started_at
    used_otp_codes = {
        str(code).strip() for code in (excluded_otp_codes or ()) if str(code).strip()
    }
    otp_attempts = 0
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
            logger.info("%s callback captured, state_match=True, exchanging code", prefix)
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
        if _is_email_verification_page_selenium(driver, current):
            if otp_attempts >= 3:
                raise PlatformOAuthError("platform OAuth 邮箱验证码连续失败")
            if otp_attempts:
                _click_resend_oauth_otp_selenium(driver)
                otp_after_ts = time.time()
                logger.info("%s 已点击重新发送邮箱验证码", prefix)
            logger.info(
                "%s 检测到邮箱验证码页，等待 platform OAuth 新验证码：%s（第 %s/3 次）",
                prefix, email, otp_attempts + 1,
            )
            code = _wait_for_oauth_otp(
                email,
                after_ts=otp_after_ts,
                used_codes=used_otp_codes,
                deadline=deadline,
            )
            used_otp_codes.add(code)
            if not _fill_and_submit_oauth_otp_selenium(driver, code):
                raise PlatformOAuthError(
                    "platform OAuth 验证码页存在，但找不到验证码输入框或继续按钮"
                )
            otp_attempts += 1
            logger.info("%s 已提交 platform OAuth 邮箱验证码，等待继续", prefix)
            _wait_after_oauth_otp_selenium(driver, deadline)
            continue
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
        "button:has-text('Permitir')",
        "button:has-text('Autorizar')",
        "button:has-text('Continuar')",
        "button:has-text('Seleccionar')",
        "button:has-text('Confirmar')",
        "button:has-text('Autoriser')",
        "button:has-text('Continuer')",
        "button:has-text('Sélectionner')",
        "button:has-text('Confirmer')",
        "button:has-text('Zulassen')",
        "button:has-text('Weiter')",
        "button:has-text('Auswählen')",
        "button:has-text('Bestätigen')",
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


def _first_visible_playwright(page, selectors):
    for selector in selectors:
        try:
            locator = page.locator(selector)
            count = min(int(locator.count()), 8)
        except Exception:
            continue
        for index in range(count):
            item = locator.nth(index)
            try:
                if item.is_visible() and item.is_enabled():
                    return item
            except Exception:
                continue
    return None


def _is_email_verification_page_playwright(page, current_url: str) -> bool:
    if _is_email_verification_url(current_url):
        return True
    try:
        host = urlparse(str(current_url or "")).hostname
    except Exception:
        host = ""
    if host not in ("auth.openai.com", "platform.openai.com"):
        return False
    try:
        text = str(page.evaluate(
            "() => document.body ? (document.body.innerText || document.body.textContent || '') : ''"
        ) or "")
    except Exception:
        text = ""
    markers = (
        "check your inbox", "verification code", "código de verificación",
        "verificar tu correo", "检查你的收件箱", "验证码", "認証コード",
        "確認コード", "code de vérification", "bestätigungscode", "código",
    )
    if not any(marker in text.casefold() for marker in markers):
        return False
    return _first_visible_playwright(page, _OTP_INPUT_SELECTORS) is not None


def _fill_and_submit_oauth_otp_playwright(page, code: str) -> bool:
    input_locator = _first_visible_playwright(page, _OTP_INPUT_SELECTORS)
    if input_locator is None:
        return False
    try:
        input_locator.fill(str(code))
    except Exception:
        return False
    button = _first_visible_playwright(page, _OTP_SUBMIT_SELECTORS_PLAYWRIGHT)
    if button is None:
        return False
    try:
        button.click(timeout=3000)
    except Exception:
        return False
    return True


def _click_resend_oauth_otp_playwright(page) -> bool:
    button = _first_visible_playwright(page, _OTP_RESEND_SELECTORS_PLAYWRIGHT)
    if button is None:
        return False
    try:
        button.click(timeout=3000)
        return True
    except Exception:
        return False


def _wait_after_oauth_otp_playwright(page, context, captured, deadline: float, max_wait: float = 12.0) -> bool:
    end = min(deadline, time.time() + max_wait)
    while time.time() < end:
        if _callback_from_playwright(page, context, captured):
            return True
        try:
            current = str(page.url or "")
        except Exception:
            current = ""
        if current and not _is_email_verification_page_playwright(page, current):
            return True
        time.sleep(0.35)
    return False


def authorize_platform_in_playwright(
    page,
    context,
    email: str,
    *,
    proxy: str | None = None,
    timeout: int = 90,
    label: str = "BrowserUse",
    excluded_otp_codes=None,
) -> dict:
    """在 Browser Use/Skyvern 当前 Playwright 页面里继续授权并捕获回调。"""
    from core.task_control import check_stop_requested

    grant = create_platform_oauth_request(email)
    prefix = f"[{label}][PlatformOAuth]"
    logger.info("%s 使用当前注册会话继续授权：%s", prefix, email)
    oauth_started_at = time.time()
    otp_after_ts = oauth_started_at
    used_otp_codes = {
        str(code).strip() for code in (excluded_otp_codes or ()) if str(code).strip()
    }
    otp_attempts = 0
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
                logger.info("%s callback captured, state_match=True, exchanging code", prefix)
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
            if _is_email_verification_page_playwright(page, current):
                if otp_attempts >= 3:
                    raise PlatformOAuthError("platform OAuth 邮箱验证码连续失败")
                if otp_attempts:
                    _click_resend_oauth_otp_playwright(page)
                    otp_after_ts = time.time()
                    logger.info("%s 已点击重新发送邮箱验证码", prefix)
                logger.info(
                    "%s 检测到邮箱验证码页，等待 platform OAuth 新验证码：%s（第 %s/3 次）",
                    prefix, email, otp_attempts + 1,
                )
                code = _wait_for_oauth_otp(
                    email,
                    after_ts=otp_after_ts,
                    used_codes=used_otp_codes,
                    deadline=deadline,
                )
                used_otp_codes.add(code)
                if not _fill_and_submit_oauth_otp_playwright(page, code):
                    raise PlatformOAuthError(
                        "platform OAuth 验证码页存在，但找不到验证码输入框或继续按钮"
                    )
                otp_attempts += 1
                logger.info("%s 已提交 platform OAuth 邮箱验证码，等待继续", prefix)
                _wait_after_oauth_otp_playwright(page, context, captured, deadline)
                continue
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
