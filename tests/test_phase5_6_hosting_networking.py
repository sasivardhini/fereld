import hashlib
import hmac
import tempfile
import unittest
from pathlib import Path

from control_plane import config
from control_plane.database import init_db
from control_plane.hosting import HostingPlatform
from control_plane.networking import (
    compute_domain_verification_token,
    generate_caddyfile,
    generate_traefik_dynamic_config,
    resolve_internal_service,
)


class TestPhase5And6HostingNetworking(unittest.TestCase):
    def setUp(self):
        self._orig_db_url = config.DATABASE_URL
        self._orig_db_path = config.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.DATABASE_URL = ""
        config.DB_PATH = Path(self._tmp.name) / "test_hosting.db"
        init_db()

    def tearDown(self):
        config.DATABASE_URL = self._orig_db_url
        config.DB_PATH = self._orig_db_path
        self._tmp.cleanup()

    def test_project_env_app_deploy_healthcheck_and_rollback(self):
        prj = HostingPlatform.create_project("org-h1", "web-suite")
        env = HostingPlatform.create_environment("org-h1", prj["project_id"], "staging", {"DB_PASS": "secret123"})
        self.assertEqual(HostingPlatform.get_environment_variables(env["env_id"], "org-h1"), {"DB_PASS": "secret123"})

        app = HostingPlatform.create_app("org-h1", prj["project_id"], env["env_id"], "api-svc", port=9000)

        # Fail-closed when runtime is disabled and no deploy_runner is supplied
        d0 = HostingPlatform.deploy_app(app["app_id"], "org-h1", "sha-v0", "api:v0", image_digest="sha256:0000")
        self.assertEqual(d0["status"], "FAILED")

        # Deploy v1 (healthy)
        d1 = HostingPlatform.deploy_app(
            app["app_id"], "org-h1", "sha-v1", "api:v1", image_digest="sha256:1111", deploy_runner=lambda _ctx: True
        )
        self.assertEqual(d1["status"], "ACTIVE")

        # Deploy v2 (unhealthy -> must preserve v1 as active!)
        d2 = HostingPlatform.deploy_app(
            app["app_id"],
            "org-h1",
            "sha-v2",
            "api:v2",
            image_digest="sha256:2222",
            healthcheck_fn=lambda: False,
            deploy_runner=lambda _ctx: True,
        )
        self.assertEqual(d2["status"], "FAILED")

        # Deploy v3 (healthy)
        d3 = HostingPlatform.deploy_app(
            app["app_id"], "org-h1", "sha-v3", "api:v3", image_digest="sha256:3333", deploy_runner=lambda _ctx: True
        )
        self.assertEqual(d3["status"], "ACTIVE")

        # Exact rollback to v1
        rb = HostingPlatform.rollback_app(app["app_id"], "org-h1", d1["deployment_id"], deploy_runner=lambda _ctx: True)
        self.assertEqual(rb["active_image_digest"], "sha256:1111")

        # Volume attachment
        vol = HostingPlatform.attach_volume(app["app_id"], "org-h1", "uploads", "/data/uploads", 2048)
        self.assertEqual(vol["mount_path"], "/data/uploads")

    def test_signed_replay_resistant_github_webhook(self):
        secret = "whsec_test_12345"
        body = b'{"ref":"refs/heads/main"}'
        sig = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()

        self.assertTrue(HostingPlatform.verify_github_webhook(body, sig, secret, "deliv-1", "push"))
        # Replay of same delivery ID must fail
        self.assertFalse(HostingPlatform.verify_github_webhook(body, sig, secret, "deliv-1", "push"))
        # Tampered signature must fail
        self.assertFalse(HostingPlatform.verify_github_webhook(body, "sha256=deadbeef", secret, "deliv-2", "push"))

    def test_managed_services_tenant_isolation_and_gateway_configs(self):
        prj = HostingPlatform.create_project("org-net-a", "core")
        svc = HostingPlatform.provision_managed_service("org-net-a", prj["project_id"], prj["default_env_id"], "postgres", "main-db")
        self.assertEqual(svc["internal_host"], "main-db.org-net-a.internal")

        # Tenant isolation: org-net-a can resolve; org-net-b cannot
        self.assertIsNotNone(resolve_internal_service("org-net-a", "main-db"))
        self.assertIsNone(resolve_internal_service("org-net-b", "main-db"))

        routes = [{"domain": "app.example.com", "upstream": "127.0.0.1:9000", "health_uri": "/healthz"}]
        caddy = generate_caddyfile(routes)
        self.assertIn("app.example.com", caddy)
        self.assertIn("flush_interval -1", caddy)

        traefik = generate_traefik_dynamic_config(routes)
        self.assertIn("Host(`app.example.com`)", traefik["http"]["routers"]["app-0"]["rule"])

        txt = compute_domain_verification_token("org-net-a", "app.example.com")
        self.assertTrue(txt.startswith("openmodal-domain-verification="))
