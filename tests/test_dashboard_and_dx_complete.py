"""Behavioral tests covering Category 15: Dashboard and Developer Experience."""
from __future__ import annotations

import asyncio
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.main import app as fastapi_app, serve_react_dashboard  # noqa: E402
from control_plane.routes.dashboard import get_system_status  # noqa: E402
from control_plane.routes.shell import shell_websocket  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class _FakeShellWS:
    def __init__(self):
        self.closed: list[tuple[int, str]] = []

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


class DashboardAndDxCompleteTests(IsolatedDatabaseTestCase):
    def test_react_dashboard_spa_and_api_status_and_shell_auth(self):
        dist_index = ROOT / "dashboard-ui" / "dist" / "index.html"
        self.assertTrue(dist_index.is_file(), "dashboard-ui/dist/index.html must be built")

        resp = asyncio.run(serve_react_dashboard())
        self.assertEqual(resp.status_code, 200)
        self.assertIn("text/html", resp.media_type)

        # Ensure /app, /dashboard, and /api/status routes are registered on the main FastAPI app
        openapi_paths = set(fastapi_app.openapi()["paths"].keys())
        self.assertIn("/app", openapi_paths)
        self.assertIn("/dashboard", openapi_paths)
        self.assertIn("/api/status", openapi_paths)

        status_data = asyncio.run(get_system_status(auth={"org_id": "default-org", "role": "read_only"}))
        for key in ("workers", "tasks", "apps", "llms", "sandboxes", "telemetry"):
            self.assertIn(key, status_data)

        # Shell WebSocket must fail closed on invalid token
        ws_bad = _FakeShellWS()
        asyncio.run(shell_websocket(ws_bad, token="invalid-token"))
        self.assertEqual(ws_bad.closed[0][0], 4001)

    def test_typescript_sdk_build_exports_fereld_and_openmodal_aliases(self):
        pkg = json.loads((ROOT / "sdk-ts" / "package.json").read_text())
        self.assertEqual(pkg["name"], "fereld")
        dts = ROOT / "sdk-ts" / "dist" / "index.d.ts"
        js = ROOT / "sdk-ts" / "dist" / "index.js"
        self.assertTrue(dts.is_file())
        self.assertTrue(js.is_file())
        dts_text = dts.read_text()
        self.assertIn("FereldClient", dts_text)
        self.assertIn("OpenModalClient", dts_text)


if __name__ == "__main__":
    unittest.main()
