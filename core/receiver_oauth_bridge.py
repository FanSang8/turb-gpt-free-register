# -*- coding: utf-8 -*-
"""通过接收端 OAuth bridge 完成授权：接收端持有 PKCE/state 并导入账号。"""
from __future__ import annotations

import logging
import time
from urllib.parse import urlparse

import pyotp

from core.push_to_api import finish_oauth, start_oauth

logger = logging.getLogger(__name__)

_PASSWORD_INPUTS = (
    'input[type="password"]',
    'input[name="password"]',
    'input[autocomplete="current-password"]',
    'input[autocomplete="new-password"]',
)
_EMAIL_INPUTS = (
    'input[type="email"]',
    'input[name="email"]',
    'input[name="username"]',
    'input[autocomplete*="email"]',
)
_PW_SUBMIT_SELECTORS = (
    "button[type='submit']",
    "button:has-text('Continue')",
    "button:has-text('继续')",
    "button:has-text('Continuar')",
)


class ReceiverOAuthError(RuntimeError):
    """接收端 OAuth 浏览器授权或回调提交流程失败。"""


def _oauth_timeout(value=None) -> int:
    if value is None:
        try:
            from config import push_to_api as cfg
            value = getattr(cfg, "PLATFORM_OAUTH_TIMEOUT", 90)
        except Exception:
            value = 90
    return max(180, int(value or 90))


def _failed_metadata(message: str, *, failure_kind: str = "other", receiver_import=None) -> dict:
    result = {
        "status": "failed",
        "ok": False,
        "message": str(message or "接收端 OAuth 未完成")[:500],
        "delivery": "receiver_oauth",
        "failure_kind": failure_kind,
    }
    if isinstance(receiver_import, dict):
        result["receiver_import"] = dict(receiver_import)
    return result


def _success_metadata(result: dict) -> dict:
    return {
        "status": "success",
        "ok": True,
        "message": str((result or {}).get("message") or "接收端 OAuth 已完成并导入账号"),
        "delivery": "receiver_oauth",
        "has_refresh_token": True,
        "receiver_import": dict(result or {}),
    }


def _submit_selenium_value(driver, selectors, value: str, *, label: str) -> bool:
    from core.platform_oauth import _first_visible_selenium
    from core.roxy_registration import _human_click, _human_type_text

    element = _first_visible_selenium(driver, selectors)
    if element is None:
        return False
    _human_type_text(driver, element, str(value), clear=True)
    button = driver.execute_script(r"""
      const input = arguments[0];
      if (!input) return null;
      const visible = el => !!el && !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
      const enabled = el => !el.disabled && String(el.getAttribute('aria-disabled') || '').toLowerCase() !== 'true';
      const form = input.closest('form');
      const scope = form || document;
      const buttons = [...scope.querySelectorAll('button,input[type="submit"]')]
        .filter(el => visible(el) && enabled(el));
      const typed = buttons.filter(el => (el.getAttribute('type') || '').toLowerCase() === 'submit');
      return typed[0] || buttons.find(el => /continue|next|sign in|log in/i.test(el.textContent || el.value || '')) || null;
    """, element)
    if button is not None:
        try:
            _human_click(driver, button, label=label)
        except Exception:
            driver.execute_script("arguments[0].click();", button)
        return True
    driver.execute_script(r"""
      const input = arguments[0];
      if (input && input.form && typeof input.form.requestSubmit === 'function') input.form.requestSubmit();
    """, element)
    return True


def _submit_playwright_value(page, selectors, value: str) -> bool:
    from core.platform_oauth import _first_visible_playwright

    element = _first_visible_playwright(page, selectors)
    if element is None:
        return False
    element.fill(str(value))
    button = None
    try:
        form = element.locator("xpath=ancestor::form[1]")
        candidate = form.locator("button[type='submit'], input[type='submit']").first
        if candidate.count() and candidate.is_visible() and candidate.is_enabled():
            button = candidate
    except Exception:
        button = None
    if button is None:
        button = _first_visible_playwright(page, _PW_SUBMIT_SELECTORS)
    if button is not None:
        button.click(timeout=3000)
    else:
        element.press("Enter")
    return True


def _mfa_page(url: str) -> bool:
    return "/mfa-challenge" in str(url or "").lower()


