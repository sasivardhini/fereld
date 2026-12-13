"""Real browser E2E test for the built React + TypeScript dashboard (`dashboard-ui/dist`)."""
import json
import mimetypes
import os
import shutil
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _find_chrome_executable():
    for candidate in (
        os.getenv("OPENMODAL_BROWSER_EXECUTABLE", "").strip(),
        "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
        "/usr/bin/google-chrome",
        shutil.which("chromium") or "",
        shutil.which("google-chrome") or "",
    ):
        if candidate and os.path.exists(candidate):
            return candidate
    return None


class DashboardBrowserE2ETests(unittest.TestCase):
    def test_dashboard_renders_and_queries_live_api_in_headless_browser(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright not installed in active Python environment")

        dist_dir = Path(__file__).resolve().parent.parent / "dashboard-ui" / "dist"
        if not (dist_dir / "index.html").exists():
            self.skipTest("dashboard-ui/dist/index.html not built")

        class _DashboardHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/api/status":
                    auth = self.headers.get("Authorization", "")
                    if auth != "Bearer e2e-test-key":
                        self.send_response(401)
                        self.end_headers()
                        return
                    payload = json.dumps(
                        {
                            "workers": [
                                {
                                    "worker_id": "w-e2e-1",
                                    "hostname": "node-1",
                                    "region": "us-east",
                                    "active_tasks": 1,
                                    "max_containers": 4,
                                }
                            ],
                            "tasks": [
                                {
                                    "task_id": "task-e2e-1234",
                                    "app_name": "demo-app",
                                    "function_name": "infer",
                                    "status": "COMPLETED",
                                }
                            ],
                        }
                    ).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                if self.path == "/v1/cluster/ha/status":
                    payload = json.dumps({"mode": "multi-replica", "leader": "cp-e2e-1"}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return

                rel = self.path.lstrip("/") or "index.html"
                target = (dist_dir / rel).resolve()
                if not str(target).startswith(str(dist_dir.resolve())) or not target.is_file():
                    target = dist_dir / "index.html"
                data = target.read_bytes()
                ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, fmt, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _DashboardHandler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        page_errors = []
        try:
            with sync_playwright() as p:
                launch_kwargs = {"headless": True, "args": ["--no-sandbox", "--disable-dev-shm-usage"]}
                try:
                    browser = p.chromium.launch(**launch_kwargs)
                except Exception:
                    exe = _find_chrome_executable()
                    if not exe:
                        self.skipTest("No Chromium/Chrome executable available")
                    browser = p.chromium.launch(executable_path=exe, **launch_kwargs)
                try:
                    page = browser.new_page()
                    page.on("pageerror", lambda err: page_errors.append(str(err)))
                    page.goto(f"http://127.0.0.1:{port}/", wait_until="networkidle", timeout=15000)

                    self.assertIn("OpenModal 2.0 Control Plane", page.text_content("h1"))
                    page.fill('input[aria-label="API Key"]', "e2e-test-key")
                    page.wait_for_function("document.body.innerText.includes('Connected Workers: 1')", timeout=10000)
                    self.assertIn("Recent Tasks: 1", page.text_content("main"))

                    page.click("button:has-text('Theme: dark')")
                    self.assertIn("Theme: light", page.text_content("header"))

                    page.click("button:has-text('WORKERS')")
                    self.assertIn("w-e2e-1 (us-east)", page.text_content("main"))

                    page.click("button:has-text('PLAYGROUND')")
                    page.click("button:has-text('Send GET')")
                    page.wait_for_function("document.body.innerText.includes('cp-e2e-1')", timeout=10000)
                    self.assertEqual(page_errors, [])
                finally:
                    browser.close()
        finally:
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
