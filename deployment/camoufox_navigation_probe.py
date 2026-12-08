"""Diagnose shared form submission on synthetic pages; no external accounts."""
import json
import threading
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import urlsplit

from config import camoufox as cfg
from core.browser_data_saver import BrowserDataSaver
from core.browser_traffic import PlaywrightTrafficTracker
from core.camoufox_driver import build_camoufox_driver
from core.roxy_registration import _fill_password_page_if_present, _submit_email_and_wait_next


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        target = urlsplit(self.path)
        if "email-verification" in target.path:
            body = b'<title>OTP fixture</title><input autocomplete="one-time-code">'
        elif "password" in target.path:
            body = b"""<!doctype html><title>Password fixture</title>
            <form><input type="password" autocomplete="new-password" required>
            <button type="button">Show password</button>
            <button type="submit">Continue</button></form>
            <script>
            document.querySelector('form').addEventListener('submit', event => {
              event.preventDefault();
              location.href = 'http://auth.camoufox.test/email-verification';
            });
            </script>"""
        else:
            body = b"""<!doctype html><title>Login fixture</title>
            <form><input type="email" name="username" autocomplete="email">
            <button type="submit">Continue</button></form>
            <script>
            document.querySelector('form').addEventListener('submit', event => {
              event.preventDefault();
              location.href = 'http://auth.camoufox.test/create-account/password';
            });
            </script>"""
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Cross-Origin-Opener-Policy", "same-origin")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        pass


def exercise(worker, proxy):
    events = []
    driver = None
    tracker = None
    saver = None
    try:
        driver, _ = build_camoufox_driver(proxy)
        driver.browser.on("disconnected", lambda _: events.append("browser_disconnected"))
        driver.context.on("close", lambda _: events.append("context_closed"))
        driver.page.on("close", lambda _: events.append("page_closed"))
        driver.page.on("crash", lambda _: events.append("page_crashed"))
        tracker = PlaywrightTrafficTracker(driver.context, label="Navigation probe")
        saver = BrowserDataSaver(label="Navigation probe")
        tracker.attach_data_saver(saver)
        saver.install_playwright(driver.context)
        driver.get("http://login.camoufox.test/auth/login")
        result = _submit_email_and_wait_next(
            driver, "fixture@example.test", attempts=1,
        )
        assert result == "password", result
        nested = driver.execute_script("""return {
          fields:[document.querySelector('input')],
          action:{button:document.querySelector('button[type="submit"]')},
          count:2
        };""")
        assert nested["fields"][0].is_displayed()
        assert nested["action"]["button"].is_enabled()
        assert nested["count"] == 2
        password = _fill_password_page_if_present(driver, "fixture@example.test", timeout=15)
        assert password
        assert driver.current_url.endswith("/email-verification"), driver.current_url
        assert not events, events
        return {"worker": worker, "ok": True, "state": "otp", "nested_elements": True,
                "events_before_quit": list(events)}
    except Exception as exc:
        return {"worker": worker, "ok": False, "error": str(exc)[:1500],
                "events_before_quit": list(events)}
    finally:
        if tracker:
            tracker.stop()
        if saver:
            saver.stop()
        if driver:
            driver.quit()


if __name__ == "__main__":
    cfg.CAMOUFOX_GEOIP = False
    cfg.CAMOUFOX_HEADLESS = True
    cfg.CAMOUFOX_HUMANIZE = True
    cfg.CAMOUFOX_USE_PROXY = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with patch("core.roxy_registration._has_access_token", return_value=False), \
             patch("core.roxy_registration.human_delay"):
            with ThreadPoolExecutor(max_workers=2) as pool:
                results = list(pool.map(
                    lambda worker: exercise(worker, f"http://127.0.0.1:{server.server_port}"),
                    range(2),
                ))
        print(json.dumps({"results": results}), flush=True)
        assert all(item["ok"] for item in results), results
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