def _capture_callback_selenium(
    driver,
    email: str,
    authorize_url: str,
    *,
    password: str,
    email_source: str | None,
    totp_secret: str | None,
    excluded_otp_codes,
    timeout: int,
) -> str:
    from core.platform_oauth import (
        OAuthDeadlineExceeded,
        _callback_from_selenium,
        _click_oauth_continue_selenium,
        _click_resend_oauth_otp_selenium,
        _fill_and_submit_oauth_otp_selenium,
        _first_visible_selenium,
        _is_email_verification_page_selenium,
        _is_oauth_consent_page,
        _normalize_flow_url,
        _url_for_log,
        _wait_after_oauth_otp_selenium,
        _wait_for_oauth_otp,
    )
    from core.roxy_registration import _is_login_password_page, _is_signup_password_page
    from core.task_control import check_stop_requested

    used_otp_codes = {
        str(code).strip() for code in (excluded_otp_codes or ()) if str(code).strip()
    }
    deadline = time.time() + timeout
    otp_after_ts = time.time() - 2.0
    email_submitted = False
    password_submitted = False
    mfa_submitted = False
    otp_attempts = 0
    otp_wait_retries = 0
    last_url = ""
    check_stop_requested()
    try:
        driver.get(authorize_url)
    except Exception:
        if not _callback_from_selenium(driver):
            raise
    while time.time() < deadline:
        check_stop_requested()
        callback = _callback_from_selenium(driver)
        if callback:
            logger.info("[ReceiverOAuth] callback captured: %s", _url_for_log(callback))
            return callback
        try:
            current = str(getattr(driver, "current_url", "") or "")
        except Exception:
            current = ""
        if current and current != "about:blank":
            _normalize_flow_url(current)
        if current and current != last_url:
            last_url = current
            logger.debug("[ReceiverOAuth] 当前 URL: %s", _url_for_log(current))

        if _mfa_page(current):
            if not totp_secret:
                raise ReceiverOAuthError("OAuth 登录要求 TOTP，但没有可用的 TOTP secret")
            if mfa_submitted:
                time.sleep(2)
                continue
            code = pyotp.TOTP(str(totp_secret)).now()
            if not _fill_and_submit_oauth_otp_selenium(driver, code):
                raise ReceiverOAuthError("OAuth TOTP 页面找不到验证码输入框或提交按钮")
            mfa_submitted = True
            time.sleep(1.5)
            continue

        if _is_email_verification_page_selenium(driver, current):
            if otp_attempts >= 3:
                raise ReceiverOAuthError("OAuth 邮箱验证码连续失败")
            if otp_attempts:
                _click_resend_oauth_otp_selenium(driver)
                otp_after_ts = time.time()
            try:
                code = _wait_for_oauth_otp(
                    email,
                    after_ts=otp_after_ts,
                    used_codes=used_otp_codes,
                    deadline=deadline,
                    email_source=email_source,
                )
            except OAuthDeadlineExceeded:
                raise
            except Exception as exc:
                if time.time() >= deadline - 1 or otp_wait_retries >= 3:
                    raise OAuthDeadlineExceeded("等待 OAuth 邮箱验证码超时") from exc
                otp_wait_retries += 1
                logger.warning("[ReceiverOAuth] 等待验证码超时，重新发送后继续：%s", type(exc).__name__)
                try:
                    _click_resend_oauth_otp_selenium(driver)
                except Exception:
                    pass
                otp_after_ts = time.time()
                continue
            used_otp_codes.add(code)
            if not _fill_and_submit_oauth_otp_selenium(driver, code):
                raise ReceiverOAuthError("OAuth 邮箱验证码页面找不到输入框或提交按钮")
            otp_attempts += 1
            logger.info("[ReceiverOAuth] 已提交 OAuth 邮箱验证码（第 %s/3 次）", otp_attempts)
            _wait_after_oauth_otp_selenium(driver, deadline)
            continue

        if _is_signup_password_page(driver):
            raise ReceiverOAuthError("OAuth 重新登录进入了创建密码页，停止继续")
        if _is_login_password_page(driver) or _first_visible_selenium(driver, _PASSWORD_INPUTS) is not None:
            if not password:
                raise ReceiverOAuthError("OAuth 重新登录需要账号密码，但没有保存的注册密码")
            if password_submitted:
                time.sleep(0.5)
                continue
            if not _submit_selenium_value(driver, _PASSWORD_INPUTS, password, label="receiver_oauth_password"):
                time.sleep(0.5)
                continue
            password_submitted = True
            otp_after_ts = time.time()
            logger.info("[ReceiverOAuth] 已提交 OAuth 登录密码，等待下一步")
            time.sleep(1.2)
            continue

        if _first_visible_selenium(driver, _EMAIL_INPUTS) is not None:
            if email_submitted:
                time.sleep(0.5)
                continue
            if not _submit_selenium_value(driver, _EMAIL_INPUTS, email, label="receiver_oauth_email"):
                time.sleep(0.5)
                continue
            email_submitted = True
            otp_after_ts = time.time()
            logger.info("[ReceiverOAuth] 已提交 OAuth 登录邮箱，等待下一步")
            time.sleep(1.2)
            continue

        if _is_oauth_consent_page(current):
            _click_oauth_continue_selenium(driver)
        time.sleep(0.35)
    raise OAuthDeadlineExceeded(f"等待接收端 OAuth 回调超时，最后 URL={_url_for_log(last_url)}")


