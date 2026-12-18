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


class ReleaseChecksumsTest(unittest.TestCase):
    def test_sha256sums_verify_in_flat_download_directory(self):
        """Release assets download flat, so SHA256SUMS must not name the dist/ build directory."""
        import hashlib
        import os
        import shutil
        import subprocess
        import tempfile

        if not shutil.which("sha256sum"):
            self.skipTest("sha256sum not installed")
        text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
        step = text.split("- name: Write checksums", 1)[1].split("- name:", 1)[0]
        script = "\n".join(line.strip() for line in step.split("run: |", 1)[1].splitlines() if line.strip())
        with tempfile.TemporaryDirectory() as build, tempfile.TemporaryDirectory() as download:
            os.mkdir(os.path.join(build, "dist"))
            names = ["fereld-9.9.9-py3-none-any.whl", "fereld-9.9.9.tar.gz"]
            for name in names:
                pathlib.Path(build, "dist", name).write_bytes(name.encode())
            sbom = "fereld-v9.9.9-sbom.cdx.json"
            pathlib.Path(build, sbom).write_text("{}")
            subprocess.run(["bash", "-ec", script], cwd=build, check=True, env={**os.environ, "GITHUB_REF_NAME": "v9.9.9"})
            for name in names:
                shutil.copy(os.path.join(build, "dist", name), download)
            shutil.copy(os.path.join(build, sbom), download)
            shutil.copy(os.path.join(build, "SHA256SUMS"), download)
            listed = {}
            for line in pathlib.Path(download, "SHA256SUMS").read_text().splitlines():
                digest, name = line.split(maxsplit=1)
                listed[name] = digest
            self.assertEqual(sorted(listed), sorted(names + [sbom]))
            for name, digest in listed.items():
                self.assertEqual(hashlib.sha256(pathlib.Path(download, name).read_bytes()).hexdigest(), digest)


if __name__ == "__main__":
    unittest.main()
