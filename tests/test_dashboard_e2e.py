"""Real browser E2E test for the built React + TypeScript dashboard (`dashboard-ui/dist`) against a live FastAPI backend."""
import mimetypes
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path


def _find_chrome_executable():
    for candidate in (
        os.getenv("FERELD_BROWSER_EXECUTABLE", "").strip(),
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


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class DashboardBrowserE2ETests(unittest.TestCase):
    def test_dashboard_renders_and_queries_live_api_in_headless_browser(self):
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            self.skipTest("Playwright not installed in active Python environment")

        repo_root = Path(__file__).resolve().parent.parent
        dist_dir = repo_root / "dashboard-ui" / "dist"
        if not (dist_dir / "index.html").exists():
            self.skipTest("dashboard-ui/dist/index.html not built")

        backend_python = sys.executable
        if subprocess.run([backend_python, "-c", "import uvicorn, fastapi"], capture_output=True).returncode != 0:
            venv_py = repo_root / ".venv" / "bin" / "python"
            if venv_py.exists() and subprocess.run([str(venv_py), "-c", "import uvicorn, fastapi"], capture_output=True).returncode == 0:
                backend_python = str(venv_py)
            else:
                self.skipTest("uvicorn/fastapi not installed in active Python or .venv")

        cp_port = _free_port()
        api_key = f"om_ui_{uuid.uuid4().hex}"
        cluster_token = f"fereld_cluster_{uuid.uuid4().hex}"
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        with tempfile.TemporaryDirectory() as tmpdir:
            env = {
                **os.environ,
                "PYTHONPATH": f"{repo_root}{os.pathsep}{repo_root / 'sdk'}",
                "FERELD_DB_PATH": str(Path(tmpdir) / "dashboard_e2e.db"),
                "FERELD_DATABASE_URL": "",
                "FERELD_API_KEY": api_key,
                "FERELD_CLUSTER_TOKEN": cluster_token,
                "FERELD_HOST": "127.0.0.1",
                "FERELD_PORT": str(cp_port),
                "no_proxy": "127.0.0.1,localhost",
                "NO_PROXY": "127.0.0.1,localhost",
            }
            cp_proc = subprocess.Popen(
                [backend_python, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(cp_port)],
                cwd=str(repo_root),
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

            class _LiveDashboardProxy(BaseHTTPRequestHandler):
                def do_GET(self):
                    if self.path.startswith("/api/") or self.path.startswith("/v1/") or self.path.startswith("/health"):
                        headers = {}
                        if self.headers.get("Authorization"):
                            headers["Authorization"] = self.headers["Authorization"]
                        req = urllib.request.Request(f"http://127.0.0.1:{cp_port}{self.path}", headers=headers)
                        try:
                            with opener.open(req, timeout=5) as resp:
                                body = resp.read()
                                self.send_response(resp.status)
                                self.send_header("Content-Type", resp.headers.get("Content-Type", "application/json"))
                                self.send_header("Content-Length", str(len(body)))
                                self.end_headers()
                                self.wfile.write(body)
                        except urllib.error.HTTPError as exc:
                            body = exc.read()
                            self.send_response(exc.code)
                            self.send_header("Content-Type", "application/json")
                            self.send_header("Content-Length", str(len(body)))
                            self.end_headers()
                            self.wfile.write(body)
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

            srv = ThreadingHTTPServer(("127.0.0.1", 0), _LiveDashboardProxy)
            ui_port = srv.server_address[1]
            thread = threading.Thread(target=srv.serve_forever, daemon=True)
            thread.start()
            page_errors = []
            try:
                deadline = time.monotonic() + 25.0
                while time.monotonic() < deadline:
                    if cp_proc.poll() is not None:
                        self.fail(f"Control plane exited early ({cp_proc.returncode}):\n{cp_proc.stdout.read()}")
                    try:
                        with opener.open(f"http://127.0.0.1:{cp_port}/health/ready", timeout=2) as r:
                            if r.status == 200:
                                break
                    except Exception:
                        time.sleep(0.25)
                else:
                    self.fail("Live control plane never became ready for dashboard E2E")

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
                        page.goto(f"http://127.0.0.1:{ui_port}/", wait_until="networkidle", timeout=15000)

                        self.assertIn("Fereld Control Plane", page.text_content("h1"))
                        self.assertIn("Enter an API key to view data.", page.text_content("main"))
                        self.assertNotIn("Connected Workers: 0", page.text_content("main"))
                        page.fill('input[aria-label="API Key"]', "invalid-key")
                        page.wait_for_function("document.body.innerText.includes('Cluster unavailable: HTTP')", timeout=10000)
                        page.fill('input[aria-label="API Key"]', api_key)
                        page.wait_for_function("document.body.innerText.includes('Connected Workers: 0')", timeout=10000)

                        page.click("button:has-text('Theme: dark')")
                        self.assertIn("Theme: light", page.text_content("header"))

                        page.click("button:has-text('WORKERS')")
                        page.wait_for_function("document.body.innerText.includes('Registered GPUs: 0')", timeout=10000)

                        page.click("button:has-text('HOSTING')")
                        page.wait_for_function("document.body.innerText.includes('postgres')", timeout=10000)

                        page.click("button:has-text('BILLING')")
                        page.wait_for_function("document.body.innerText.includes('$50.00')", timeout=10000)

                        page.click("button:has-text('PLAYGROUND')")
                        page.click("button:has-text('Send GET')")
                        page.wait_for_function("document.body.innerText.includes('node_id')", timeout=10000)
                        page.fill('input[aria-label="Endpoint path"]', "https://example.invalid/v1/test")
                        page.click("button:has-text('Send GET')")
                        page.wait_for_function("document.body.innerText.includes('Enter a local /api/ or /v1/ endpoint.')", timeout=10000)
                        self.assertEqual(page_errors, [])

                        # Exercise the default server-rendered dashboard, not just the React preview.
                        external_requests = []
                        def block_external(route):
                            if route.request.url.startswith(f'http://127.0.0.1:{cp_port}/'):
                                route.continue_()
                            else:
                                external_requests.append(route.request.url)
                                route.abort()
                        page.route('**/*', block_external)
                        page.goto(f'http://127.0.0.1:{cp_port}/dashboard', wait_until='domcontentloaded')
                        self.assertTrue(page.locator('#dashboard-data').is_hidden())
                        self.assertEqual(page.locator('#shell-status-badge').inner_text(), 'Disconnected')
                        page.evaluate("localStorage.setItem('fereld_api_key', 'legacy-test-key')")
                        page.reload(wait_until='domcontentloaded')
                        self.assertIsNone(page.evaluate("localStorage.getItem('fereld_api_key')"))
                        page.fill('#api-key-input', 'invalid-key')
                        page.get_by_role('button', name='Unlock', exact=True).click()
                        page.wait_for_function("document.getElementById('dashboard-message').textContent.includes('Access denied')")
                        self.assertTrue(page.locator('#dashboard-data').is_hidden())
                        page.fill('#api-key-input', api_key)
                        page.get_by_role('button', name='Unlock', exact=True).click()
                        page.wait_for_function("!document.getElementById('dashboard-data').hidden")
                        self.assertEqual(page.locator('#stat-workers').inner_text(), '0')
                        self.assertIsNone(page.evaluate("localStorage.getItem('fereld_api_key')"))
                        page.get_by_role('button', name='Lock', exact=True).click()
                        self.assertTrue(page.locator('#dashboard-data').is_hidden())
                        self.assertEqual(page.locator('#auth-indicator').inner_text(), 'Locked')
                        self.assertEqual(page.locator('#stat-workers').text_content(), '—')
                        self.assertEqual(page.locator('#dashboard-data tbody tr').count(), 0)
                        self.assertEqual(external_requests, [])
                        self.assertEqual(page_errors, [])
                    finally:
                        browser.close()
            finally:
                srv.shutdown()
                srv.server_close()
                if cp_proc.poll() is None:
                    cp_proc.terminate()
                try:
                    cp_proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    cp_proc.kill()
                if cp_proc.stdout:
                    cp_proc.stdout.close()


if __name__ == "__main__":
    unittest.main()
