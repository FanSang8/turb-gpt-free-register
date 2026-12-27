# -*- coding: utf-8 -*-
"""通过 CloakBrowser + Playwright 适配层执行 ChatGPT 注册。"""
from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Callable

from config import cloakbrowser as _cfg
from config import twofa as _twofa_cfg
from core.account_export import save_account_data, post_register_dwell
from core.registration_output import ephemeral_registration
from core.browser_data_saver import BrowserDataSaver
from core.browser_traffic import PlaywrightTrafficTracker, merge_proxy_transport_traffic
from core.cloakbrowser_driver import build_cloak_driver
from core.email_provider import acquire_email_after_input, wait_for_otp, resolve_email_source
from core.humanize import delay as human_delay

# 复用 Roxy 注册流程里已维护好的页面操作函数。
from core.roxy_registration import (  # noqa: F401
    _maybe_accept, _submit_email_and_wait_next, _fill_password_page_if_present,
    _clear_otp_inputs, _type_otp, _click_continue, _wait_after_email_otp_submit,
    _click_resend_email_otp, _complete_profile_page, _fetch_chatgpt_session, _check_manual_stop,
)

logger = logging.getLogger(__name__)


def _is_transient_proxy_error(exc: BaseException) -> bool:
    """识别浏览器启动/首屏导航阶段可安全换代理重试的错误。"""
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in (
        "ns_error_net_reset",
        "err_proxy",
        "proxyerror",
        "proxy error",
        "tunnel connection failed",
        "connection reset",
        "connection refused",
        "connection timed out",
        "timed out",
        "targetclosederror",
        "browser has been closed",
        "page, context or browser has been closed",
    ))


def run_cloak_registration(
    email: str | None,
    name: str,
    birthday: str,
    proxy: str = None,
    otp_code: str = None,
    batch_dir: Path | None = None,
    on_email_acquired: Callable[[str], None] | None = None,
) -> dict:
    """CloakBrowser 自动化注册入口。"""
    return run_browser_registration(
        email, name, birthday, proxy, otp_code, batch_dir, on_email_acquired,
        driver_builder=build_cloak_driver,
        keep_browser_open=bool(_cfg.CLOAK_KEEP_BROWSER_OPEN),
    )


