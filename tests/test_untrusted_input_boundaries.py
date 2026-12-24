"""Values from members and files from tasks cannot reach the shared gateway config or the worker's own files."""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

from agent.worker_files import _read_task_file, _write_task_file
from control_plane.hosting import HostingPlatform
from control_plane.networking import generate_caddyfile
from control_plane.routes import metrics
from tests._isolated_db import IsolatedDatabaseTestCase


class GatewayRouteTests(IsolatedDatabaseTestCase):
    def create(self, org="org-a", name="web", **fields):
        return HostingPlatform.create_app(org, "p", "e", name, **fields)

    def test_config_syntax_is_rejected(self):
        for domain in ("a.example {\n respond hi\n}", "a.example b.example", "a.example,b.example", "a.example\n", "{$HOME}", "*"):
            with self.subTest(domain=domain):
                with self.assertRaisesRegex(ValueError, "Domain"):
                    self.create(custom_domain=domain)
                with self.assertRaisesRegex(ValueError, "Domain"):
                    generate_caddyfile([{"domain": domain, "upstream": "127.0.0.1:1"}])
        for path in ("/ok\n}", "/a {b}", "@other.example/", "health", "/a b"):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "Health check path"):
                self.create(healthcheck_path=path)

    def test_app_name_cannot_inject_through_the_default_domain(self):
        record = self.create(name="x {\n respond hi\n}\ny")
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "Caddyfile"
            with patch.dict(os.environ, {"FERELD_GATEWAY_CONFIG_PATH": str(config)}), self.assertRaisesRegex(ValueError, "Domain"):
                HostingPlatform._switch_gateway_traffic(record, "candidate", 1234)
            self.assertFalse(config.exists())

    def test_domain_of_another_organization_cannot_be_claimed(self):
        self.create(custom_domain="shop.example.com")
        self.create(custom_domain="shop.example.com")
        for domain in ("shop.example.com", "SHOP.example.com", "web.org-a.fereld.local"):
            with self.subTest(domain=domain), self.assertRaisesRegex(ValueError, "already in use"):
                self.create(org="org-b", custom_domain=domain)


class ContainerSecretTests(unittest.TestCase):
    def test_values_stay_out_of_the_command_line(self):
        args, cli_env = HostingPlatform._env_args({"POSTGRES_PASSWORD": "s3cret", "CERT": "line1\nline2"})
        self.assertEqual(args, ["-e", "POSTGRES_PASSWORD", "-e", "CERT"])
        self.assertEqual((cli_env["POSTGRES_PASSWORD"], cli_env["CERT"]), ("s3cret", "line1\nline2"))

    def test_app_settings_cannot_change_the_docker_cli(self):
        with patch.dict(os.environ, {"PATH": "/usr/bin"}):
            args, cli_env = HostingPlatform._env_args({"PATH": "/app", "DOCKER_HOST": "tcp://x", "LD_PRELOAD": "/x.so"})
        self.assertEqual(cli_env["PATH"], "/usr/bin")
        self.assertNotIn("tcp://x", cli_env.values())
        self.assertNotIn("/x.so", cli_env.values())
        self.assertIn("PATH=/app", args)


class TaskFileTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.outside = Path(tmp.name) / "outside"
        self.outside.write_text("private")
        self.path = str(Path(tmp.name) / "result.pkl")

    def test_links_are_not_read(self):
        os.symlink(self.outside, self.path)
        with self.assertRaisesRegex(RuntimeError, "unreadable result.pkl"):
            _read_task_file(self.path)

    def test_links_are_replaced_not_written_through(self):
        os.symlink(self.outside, self.path)
        _write_task_file(self.path, b"payload")
        self.assertEqual(self.outside.read_text(), "private")
        self.assertEqual(_read_task_file(self.path), b"payload")

    def test_pipes_do_not_block_the_worker(self):
        os.mkfifo(self.path)
        with self.assertRaisesRegex(RuntimeError, "not a regular file"):
            _read_task_file(self.path)

    def test_missing_file(self):
        self.assertIsNone(_read_task_file(self.path))


class MetricsTokenTests(unittest.TestCase):
    def test_route_checks_the_token(self):
        [route] = [r for r in metrics.router.routes if r.path == "/metrics"]
        self.assertIn(metrics._check_metrics_token, [d.dependency for d in route.dependencies])

    def test_token_is_required_once_configured(self):
        metrics._check_metrics_token(None)
        with patch.dict(os.environ, {"FERELD_METRICS_TOKEN": "scrape"}):
            for header in (None, "", "Bearer wrong", "Bearer "):
                with self.subTest(header=header), self.assertRaises(HTTPException) as denied:
                    metrics._check_metrics_token(header)
                self.assertEqual(denied.exception.status_code, 401)
            metrics._check_metrics_token("Bearer scrape")


if __name__ == "__main__":
    unittest.main()
