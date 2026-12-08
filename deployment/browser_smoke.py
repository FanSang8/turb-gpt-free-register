"""Exercise real Firefox and authenticated proxying without external accounts."""
import base64
import os
import socket
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit
from unittest.mock import patch

from config import camoufox as cfg
from config import proxy as proxy_cfg
from core.camoufox_driver import build_camoufox_driver
from core.roxy_registration import (
    _email_input_value_state, _human_type_text, _resubmit_signup_password_form,
)

HTML = b"""<!doctype html><title>Camoufox smoke</title>
<input id="email" type="email" name="username" autocomplete="email"><input id="password" type="password">
<button id="submit" onclick="document.title='clicked'">Go</button>
<script>
document.addEventListener('keydown', event => {
  const root = document.documentElement;
  const keys = JSON.parse(root.dataset.keyEvents || '[]');
  keys.push(event.key);
  root.dataset.keyEvents = JSON.stringify(keys);
});
</script>"""
seen = []

PASSWORD_FORM_HTML = """<!doctype html><title>Password form fixture</title>
<form id="password-form">
  <input type="password" value="Test-password123!" required>
  <button type="button" id="toggle">Show password</button>
  <button type="submit" id="continue" name="intent" value="continue">Continue</button>
</form>
<form id="other"><button type="submit">Other action</button></form>
<script>
document.querySelector('#toggle').addEventListener('click', () => {
  document.documentElement.dataset.toggled = 'true';
});
document.querySelector('#password-form').addEventListener('submit', event => {
  event.preventDefault();
  document.documentElement.dataset.submitted =
    event.submitter ? event.submitter.id : 'no-submitter';
});
</script>"""


def exercise_password_form(driver):
    """Use real DOM submission semantics; never navigate to an account service."""
    def fixture(change=""):
        driver.page.set_content(PASSWORD_FORM_HTML)
        if change:
            driver.execute_script(change)

    def submitted():
        return driver.execute_script("return document.documentElement.dataset.submitted || '';")

    fixture()
    result = _resubmit_signup_password_form(driver)
    assert result.get("ok"), result
    assert submitted() == "continue"
    assert driver.execute_script("return document.documentElement.dataset.toggled || '';") == ""
    # A button with no type is a submit button under HTML rules.
    fixture("document.querySelector('#continue').removeAttribute('type');")
    assert _resubmit_signup_password_form(driver).get("ok")
    assert submitted() == "continue"
    # Honor associated controls outside the form; ignore another form's button.
    fixture("""
      const button = document.querySelector('#continue');
      button.setAttribute('form', 'password-form');
      document.body.appendChild(button);
    """)
    assert _resubmit_signup_password_form(driver).get("ok")
    assert submitted() == "continue"
    for change in (
        "document.querySelector('#continue').disabled = true;",
        "document.querySelector('#continue').setAttribute('aria-disabled', 'true');",
        "document.querySelector('#continue').style.display = 'none';",
        """const fieldset = document.createElement('fieldset');
           fieldset.disabled = true;
           document.querySelector('#password-form').appendChild(fieldset);
           fieldset.appendChild(document.querySelector('#continue'));""",
    ):
        fixture(change)
        assert _resubmit_signup_password_form(driver)["reason"] == "submit_unavailable"
        assert submitted() == ""
    fixture("""
      const error = document.createElement('div');
      error.setAttribute('role', 'alert');
      error.textContent = 'Server rejected submission';
      document.body.appendChild(error);
    """)
    assert _resubmit_signup_password_form(driver)["reason"] == "page_errors"
    assert submitted() == ""
    fixture("document.querySelector('input').value = '';")
    assert _resubmit_signup_password_form(driver)["reason"] == "empty_password"
    assert submitted() == ""
    # Without a submit control requestSubmit() still dispatches a validated event.
    fixture("document.querySelector('#continue').remove();")
    assert _resubmit_signup_password_form(driver).get("ok")
    assert submitted() == "no-submitter"
    fixture("document.querySelector('#password-form').requestSubmit = undefined;")
    assert _resubmit_signup_password_form(driver).get("ok")
    assert submitted() == "continue"
    fixture("""
      document.querySelector('#continue').remove();
      document.querySelector('#password-form').requestSubmit = undefined;
    """)
    assert _resubmit_signup_password_form(driver)["reason"] == "native_form_submit"
    assert submitted() == "no-submitter"
    print("PASSWORD_FORM_OK toggle_first=True validation=True disabled=True errors=True", flush=True)


class ProxyHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        assert self.headers.get("Proxy-Authorization") == (
            "Basic " + base64.b64encode(b"smoke:password").decode()
        )
        seen.append(self.path)
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(HTML)))
        self.end_headers()
        self.wfile.write(HTML)

    def log_message(self, *_):
        pass


