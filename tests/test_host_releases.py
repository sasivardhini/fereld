import argparse
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from openmodal.hosting import add_host_parser, run_host
from openmodal import releases


class ReleaseTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.repo = self.root / "source"
        self.repo.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()
        self.git("init")
        self.git("config", "user.name", "Release Test")
        self.git("config", "user.email", "test@example.invalid")
        self.first = self.commit("one")
        self.second = self.commit("two")

    def git(self, *args):
        return subprocess.check_output(["git", "-C", str(self.repo), *args], text=True).strip()

    def commit(self, version):
        (self.repo / "compose.yaml").write_text("services: {}\n# " + version)
        self.git("add", "compose.yaml")
        self.git("commit", "-m", version)
        return self.git("rev-parse", "HEAD")

    def args(self, action, *extra):
        p = argparse.ArgumentParser()
        add_host_parser(p.add_subparsers(dest="command"))
        return p.parse_args(["host", action, "--project", "demo", *extra])

    def deploy(self, ref):
        return run_host(self.args("git-deploy", "--repo", str(self.repo), "--ref", ref, "--file", "compose.yaml"))

    def test_releases_are_retained_and_rollback_reapplies_previous_commit(self):
        with patch.object(releases, "_project_dir", return_value=self.state), patch.object(releases, "_apply") as apply:
            self.assertEqual(self.deploy(self.first), 0)
            self.assertEqual(self.deploy(self.second), 0)
            state = releases._read(self.state)
            first = state["operations"][0]["release"]
            second = state["current"]
            self.assertNotEqual(first["id"], second["id"])
            self.assertEqual(second["commit"], self.second)
            self.assertEqual(run_host(self.args("rollback", "--release", first["id"], "--yes")), 0)
            self.assertEqual(releases._read(self.state)["current"], first)
            self.assertEqual(apply.call_count, 3)
            checkout = self.state / "releases" / first["id"]
            self.assertIn("# one", (checkout / "compose.yaml").read_text())

    def test_failed_deployment_records_failure_without_advancing_current(self):
        with patch.object(releases, "_project_dir", return_value=self.state), patch.object(releases, "_apply") as apply:
            self.assertEqual(self.deploy(self.first), 0)
            previous = releases._read(self.state)["current"]
            apply.side_effect = subprocess.CalledProcessError(1, "docker")
            self.assertEqual(self.deploy(self.second), 1)
            state = releases._read(self.state)
            self.assertEqual(state["current"], previous)
            self.assertEqual(state["operations"][-1]["status"], "failed")

    def test_rollback_requires_confirmation(self):
        with patch.object(releases, "_project_dir") as directory:
            self.assertEqual(run_host(self.args("rollback", "--release", "unknown")), 1)
            directory.assert_not_called()

    def test_dirty_source_is_not_deployed_and_manifest_cannot_escape(self):
        (self.repo / "compose.yaml").write_text("uncommitted")
        release = releases._release_checkout(self.state, str(self.repo), self.second, "compose.yaml")
        checkout = self.state / "releases" / release["id"]
        self.assertIn("# two", (checkout / "compose.yaml").read_text())
        with self.assertRaises(ValueError):
            releases._manifest(checkout, "../outside.yaml")
        (checkout / "compose.yaml").write_text("tampered")
        with self.assertRaisesRegex(ValueError, "modified"):
            releases._apply(self.state, "demo", release, 120)


if __name__ == "__main__":
    unittest.main()
