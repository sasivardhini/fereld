"""Keeps the platform version consistent across packages, deploy files and docs."""

import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _sdk_version() -> str:
    text = (ROOT / "sdk" / "pyproject.toml").read_text()
    return re.search(r'^version = "([^"]+)"', text, re.M).group(1)


class VersionConsistencyTest(unittest.TestCase):
    def setUp(self):
        self.version = _sdk_version()
        self.minor = ".".join(self.version.split(".")[:2])

    def test_sdk_module_matches_pyproject(self):
        text = (ROOT / "sdk" / "fereld" / "__init__.py").read_text()
        self.assertIn(f'__version__ = "{self.version}"', text)

    def test_control_plane_matches_sdk(self):
        text = (ROOT / "control_plane" / "__init__.py").read_text()
        self.assertIn(f'__version__ = "{self.version}"', text)
        main = (ROOT / "control_plane" / "main.py").read_text()
        self.assertNotRegex(main, r'version="\d+\.\d+\.\d+"')

    def test_helm_chart_matches_sdk(self):
        chart = (ROOT / "deploy" / "k8s" / "helm" / "Chart.yaml").read_text()
        self.assertIn(f'appVersion: "{self.version}"', chart)
        values = (ROOT / "deploy" / "k8s" / "helm" / "values.yaml").read_text()
        for tag in re.findall(r'tag: "([^"]+)"', values):
            self.assertEqual(tag, self.version)

    def test_compose_images_match_sdk(self):
        compose = (ROOT / "docker-compose.prod.yml").read_text()
        tags = re.findall(r"image: fereld/[\w-]+:(\S+)", compose)
        self.assertEqual(tags, [self.version] * 2)

    def test_standalone_verify_package_matches_sdk(self):
        package = ROOT / "verify-ai"
        self.assertIn(f'version = "{self.version}"', (package / "pyproject.toml").read_text())
        self.assertIn(f'__version__ = "{self.version}"', (package / "fereld_verify" / "__init__.py").read_text())
        for name in ("ai_reliability.py", "verify_cli.py"):
            self.assertEqual((package / "fereld_verify" / name).read_bytes(), (ROOT / "sdk" / "fereld" / name).read_bytes())

    def test_docs_do_not_name_another_release(self):
        stale = []
        for path in (ROOT / "docs").glob("*.md"):
            for match in re.finditer(r"\bFereld (\d+\.\d+)(?:\.\d+)?\b", path.read_text()):
                if match.group(1) != self.minor:
                    stale.append(f"{path.name}: {match.group(0)}")
        self.assertEqual(stale, [], "docs name a release other than the current one")

    def test_support_table_uses_known_statuses(self):
        allowed = {"Stable", "Beta", "Experimental", "Planned", "Unsupported"}
        text = (ROOT / "docs" / "DEPLOYMENT_PROFILES.md").read_text()
        rows = [line for line in text.splitlines() if line.startswith("|") and not line.startswith("|---") and not line.startswith("| ---")]
        # Rows have three columns: capability, status, scope and evidence.
        cells = [[c.strip() for c in r.strip().strip("|").split("|")] for r in rows]
        statuses = [c[1] for c in cells if len(c) == 3 and c[0] != "Capability"]
        self.assertTrue(statuses)
        self.assertEqual(sorted(set(statuses) - allowed), [])


if __name__ == "__main__":
    unittest.main()
