import base64
import hashlib
import json
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest

from config import push_to_api as cfg
from core import platform_oauth


def _jwt(payload):
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"e30.{body}.signature"


def test_oauth_otp_timeout_error_does_not_include_used_code(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(platform_oauth.time, "time", lambda: clock[0])

    def wait_for_otp(*args, **kwargs):
        clock[0] = 2.0
        return "123456"

    monkeypatch.setattr("core.email_provider.wait_for_otp", wait_for_otp)
    with pytest.raises(platform_oauth.OAuthDeadlineExceeded) as caught:
        platform_oauth._wait_for_oauth_otp(
            "user@example.test", after_ts=0.0,
            used_codes={"123456"}, deadline=1.0,
        )

    assert "123456" not in str(caught.value)


def _claims(email):
    return {
        "exp": 4102444800,
        "https://api.openai.com/profile": {"email": email},
        "https://api.openai.com/auth": {"chatgpt_account_id": "acct-123"},
    }


class _Response:
    def __init__(self, status=200, payload=None, headers=None, text=""):
        self.status_code = status
        self._payload = payload if payload is not None else {}
        self.headers = headers or {}
        self.text = text or (json.dumps(self._payload) if payload is not None else "")

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class _ProtocolSession:
    def __init__(self, get_response, token_response):
        self.get_response = get_response
        self.token_response = token_response
        self.get_calls = []
        self.post_calls = []

    def get_auth_navigate_headers(self, **kwargs):
        return {"referer": kwargs.get("referer", "")}

    def get_chatgpt_navigate_headers(self, **kwargs):
        return {"referer": kwargs.get("referer", "")}

    def get_auth_headers(self, **kwargs):
        return {"referer": kwargs.get("referer", "")}

    def get(self, url, headers=None, allow_redirects=True):
        self.get_calls.append({"url": url, "headers": headers, "allow_redirects": allow_redirects})
        return self.get_response

    def post(self, url, headers=None, json=None, **kwargs):
        self.post_calls.append({"url": url, "headers": headers, "json": json, "kwargs": kwargs})
        return self.token_response

    def sync_device_id_from_cookies(self, host):
        return ""


def test_authorize_request_uses_platform_pkce_without_forced_relogin():
    grant = platform_oauth.create_platform_oauth_request("user@example.test")
    parsed = urlparse(grant["authorize_url"])
    query = parse_qs(parsed.query)
    assert parsed.hostname == "auth.openai.com"
    assert parsed.path == "/api/accounts/authorize"
    assert query["client_id"] == [platform_oauth.PLATFORM_CLIENT_ID]
    assert query["redirect_uri"] == [platform_oauth.PLATFORM_REDIRECT_URI]
    assert query["audience"] == ["https://api.openai.com/v1"]
    assert query["scope"] == ["openid profile email offline_access"]
    assert query["response_type"] == ["code"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["login_hint"] == ["user@example.test"]
    assert "max_age" not in query
    assert "password" not in query
    assert query["state"] == [grant["state"]]
    expected_challenge = base64.urlsafe_b64encode(
        hashlib.sha256(grant["code_verifier"].encode("ascii")).digest()
    ).rstrip(b"=").decode()
    assert query["code_challenge"] == [expected_challenge]


def test_callback_code_requires_matching_state():
    callback = "https://platform.openai.com/auth/callback?code=abc&state=expected"
    assert platform_oauth.extract_platform_callback_code(callback, "expected") == "abc"
    with pytest.raises(platform_oauth.PlatformOAuthError, match="state"):
        platform_oauth.extract_platform_callback_code(callback, "other")
    with pytest.raises(platform_oauth.PlatformOAuthError, match="错误"):
        platform_oauth.extract_platform_callback_code(
            "https://platform.openai.com/auth/callback?error=access_denied&state=expected",
            "expected",
        )


def test_protocol_session_continues_oauth_without_password_login(monkeypatch):
    callback = "https://platform.openai.com/auth/callback?code=code-123&state=state-123"
    access_token = _jwt(_claims("user@example.test"))
    session = _ProtocolSession(
        _Response(302, headers={"Location": callback}),
        _Response(200, {
            "access_token": access_token,
            "refresh_token": "refresh-123",
            "id_token": _jwt({"email": "user@example.test"}),
        }),
    )
    monkeypatch.setattr(platform_oauth, "create_platform_oauth_request", lambda email: {
        "authorize_url": "https://auth.openai.com/api/accounts/authorize?state=state-123",
        "state": "state-123",
        "code_verifier": "verifier-123",
        "redirect_uri": platform_oauth.PLATFORM_REDIRECT_URI,
    })

    tokens = platform_oauth.authorize_platform_in_protocol_session(session, "user@example.test")

    assert tokens["access_token"] == access_token
    assert tokens["refresh_token"] == "refresh-123"
    assert tokens["account_id"] == "acct-123"
    assert len(session.get_calls) == 1
    assert session.get_calls[0]["url"].startswith("https://auth.openai.com/api/accounts/authorize?")
    assert len(session.post_calls) == 1
    post = session.post_calls[0]
    assert post["url"] == "https://auth.openai.com/api/accounts/oauth/token"
    assert post["json"]["grant_type"] == "authorization_code"
    assert post["json"]["code"] == "code-123"
    assert post["json"]["code_verifier"] == "verifier-123"
    assert post["json"]["client_id"] == platform_oauth.PLATFORM_CLIENT_ID
    assert post["json"]["redirect_uri"] == platform_oauth.PLATFORM_REDIRECT_URI
    assert post["headers"]["origin"] == "https://platform.openai.com"
    assert post["headers"]["auth0-client"] == platform_oauth.PLATFORM_AUTH0_CLIENT
    assert all("/password/verify" not in call["url"] for call in session.post_calls)
    assert all("/authorize/continue" not in call["url"] for call in session.post_calls)


def test_protocol_oauth_handles_email_otp_then_exchanges_callback(monkeypatch):
    otp_url = "https://auth.openai.com/email-verification"
    callback = "https://platform.openai.com/auth/callback?code=code-otp-proto&state=state-otp-proto"
    access_token = _jwt(_claims("user@example.test"))
    session = _ProtocolSession(
        _Response(302, headers={"Location": otp_url}),
        _Response(200, {
            "access_token": access_token,
            "refresh_token": "refresh-otp-proto",
            "id_token": _jwt({"email": "user@example.test"}),
        }),
    )
    monkeypatch.setattr(platform_oauth, "create_platform_oauth_request", lambda email: {
        "authorize_url": "https://auth.openai.com/api/accounts/authorize?state=state-otp-proto",
        "state": "state-otp-proto",
        "code_verifier": "verifier-otp-proto",
        "redirect_uri": platform_oauth.PLATFORM_REDIRECT_URI,
    })
    monkeypatch.setattr("core.email_provider.wait_for_otp", lambda *a, **kw: "654321")
    monkeypatch.setattr(
        "core.openai_auth.validate_email_otp",
        lambda session, code, sentinel=None, so=None: {
            "continue_url": callback,
        },
    )
    monkeypatch.setattr(
        "config.openai_protocol.SEND_SENTINEL_ON_EMAIL_OTP_VALIDATE", False
    )

    tokens = platform_oauth.authorize_platform_in_protocol_session(
        session, "user@example.test", excluded_otp_codes={"032374"}
    )

    assert tokens["refresh_token"] == "refresh-otp-proto"
    assert session.post_calls[0]["json"]["code"] == "code-otp-proto"


@pytest.mark.parametrize("access_email", ["other@example.test", "user@example.test"])
def test_token_exchange_rejects_email_mismatch(access_email):
    session = _ProtocolSession(
        _Response(),
        _Response(200, {
            "access_token": _jwt(_claims(access_email)),
            "id_token": _jwt(_claims("other@example.test")) if access_email == "user@example.test" else "",
            "refresh_token": "refresh-123",
        }),
    )
    with pytest.raises(platform_oauth.OAuthSecurityError, match="邮箱"):
        platform_oauth.exchange_platform_code(
            "code", "verifier", session=session, email="user@example.test"
        )


def test_selenium_flow_uses_current_driver_and_callback(monkeypatch):
    callback = "https://platform.openai.com/auth/callback?code=code-selenium&state=state-selenium"

    class Driver:
        capabilities = {}

        def __init__(self):
            self.current_url = "https://chatgpt.com/"
            self.get_urls = []

        def get(self, url):
            self.get_urls.append(url)
            self.current_url = callback

        def execute_script(self, script, *args):
            return []

    driver = Driver()
    monkeypatch.setattr(platform_oauth, "create_platform_oauth_request", lambda email: {
        "authorize_url": "https://auth.openai.com/api/accounts/authorize?state=state-selenium",
        "state": "state-selenium",
        "code_verifier": "verifier-selenium",
        "redirect_uri": platform_oauth.PLATFORM_REDIRECT_URI,
    })
    exchange = lambda code, verifier, **kwargs: {
        "access_token": "at", "refresh_token": "rt", "id_token": "id",
        "email": kwargs.get("email", ""), "code": code, "verifier": verifier,
    }
    monkeypatch.setattr(platform_oauth, "exchange_platform_code", exchange)

    tokens = platform_oauth.authorize_platform_in_selenium(driver, "user@example.test")

    assert driver.get_urls == ["https://auth.openai.com/api/accounts/authorize?state=state-selenium"]
    assert tokens["code"] == "code-selenium"
    assert tokens["verifier"] == "verifier-selenium"


def test_playwright_flow_captures_callback_request_without_relogin(monkeypatch):
    callback = "https://platform.openai.com/auth/callback?code=code-pw&state=state-pw"

    class Page:
        def __init__(self):
            self.url = "https://chatgpt.com/"
            self.handlers = {}

        def on(self, event, handler):
            self.handlers[event] = handler

        def remove_listener(self, event, handler):
            self.handlers.pop(event, None)

        def goto(self, url, **kwargs):
            self.url = callback
            self.handlers.get("request", lambda request: None)(SimpleNamespace(url=callback))

        def evaluate(self, script):
            return []

    page = Page()
    context = SimpleNamespace(pages=[page], on=lambda *a, **k: None, remove_listener=lambda *a, **k: None)
    monkeypatch.setattr(platform_oauth, "create_platform_oauth_request", lambda email: {
        "authorize_url": "https://auth.openai.com/api/accounts/authorize?state=state-pw",
        "state": "state-pw",
        "code_verifier": "verifier-pw",
        "redirect_uri": platform_oauth.PLATFORM_REDIRECT_URI,
    })
    exchange = lambda code, verifier, **kwargs: {
        "access_token": "at", "refresh_token": "rt", "id_token": "id",
        "email": kwargs.get("email", ""), "code": code, "verifier": verifier,
    }
    monkeypatch.setattr(platform_oauth, "exchange_platform_code", exchange)

    tokens = platform_oauth.authorize_platform_in_playwright(
        page, context, "user@example.test"
    )

    assert tokens["code"] == "code-pw"
    assert tokens["verifier"] == "verifier-pw"
    assert "request" not in page.handlers


def test_resolve_browser_oauth_proxy_uses_transport_relay():
    target = "socks5h://user:pass@proxy.example:1080"
    relay = "http://127.0.0.1:32123"
    oauth_proxy, recorded_proxy = platform_oauth.resolve_browser_oauth_proxy({
        "proxy": relay,
        "proxy_pool_target": target,
    })
    assert oauth_proxy == relay
    assert recorded_proxy == target

    oauth_proxy, recorded_proxy = platform_oauth.resolve_browser_oauth_proxy({
        "proxy_transport": relay,
        "proxy_pool_target": target,
    })
    assert oauth_proxy == relay
    assert recorded_proxy == target

    oauth_proxy, recorded_proxy = platform_oauth.resolve_browser_oauth_proxy({
        "proxy": "",
        "proxy_pool_target": "",
    })
    assert oauth_proxy == ""
    assert recorded_proxy is None


def test_ssl_error_is_transport_and_other_errors_stay_other():
    from curl_cffi.requests.exceptions import SSLError as CurlSSLError

    assert platform_oauth.oauth_error_metadata(
        CurlSSLError("wrong version number")
    )["failure_kind"] == "transport"
    assert platform_oauth.oauth_error_metadata(
        platform_oauth.PlatformOAuthError("timeout in text")
    )["failure_kind"] == "other"


def test_platform_oauth_otp_ignores_registration_code(monkeypatch):
    codes = iter(["032374", "032374", "654321"])
    monkeypatch.setattr("core.email_provider.wait_for_otp", lambda *a, **kw: next(codes))
    monkeypatch.setattr(platform_oauth.time, "sleep", lambda *_: None)

    code = platform_oauth._wait_for_oauth_otp(
        "user@example.test",
        after_ts=platform_oauth.time.time(),
        used_codes={"032374"},
        deadline=platform_oauth.time.time() + 10,
    )

    assert code == "654321"


def test_selenium_oauth_handles_email_otp_then_exchanges_callback(monkeypatch):
    otp_url = "https://auth.openai.com/email-verification"
    callback = "https://platform.openai.com/auth/callback?code=code-otp-sel&state=state-otp-sel"

    class Input:
        def __init__(self):
            self.value = ""

        def is_displayed(self):
            return True

        def is_enabled(self):
            return True

        def clear(self):
            self.value = ""

        def click(self):
            pass

        def send_keys(self, value):
            self.value += value

    class Button:
        def __init__(self, driver):
            self.driver = driver

        def is_displayed(self):
            return True

        def is_enabled(self):
            return True

        def click(self):
            self.driver.current_url = callback

    class Driver:
        capabilities = {}
        window_handles = []

        def __init__(self):
            self.current_url = "https://chatgpt.com/"
            self.get_urls = []
            self.input = Input()
            self.button = Button(self)

        def get(self, url):
            self.get_urls.append(url)
            self.current_url = otp_url

        def execute_script(self, script, *args):
            if "document.body" in script:
                return "OpenAI Platform 检查你的收件箱 验证码"
            return []

        def find_elements(self, by, selector):
            if str(selector).startswith("input"):
                return [self.input]
            if str(selector).startswith("button"):
                return [self.button]
            return []

    driver = Driver()
    monkeypatch.setattr(platform_oauth, "create_platform_oauth_request", lambda email: {
        "authorize_url": "https://auth.openai.com/api/accounts/authorize?state=state-otp-sel",
        "state": "state-otp-sel",
        "code_verifier": "verifier-otp-sel",
        "redirect_uri": platform_oauth.PLATFORM_REDIRECT_URI,
    })
    monkeypatch.setattr("core.email_provider.wait_for_otp", lambda *a, **kw: "654321")
    exchange = lambda code, verifier, **kwargs: {
        "access_token": "at", "refresh_token": "rt", "id_token": "id",
        "email": kwargs.get("email", ""), "code": code, "verifier": verifier,
    }
    monkeypatch.setattr(platform_oauth, "exchange_platform_code", exchange)

    tokens = platform_oauth.authorize_platform_in_selenium(
        driver, "user@example.test", proxy="http://127.0.0.1:32123",
        excluded_otp_codes={"111111"},
    )

    assert driver.input.value == "654321"
    assert tokens["code"] == "code-otp-sel"
    assert tokens["verifier"] == "verifier-otp-sel"


def test_playwright_oauth_handles_email_otp_then_exchanges_callback(monkeypatch):
    otp_url = "https://auth.openai.com/email-verification"
    callback = "https://platform.openai.com/auth/callback?code=code-otp-pw&state=state-otp-pw"

    class Item:
        def __init__(self, page, selector):
            self.page = page
            self.selector = selector
            self.value = ""

        def is_visible(self):
            return True

        def is_enabled(self):
            return True

        def fill(self, value):
            self.value = value

        def click(self, timeout=None):
            if self.selector.startswith("button"):
                self.page.url = callback

    class Locator:
        def __init__(self, page, selector):
            self.page = page
            self.selector = selector

        def count(self):
            return 1 if self.selector.startswith(("input", "button")) else 0

        def nth(self, index):
            return Item(self.page, self.selector)

    class Page:
        def __init__(self):
            self.url = "https://chatgpt.com/"
            self.handlers = {}
            self.filled = []

        def locator(self, selector):
            return Locator(self, selector)

        def on(self, event, handler):
            self.handlers[event] = handler

        def remove_listener(self, event, handler):
            self.handlers.pop(event, None)

        def goto(self, url, **kwargs):
            self.url = otp_url

        def evaluate(self, script):
            return []

    page = Page()
    context = SimpleNamespace(pages=[page], on=lambda *a, **k: None, remove_listener=lambda *a, **k: None)
    monkeypatch.setattr(platform_oauth, "create_platform_oauth_request", lambda email: {
        "authorize_url": "https://auth.openai.com/api/accounts/authorize?state=state-otp-pw",
        "state": "state-otp-pw",
        "code_verifier": "verifier-otp-pw",
        "redirect_uri": platform_oauth.PLATFORM_REDIRECT_URI,
    })
    monkeypatch.setattr("core.email_provider.wait_for_otp", lambda *a, **kw: "777777")
    exchange = lambda code, verifier, **kwargs: {
        "access_token": "at", "refresh_token": "rt", "id_token": "id",
        "email": kwargs.get("email", ""), "code": code, "verifier": verifier,
    }
    monkeypatch.setattr(platform_oauth, "exchange_platform_code", exchange)

    tokens = platform_oauth.authorize_platform_in_playwright(
        page, context, "user@example.test", proxy="http://127.0.0.1:32123",
        excluded_otp_codes={"111111"},
    )

    assert tokens["code"] == "code-otp-pw"
    assert tokens["verifier"] == "verifier-otp-pw"
    assert "request" not in page.handlers


def test_oauth_rt_satisfied_requires_success_and_refresh_when_enabled(monkeypatch):
    monkeypatch.setattr(cfg, "PLATFORM_OAUTH_ENABLED", False)
    assert platform_oauth.oauth_rt_satisfied(None) is True
    monkeypatch.setattr(cfg, "PLATFORM_OAUTH_ENABLED", True)
    assert platform_oauth.oauth_rt_satisfied(None) is False
    assert platform_oauth.oauth_rt_satisfied({"status": "failed", "ok": False}) is False
    assert platform_oauth.oauth_rt_satisfied({
        "status": "success", "ok": True, "has_refresh_token": False,
    }) is False
    assert platform_oauth.oauth_rt_satisfied({
        "status": "success", "ok": True, "has_refresh_token": True,
    }) is True