def run_browser_registration(
    email, name, birthday, proxy=None, otp_code=None, batch_dir=None,
    on_email_acquired=None, *, driver_builder, keep_browser_open=False,
    label="Cloak", metadata_key="cloakbrowser", supports_codex=True,
    retry_proxy_on_startup=False,
) -> dict:
    """Shared page workflow; each invocation owns its driver and settings."""
    prefix = f"[{label}注册]"
    driver = None
    opened = None
    create_acknowledged = False
    openai_password: str | None = None
    password_checkpoint_saved = False
    traffic_tracker: PlaywrightTrafficTracker | None = None
    data_saver: BrowserDataSaver | None = None
    network_traffic: dict | None = None
    email_submitted = False
    try:
        driver, opened = driver_builder(proxy=proxy)
        try:
            traffic_tracker = PlaywrightTrafficTracker(driver.context, label=label)
        except Exception as exc:
            # 统计失败不应影响注册主流程。
            logger.warning("%s 初始化浏览器流量统计失败，继续注册：%s: %s", prefix, type(exc).__name__, str(exc)[:180])
        data_saver = BrowserDataSaver(label=label)
        if traffic_tracker is not None:
            traffic_tracker.attach_data_saver(data_saver)
        data_saver.install_playwright(driver.context)
        logger.info("%s 开始：%s，profile=%s", prefix, email, opened.profile_id)

        otp_after_ts = time.time()
        logger.info("%s 打开登录页：https://chatgpt.com/auth/login", prefix)
        driver.get("https://chatgpt.com/auth/login")
        human_delay("navigate")
        _maybe_accept(driver)
        _check_manual_stop()

        def _email_supplier_after_input() -> str:
            nonlocal email
            _check_manual_stop()
            email = acquire_email_after_input(email)
            if on_email_acquired:
                on_email_acquired(email)
            return email

        next_state = _submit_email_and_wait_next(
            driver,
            email,
            attempts=3,
            email_supplier=_email_supplier_after_input,
        )
        email_submitted = True
        _check_manual_stop()

        # 如果邮箱提交后直接进入验证码页，也尝试点击“使用密码继续”进入密码创建页；
        # _fill_password_page_if_present 会在设置成功后返回本次 OpenAI 注册密码。
        openai_password = _fill_password_page_if_present(driver, email, timeout=25)
        _check_manual_stop()
        if isinstance(openai_password, str) and openai_password:
            from core.protocol_registration import checkpoint_registration_password_data
            raw_info = opened.raw if opened and isinstance(opened.raw, dict) else {}
            checkpoint_proxy = str(raw_info.get("proxy_pool_target") or proxy or "").strip() or None
            checkpoint_registration_password_data(
                email,
                openai_password,
                proxy_used=checkpoint_proxy,
            )
            password_checkpoint_saved = True

        current_otp = otp_code
        max_otp_attempts = 3
        for otp_attempt in range(1, max_otp_attempts + 1):
            if current_otp is None:
                logger.info("%s[OTP] 等待验证码：%s（第 %s/%s 次）", prefix, email, otp_attempt, max_otp_attempts)
                try:
                    current_otp = wait_for_otp(email, after_ts=otp_after_ts)
                except Exception as exc:
                    if otp_attempt >= max_otp_attempts:
                        raise
                    logger.warning(
                        "%s[OTP] 一直未收到验证码，点击“重新发送电子邮件”后继续等待（下一轮 %s/%s）：%s: %s",
                        prefix,
                        otp_attempt + 1,
                        max_otp_attempts,
                        type(exc).__name__,
                        str(exc)[:180],
                    )
                    otp_after_ts = time.time()
                    _click_resend_email_otp(driver, timeout=25)
                    human_delay("api")
                    current_otp = None
                    continue
            logger.info("%s[OTP] 收到验证码：%s", prefix, current_otp)
            _clear_otp_inputs(driver)
            _type_otp(driver, current_otp)
            human_delay("otp_input")
            try:
                _click_continue(driver)
            except Exception as exc:
                logger.info("%s[OTP] 未找到显式提交按钮，继续等待页面状态：%s", prefix, str(exc)[:120])

            outcome = _wait_after_email_otp_submit(driver, timeout=10)
            if outcome == "accepted":
                break
            if otp_attempt >= max_otp_attempts:
                raise RuntimeError("邮箱验证码连续错误/过期，已达到最大重试次数")
            otp_after_ts = time.time()
            _click_resend_email_otp(driver, timeout=25)
            human_delay("api")
            current_otp = None

        profile_submitted = _complete_profile_page(driver, name, birthday, timeout=60)
        if profile_submitted:
            create_acknowledged = True
            human_delay("post_auth")

        session_info = _fetch_chatgpt_session(driver, timeout=120)
        access_token = session_info["accessToken"]
        raw_info = opened.raw if opened and isinstance(opened.raw, dict) else {}
        recorded_proxy = str(raw_info.get("proxy_pool_target") or proxy or "").strip() or None
        refresh_token = None
        id_token = None
        platform_oauth = {
            "status": "skipped",
            "ok": True,
            "message": "PLATFORM_OAUTH_ENABLED=False",
        }
        from config.batch_policy import oauth_enabled
        from config import push_to_api as _push_cfg
        if oauth_enabled():
            from core.platform_oauth import (
                attempt_platform_oauth,
                authorize_platform_in_selenium,
                resolve_browser_oauth_proxy,
            )
            oauth_proxy, recorded_proxy = resolve_browser_oauth_proxy(raw_info, proxy)
            logger.info("%s[PlatformOAuth] 使用当前注册会话继续授权：%s", prefix, email)
            platform_tokens, platform_oauth = attempt_platform_oauth(
                lambda: authorize_platform_in_selenium(
                    driver,
                    email,
                    proxy=oauth_proxy,
                    timeout=int(getattr(_push_cfg, "PLATFORM_OAUTH_TIMEOUT", 90) or 90),
                    label=label,
                    excluded_otp_codes={current_otp} if current_otp else None,
                )
            )
            if platform_tokens:
                access_token = platform_tokens["access_token"]
                refresh_token = platform_tokens.get("refresh_token") or None
                id_token = platform_tokens.get("id_token") or None
                logger.info("%s[PlatformOAuth] 成功：%s，已取得 AT/RT", prefix, email)
            else:
                logger.warning("%s[PlatformOAuth] 失败：%s，自动回退 Web Session AT", prefix, email)
        logger.info("%s 已拿到 accessToken：%s", prefix, email)

        if _twofa_cfg.ENABLE_2FA:
            logger.warning("%s 当前浏览器路径暂不执行 2FA 设置，已跳过", prefix)
        totp_secret = None

        codex_result = {
            "status": "skipped",
            "ok": True,
            "message": "ENABLE_CODEX_AUTO=False，跳过 Codex",
        }
        try:
            from config import codex as _codex_cfg
            if not supports_codex:
                codex_result["message"] = f"{label} 暂不支持 Codex OAuth，已跳过"
                logger.info("%s %s", prefix, codex_result["message"])
            elif not ephemeral_registration() and bool(getattr(_codex_cfg, "ENABLE_CODEX_AUTO", False)):
                from core.roxy_codex_oauth import run_roxy_codex_oauth
                logger.info("%s[Codex] ENABLE_CODEX_AUTO=True，复用当前浏览器窗口执行 Codex 授权", prefix)
                _check_manual_stop()
                codex_result = run_roxy_codex_oauth(
                    email,
                    reuse_existing_profile=True,
                    existing_driver=driver,
                    existing_opened=opened,
                    force=True,
                    clear_existing_state=True,
                )
            else:
                logger.info("%s[Codex] 注册后跳过 Codex OAuth", prefix)
        except Exception as exc:
            codex_result = {"status": "failed", "ok": False, "message": f"{type(exc).__name__}: {str(exc)[:180]}"}

        # 统计注册浏览器关闭前的完整会话；注册后停留期间的网络请求也计入。
        if not ephemeral_registration():
            post_register_dwell(email, label=f"{label}注册")
        if traffic_tracker is not None:
            network_traffic = traffic_tracker.stop()
        network_traffic = merge_proxy_transport_traffic(network_traffic, driver.proxy_transport_snapshot(), label=label)
        if data_saver is not None:
            try:
                data_saver.stop()
            except Exception:
                logger.debug("%s 停止省流量统计失败", prefix, exc_info=True)
        account_id = save_account_data(
            email=email,
            access_token=access_token,
            totp_secret=totp_secret,
            email_source=resolve_email_source(email),
            proxy_used=recorded_proxy,
            batch_dir=batch_dir,
            extra={
                "registration_stage": "complete",
                "user": session_info.get("user"),
                "account": session_info.get("account"),
                "expires": session_info.get("expires"),
                metadata_key: {"profile_id": opened.profile_id, "open_result": opened.raw},
                "registration_password": openai_password,
                "refresh_token": refresh_token,
                "id_token": id_token,
                "platform_oauth": platform_oauth,
                "codex": codex_result,
                "network_traffic": network_traffic,
            },
        )
        from core.platform_oauth import oauth_rt_satisfied
        codex_ok = codex_result.get("ok") or codex_result.get("status") == "skipped"
        oauth_ok = oauth_rt_satisfied(platform_oauth)
        task_ok = codex_ok and oauth_ok
        task_error = None
        if not oauth_ok:
            task_error = f"Platform OAuth 未完成: {platform_oauth.get('message', '未知')}"
        elif not codex_ok:
            task_error = f"Codex 未完成: {codex_result.get('message')}"
        return {
            "success": bool(task_ok),
            "email": email,
            "account_id": account_id,
            "access_token": access_token,
            "totp_secret": totp_secret,
            "codex": codex_result,
            "platform_oauth": platform_oauth,
            "network_traffic": network_traffic,
            "error": task_error,
        }
    except Exception as exc:
        if traffic_tracker is not None:
            try:
                network_traffic = traffic_tracker.stop()
            except Exception:
                pass
        if driver is not None:
            network_traffic = merge_proxy_transport_traffic(network_traffic, driver.proxy_transport_snapshot(), label=label)
        if data_saver is not None:
            try:
                data_saver.stop()
            except Exception:
                logger.debug("%s 停止省流量统计失败", prefix, exc_info=True)
        from core.registration_service import StopRequested
        if isinstance(exc, StopRequested):
            raise
        logger.error("%s 失败：%s: %s", prefix, type(exc).__name__, exc)
        logger.debug("%s 失败详情", prefix, exc_info=True)
        try:
            if email and not password_checkpoint_saved:
                from core.email_provider import release_email
                release_email(email, status="failed" if create_acknowledged else "available", note=f"{label}注册失败: {str(exc)[:180]}")
            elif email:
                from core.email_provider import finalize_consumed_registration_email
                finalize_consumed_registration_email(email, note=f"{label}注册失败: {str(exc)[:180]}")
                logger.info("%s 已保存注册密码，保留账号和邮箱状态供继续注册/重新授权：%s", prefix, email)
        except Exception:
            pass
        return {
            "success": False,
            "email": email,
            "network_traffic": network_traffic,
            "error": f"{type(exc).__name__}: {str(exc)[:300]}",
            "proxy_retryable": bool(
                retry_proxy_on_startup
                and not email_submitted
                and (driver is None or _is_transient_proxy_error(exc))
            ),
        }
    finally:
        if traffic_tracker is not None:
            try:
                traffic_tracker.stop()
            except Exception:
                pass
        if data_saver is not None:
            try:
                data_saver.stop()
            except Exception:
                logger.debug("%s 停止省流量统计失败", prefix, exc_info=True)
        if driver and (ephemeral_registration() or not keep_browser_open):
            try:
                driver.quit()
            except Exception:
                pass
