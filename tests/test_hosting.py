import argparse
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from fereld.hosting import add_host_parser, compose_command, run_host


class HostingTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.manifest = Path(temp.name) / "compose.yaml"
        self.manifest.write_text("services: {}")

    def args(self, action, *extra):
        p = argparse.ArgumentParser()
        add_host_parser(p.add_subparsers(dest="command"))
        return p.parse_args(["host", action, "--project", "demo", "--file", str(self.manifest), *extra])

    def test_deploy_validates_before_start(self):
        with patch("fereld.hosting.subprocess.run") as run, \
                patch("fereld.hosting.prepare_deploy", return_value=[Path("/state/override.yaml")]) as prepare:
            self.assertEqual(run_host(self.args("deploy")), 0)
        prepare.assert_called_once_with("demo", str(self.manifest), True, True)
        self.assertEqual(run.call_args_list[1].args[0][8:10], ["--file", "/state/override.yaml"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[0].args[0][-2:], ["config", "--quiet"])
        self.assertIn("--wait", run.call_args_list[1].args[0])
        self.assertTrue(all(call.kwargs["check"] for call in run.call_args_list))

    def test_failed_validation_prevents_deployment(self):
        with patch("fereld.hosting.subprocess.run", side_effect=subprocess.CalledProcessError(1, "docker")) as run, \
                patch("fereld.hosting.prepare_deploy") as prepare:
            self.assertEqual(run_host(self.args("deploy")), 1)
            self.assertEqual(run.call_count, 1)
            prepare.assert_not_called()

    def test_invalid_project_and_missing_manifest_rejected(self):
        with self.assertRaises(ValueError):
            compose_command("--evil", str(self.manifest), "deploy")
        with self.assertRaises(FileNotFoundError):
            compose_command("demo", str(self.manifest.parent / "missing"), "deploy")

    def test_remove_requires_confirmation_and_retains_volumes(self):
        with patch("fereld.hosting.subprocess.run") as run:
            self.assertEqual(run_host(self.args("remove")), 1)
            run.assert_not_called()
            self.assertEqual(run_host(self.args("remove", "--yes")), 0)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[-1], "down")
            self.assertNotIn("--volumes", cmd)

    def test_logs_and_status(self):
        self.assertEqual(compose_command("demo", str(self.manifest), "logs", tail=5, follow=True)[-4:], ["logs", "--tail", "5", "--follow"])
        self.assertEqual(compose_command("demo", str(self.manifest), "status")[-2:], ["ps", "--all"])