def run_receiver_oauth_in_selenium(
    driver,
    email: str,
    *,
    password: str,
    email_source: str | None = None,
    totp_secret: str | None = None,
    excluded_otp_codes=None,
    timeout=None,
    label: str = "Browser",
) -> dict:
    """用当前注册浏览器打开接收端授权链接，并把回调提交给接收端兑换/导入。"""
    started = start_oauth(email)
    if not started.get("ok"):
        return _failed_metadata(started.get("message") or "接收端 OAuth 启动失败")
    session_id = started["session_id"]
    logger.info("[%s][ReceiverOAuth] 已从接收端取得授权链接：%s", label, email)
    try:
        callback = _capture_callback_selenium(
            driver,
            email,
            started["authorize_url"],
            password=str(password or ""),
            email_source=email_source,
            totp_secret=totp_secret,
            excluded_otp_codes=excluded_otp_codes,
            timeout=_oauth_timeout(timeout),
        )
    except Exception as exc:
        from core.platform_oauth import OAuthDeadlineExceeded
        kind = "timeout" if isinstance(exc, OAuthDeadlineExceeded) else "other"
        message = f"接收端 OAuth 授权失败: {type(exc).__name__}: {str(exc)[:300]}"
        logger.warning("[%s][ReceiverOAuth] %s", label, message)
        return _failed_metadata(
            message, failure_kind=kind,
            receiver_import={"ok": False, "status": "skipped", "message": message},
        )
    result = finish_oauth(session_id, callback)
    if not result.get("ok"):
        message = result.get("message") or "接收端 OAuth 导入失败"
        logger.warning("[%s][ReceiverOAuth] 回调提交失败：%s", label, message)
        return _failed_metadata(message, receiver_import=result)
    logger.info("[%s][ReceiverOAuth] 接收端 OAuth 导入成功：%s", label, result.get("message"))
    return _success_metadata(result)


def _capture_callback_playwright(
    page,
    context,
    email: str,
    authorize_url: str,
    *,
    password: str,
    email_source: str | None,
    totp_secret: str | None,
    excluded_otp_codes,
    timeout: int,
) -> str:
    from core.platform_oauth import (
        OAuthDeadlineExceeded,
        _callback_from_playwright,
        _click_oauth_continue_playwright,
        _click_resend_oauth_otp_playwright,
        _fill_and_submit_oauth_otp_playwright,
        _first_visible_playwright,
        _is_email_verification_page_playwright,
        _is_oauth_consent_page,
        _is_platform_callback,
        _normalize_flow_url,
        _url_for_log,
        _wait_after_oauth_otp_playwright,
        _wait_for_oauth_otp,
    )
    from core.task_control import check_stop_requested

    used_otp_codes = {
        str(code).strip() for code in (excluded_otp_codes or ()) if str(code).strip()
    }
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
            page.goto(authorize_url, wait_until="domcontentloaded", timeout=timeout * 1000)
        except Exception:
            if not _callback_from_playwright(page, context, captured):
                raise
        deadline = time.time() + timeout
        otp_after_ts = time.time() - 2.0
        email_submitted = password_submitted = mfa_submitted = False
        otp_attempts = otp_wait_retries = 0
        last_url = ""
        while time.time() < deadline:
            check_stop_requested()
            callback = _callback_from_playwright(page, context, captured)
            if callback:
                logger.info("[ReceiverOAuth] callback captured: %s", _url_for_log(callback))
                return callback
            try:
                current = str(page.url or "")
            except Exception:
                current = ""
            if current and current != last_url:
                last_url = current
                logger.debug("[ReceiverOAuth] 当前 URL: %s", _url_for_log(current))
            if current and current != "about:blank":
                _normalize_flow_url(current)
            if _mfa_page(current):
                if not totp_secret:
                    raise ReceiverOAuthError("OAuth 登录要求 TOTP，但没有可用的 TOTP secret")
                if not mfa_submitted:
                    if not _fill_and_submit_oauth_otp_playwright(page, pyotp.TOTP(str(totp_secret)).now()):
                        raise ReceiverOAuthError("OAuth TOTP 页面找不到验证码输入框或提交按钮")
                    mfa_submitted = True
                time.sleep(1.0)
                continue
            if _is_email_verification_page_playwright(page, current):
                if otp_attempts >= 3:
                    raise ReceiverOAuthError("OAuth 邮箱验证码连续失败")
                if otp_attempts:
                    _click_resend_oauth_otp_playwright(page)
                    otp_after_ts = time.time()
                try:
                    code = _wait_for_oauth_otp(
                        email,
                        after_ts=otp_after_ts,
                        used_codes=used_otp_codes,
                        deadline=deadline,
                        email_source=email_source,
                    )
                except OAuthDeadlineExceeded:
                    raise
                except Exception as exc:
                    if time.time() >= deadline - 1 or otp_wait_retries >= 3:
                        raise OAuthDeadlineExceeded("等待 OAuth 邮箱验证码超时") from exc
                    otp_wait_retries += 1
                    try:
                        _click_resend_oauth_otp_playwright(page)
                    except Exception:
                        pass
                    otp_after_ts = time.time()
                    continue
                used_otp_codes.add(code)
                if not _fill_and_submit_oauth_otp_playwright(page, code):
                    raise ReceiverOAuthError("OAuth 邮箱验证码页面找不到输入框或提交按钮")
                otp_attempts += 1
                _wait_after_oauth_otp_playwright(page, context, captured, deadline)
                continue
            if "/create-account/password" in current.lower():
                raise ReceiverOAuthError("OAuth 重新登录进入了创建密码页，停止继续")
            if _first_visible_playwright(page, _PASSWORD_INPUTS) is not None:
                if not password:
                    raise ReceiverOAuthError("OAuth 重新登录需要账号密码，但没有保存的注册密码")
                if not password_submitted:
                    if not _submit_playwright_value(page, _PASSWORD_INPUTS, password):
                        raise ReceiverOAuthError("OAuth 密码页面提交失败")
                    password_submitted = True
                    otp_after_ts = time.time()
                time.sleep(1.0)
                continue
            if _first_visible_playwright(page, _EMAIL_INPUTS) is not None:
                if not email_submitted:
                    if not _submit_playwright_value(page, _EMAIL_INPUTS, email):
                        raise ReceiverOAuthError("OAuth 邮箱页面提交失败")
                    email_submitted = True
                    otp_after_ts = time.time()
                time.sleep(1.0)
                continue
            if _is_oauth_consent_page(current):
                _click_oauth_continue_playwright(page)
            time.sleep(0.35)
        raise OAuthDeadlineExceeded(f"等待接收端 OAuth 回调超时，最后 URL={_url_for_log(last_url)}")
    finally:
        try:
            page.remove_listener("request", remember)
        except Exception:
            pass
        try:
            context.remove_listener("request", remember)
        except Exception:
            pass


