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
from core import roxy_registration as shared
from core.roxy_registration import _submit_email_and_wait_next


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        target = urlsplit(self.path)
        if "password" in target.path:
            body = b'<title>Password</title><input type="password" autocomplete="new-password">'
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


def exercise(worker, proxy, mode):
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
        if mode != "stable_no_tracker":
            tracker = PlaywrightTrafficTracker(driver.context, label="Navigation probe")
            saver = BrowserDataSaver(label="Navigation probe")
            tracker.attach_data_saver(saver)
            saver.install_playwright(driver.context)
        driver.get("http://login.camoufox.test/auth/login")
        result = _submit_email_and_wait_next(
            driver, "fixture@example.test", attempts=1,
        )
        assert result == "password", result
        assert not events, events
        return {"worker": worker, "mode": mode, "ok": True, "state": result, "events_before_quit": list(events)}
    except Exception as exc:
        return {"worker": worker, "mode": mode, "ok": False, "error": str(exc)[:1500],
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
        original_state = shared._current_email_submit_next_state
        def check_state(driver):
            if driver.page.is_closed():
                raise RuntimeError("probe_page_closed_before_next_state")
            return original_state(driver)

        def native_submit(driver, email):
            driver.page.locator('form button[type="submit"]').click()
            return {"ok": True, "reason": "probe_native_click"}

        results = []
        with patch("core.roxy_registration._has_access_token", return_value=False), \
             patch("core.roxy_registration.human_delay"), \
             patch("core.roxy_registration._current_email_submit_next_state", side_effect=check_state):
            for mode in ("stable_no_tracker", "native_with_tracker"):
                def run_mode():
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        return list(pool.map(
                            lambda worker: exercise(worker, f"http://127.0.0.1:{server.server_port}", mode),
                            range(2),
                        ))
                if mode == "native_with_tracker":
                    with patch("core.roxy_registration._submit_email_form_stable", side_effect=native_submit):
                        results.extend(run_mode())
                else:
                    results.extend(run_mode())
        print(json.dumps({"results": results}), flush=True)
        assert all(item["ok"] for item in results if item["mode"] == "native_with_tracker"), results
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)
