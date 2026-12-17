import asyncio
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.routes import dashboard


class DashboardScriptTests(unittest.TestCase):
    def test_dashboard_uses_local_assets(self):
        response = asyncio.run(dashboard.dashboard_ui())
        html = response.body.decode()
        self.assertNotIn('cdn.tailwindcss.com', html)
        self.assertNotIn('FERELD_DASHBOARD_CSS', html)
        self.assertNotRegex(html, r'<script[^>]+src=')
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertIn('[hidden] { display:none!important; }', html)

    def test_dashboard_inline_script_is_valid_javascript(self):
        node = shutil.which("node")
        if not node:
            self.skipTest("node is not installed")
        response = asyncio.run(dashboard.dashboard_ui())
        html = response.body.decode() if hasattr(response, "body") else response
        scripts = re.findall(r"<script>(.*?)</script>", html, re.S)
        self.assertTrue(scripts)
        with tempfile.TemporaryDirectory() as tmp:
            for i, js in enumerate(scripts):
                path = Path(tmp) / f"script{i}.js"
                path.write_text(js)
                result = subprocess.run([node, "--check", str(path)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