def exercise(headless):
    cfg.CAMOUFOX_HEADLESS = headless
    cfg.CAMOUFOX_HUMANIZE = False
    cfg.CAMOUFOX_GEOIP = False
    cfg.CAMOUFOX_USE_PROXY = True
    cfg.CAMOUFOX_TIMEOUT = 20
    proxy_cfg.PROXY_POOL_UPSTREAM_PROXY = ""
    server = ThreadingHTTPServer(("127.0.0.1", 0), ProxyHandler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    driver = None
    try:
        driver, opened = build_camoufox_driver(
            f"http://smoke:password@127.0.0.1:{server.server_port}",
        )
        relay = driver._proxy_relay
        relay_port = urlsplit(relay.proxy_url).port
        driver.get("http://camoufox.test/smoke")
        element = driver.find_element("css selector", "#email")
        element.send_keys("smoke@example.test")
        assert driver.execute_script("return arguments[0].value;", element) == "smoke@example.test"
        email_handle = driver.execute_script("return document.getElementById('email');")
        assert email_handle.handle is not None
        # Exercise the actual shared registration helper, which sends chunks.
        # A one-shot send_keys smoke missed the former fill-replacement bug.
        with patch("core.roxy_registration._browser_actions_enabled", return_value=True), \
             patch("core.roxy_registration._human_scroll_to"), \
             patch("core.roxy_registration._human_click", side_effect=lambda driver, el, **kw: el.click()), \
             patch("core.roxy_registration.human_delay"):
            _human_type_text(driver, email_handle, "replacement@example.com", clear=True)
            assert driver.execute_script("return arguments[0].value;", element) == "replacement@example.com"
            state = _email_input_value_state(driver)
            assert any(item["value"] == "replacement@example.com" for item in state["inputs"])
            password = driver.find_element("css selector", "#password")
            _human_type_text(driver, password, "control-command-Test123!", clear=True)
            assert driver.execute_script("return arguments[0].value;", password) == "control-command-Test123!"
        from selenium.webdriver.common.keys import Keys
        element.send_keys(Keys.CONTROL, "a")
        element.send_keys(Keys.BACKSPACE)
        for chunk in ("chunk", "ed", "@example", ".com"):
            element.send_keys(chunk)
        assert driver.execute_script("return arguments[0].value;", element) == "chunked@example.com"
        # Camoufox evaluates automation scripts in an isolated JS world.
        # DOM attributes remain shared with the page's keyboard listener.
        keys = driver.execute_script("return JSON.parse(document.documentElement.dataset.keyEvents || '[]');")
        assert "Backspace" in keys and "Control" in keys and "m" in keys
        assert driver.execute_script(
            "return document.querySelector('#email').value.includes('\\ue003');",
        ) is False
        print(f"CAMOUFOX_INPUT_OK headless={headless} shared_typing=True keyboard_events=True", flush=True)
        assert driver.execute_async_script(
            "const done = arguments[arguments.length - 1]; setTimeout(() => done(arguments[0] + 1), 5);", 41,
        ) == 42
        driver.find_element("css selector", "#submit").click()
        assert driver.execute_script("return document.title;") == "clicked"
        assert not hasattr(driver, "execute_cdp_cmd")
        assert "Firefox/" in driver.execute_script("return navigator.userAgent;")
        exercise_password_form(driver)
        traffic = driver.proxy_transport_snapshot()
        assert traffic["total_bytes"] > 0
        assert opened.raw["driver"] == "camoufox"
        kept = driver
        driver, _ = build_camoufox_driver(
            f"http://smoke:password@127.0.0.1:{server.server_port}",
        )
        assert kept._manager is None
        driver.get("http://camoufox.test/replacement")
        assert driver.execute_script("return document.title;") == "Camoufox smoke"
        driver.quit()
        driver = None
        try:
            with socket.create_connection(("127.0.0.1", relay_port), timeout=0.5):
                raise AssertionError("proxy relay still listening after quit")
        except OSError:
            pass
    finally:
        if driver:
            driver.quit()
        server.shutdown()
        server.server_close()
        worker.join(timeout=2)
    assert seen
    print(f"CAMOUFOX_SMOKE_OK headless={headless}", flush=True)


if __name__ == "__main__":
    exercise(True)
    exercise(True)  # A second launch detects a leaked Playwright sync event loop.
    if os.name != "nt":
        display = subprocess.Popen(
            ["Xvfb", ":98", "-screen", "0", "1600x1000x24", "-nolisten", "tcp"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        try:
            os.environ["DISPLAY"] = ":98"
            subprocess.run(
                ["sh", "-c", "for i in $(seq 1 40); do xdpyinfo -display :98 >/dev/null 2>&1 && exit 0; sleep 0.25; done; exit 1"],
                check=True, timeout=15,
            )
            exercise(False)
        finally:
            display.terminate()
            display.wait(timeout=10)