def run_receiver_oauth_in_playwright(
    page,
    context,
    email: str,
    *,
    password: str,
    email_source: str | None = None,
    totp_secret: str | None = None,
    excluded_otp_codes=None,
    timeout=None,
    label: str = "BrowserUse",
) -> dict:
    started = start_oauth(email)
    if not started.get("ok"):
        return _failed_metadata(started.get("message") or "接收端 OAuth 启动失败")
    try:
        callback = _capture_callback_playwright(
            page, context, email, started["authorize_url"],
            password=str(password or ""), email_source=email_source,
            totp_secret=totp_secret, excluded_otp_codes=excluded_otp_codes,
            timeout=_oauth_timeout(timeout),
        )
    except Exception as exc:
        from core.platform_oauth import OAuthDeadlineExceeded
        kind = "timeout" if isinstance(exc, OAuthDeadlineExceeded) else "other"
        message = f"接收端 OAuth 授权失败: {type(exc).__name__}: {str(exc)[:300]}"
        logger.warning("[%s][ReceiverOAuth] %s", label, message)
        return _failed_metadata(
            message, failure_kind=kind,
            receiver_import={"ok": False, "status": "skipped", "message": message},
        )
    result = finish_oauth(started["session_id"], callback)
    if not result.get("ok"):
        message = result.get("message") or "接收端 OAuth 导入失败"
        return _failed_metadata(message, receiver_import=result)
    logger.info("[%s][ReceiverOAuth] 接收端 OAuth 导入成功：%s", label, result.get("message"))
    return _success_metadata(result)


def run_receiver_oauth_with_camoufox(
    email: str,
    *,
    password: str,
    proxy=None,
    email_source: str | None = None,
    totp_secret: str | None = None,
    excluded_otp_codes=None,
    timeout=None,
    label: str = "Protocol",
) -> dict:
    """协议注册路径用独立 Camoufox 浏览器完成接收端 OAuth。"""
    from core.camoufox_driver import build_camoufox_driver

    driver = None
    try:
        driver, _opened = build_camoufox_driver(proxy=proxy)
        return run_receiver_oauth_in_selenium(
            driver, email, password=password, email_source=email_source,
            totp_secret=totp_secret, excluded_otp_codes=excluded_otp_codes,
            timeout=timeout, label=label,
        )
    finally:
        if driver is not None:
            try:
                driver.quit()
            except Exception:
                pass
