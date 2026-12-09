"""Camoufox entry point, sharing the maintained browser page workflow."""
from __future__ import annotations

import logging
import random

from config import camoufox as _cfg
from config import proxy as _proxy_cfg
from core.camoufox_driver import build_camoufox_driver
from core.cloakbrowser_registration import run_browser_registration

logger = logging.getLogger(__name__)


def _proxy_candidates(proxy, max_attempts: int) -> list[str | None]:
    """为本次注册准备有限的代理候选，保留显式代理/直连语义。"""
    if proxy is not None or not bool(_cfg.CAMOUFOX_USE_PROXY):
        return [proxy]
    pool = [str(value or "").strip() for value in getattr(_proxy_cfg, "PROXY_POOL", [])]
    pool = [value for value in pool if value]
    if not pool:
        return [None]
    random.SystemRandom().shuffle(pool)
    return pool[:max(1, int(max_attempts))]


def run_camoufox_registration(
    email, name, birthday, proxy=None, otp_code=None, batch_dir=None,
    on_email_acquired=None,
):
    try:
        max_attempts = max(
            1,
            min(5, int(getattr(_cfg, "CAMOUFOX_PROXY_MAX_ATTEMPTS", 3) or 3)),
        )
    except (TypeError, ValueError):
        max_attempts = 3
    candidates = _proxy_candidates(proxy, max_attempts)
    current_email = email
    last_result = None
    for attempt, candidate in enumerate(candidates, start=1):
        result = run_browser_registration(
            email=current_email, name=name, birthday=birthday, proxy=candidate,
            otp_code=otp_code, batch_dir=batch_dir,
            on_email_acquired=on_email_acquired,
            driver_builder=build_camoufox_driver,
            keep_browser_open=bool(_cfg.CAMOUFOX_KEEP_BROWSER_OPEN),
            label="Camoufox", metadata_key="camoufox", supports_codex=False,
            retry_proxy_on_startup=True,
        )
        result["proxy_attempt"] = attempt
        result["proxy_attempts"] = len(candidates)
        last_result = result
        if result.get("success") or not result.get("proxy_retryable") or attempt >= len(candidates):
            result.pop("proxy_retryable", None)
            return result
        current_email = result.get("email") or current_email
        logger.warning(
            "[Camoufox注册] 第 %s 个代理在邮箱提交前失败，切换代理重试（%s/%s）：%s",
            attempt, attempt + 1, len(candidates),
            str(result.get("error") or "unknown")[:240],
        )
    if last_result is not None:
        last_result.pop("proxy_retryable", None)
        return last_result
    return {"success": False, "email": current_email, "error": "没有可用的 Camoufox 代理尝试"}
