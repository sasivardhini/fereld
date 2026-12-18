"""Behavioral tests covering Category 5: Application Hosting."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import os
import sys
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database  # noqa: E402
from control_plane.durable_scheduler import DurableScheduler  # noqa: E402
from control_plane.hosting import HostingPlatform  # noqa: E402
from control_plane.manifest import manifest_drift, parse_manifest  # noqa: E402
from control_plane.routes.hosting import (  # noqa: E402
    AppCreateReq,
    EnvCreateReq,
    ProjectCreateReq,
    ServiceProvisionReq,
    create_app,
    create_environment,
    create_project,
    discover_internal_service,
    get_gateway_config,
    list_app_deployments,
    list_service_templates,
    list_stack_templates,
    provision_service,
)
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class ApplicationHostingCompleteTests(IsolatedDatabaseTestCase):
    def test_project_env_app_templates_discovery_and_gateway_config(self):
        org_a = Database.create_organization("host-org-a")["org_id"]
        org_b = Database.create_organization("host-org-b")["org_id"]
        auth_a = {"org_id": org_a, "role": "member"}
        auth_b = {"org_id": org_b, "role": "member"}

        proj = asyncio.run(create_project(ProjectCreateReq(name="prod-proj"), auth=auth_a))
        env = asyncio.run(create_environment(EnvCreateReq(project_id=proj["project_id"], name="staging"), auth=auth_a))
        app = asyncio.run(create_app(AppCreateReq(project_id=proj["project_id"], env_id=env["env_id"], name="web-api", port=8000), auth=auth_a))
        self.assertEqual(app["port"], 8000)

        deps = asyncio.run(list_app_deployments(app["app_id"], auth=auth_a))
        self.assertEqual(deps["deployments"], [])

        svc_tpls = asyncio.run(list_service_templates(auth=auth_a))
        self.assertIn("postgres", svc_tpls["templates"])
        stk_tpls = asyncio.run(list_stack_templates(auth=auth_a))
        self.assertIn("private-chatgpt", stk_tpls.get("stacks") or stk_tpls.get("templates") or {})

        svc = asyncio.run(
            provision_service(ServiceProvisionReq(project_id=proj["project_id"], env_id=env["env_id"], template_type="redis", name="cache-1"), auth=auth_a)
        )
        self.assertEqual(svc["internal_host"], f"cache-1.{org_a}.internal")

        disc_a = asyncio.run(discover_internal_service("cache-1", auth=auth_a))
        self.assertEqual(disc_a["internal_host"], f"cache-1.{org_a}.internal")
        with self.assertRaises(HTTPException) as ctx_b:
            asyncio.run(discover_internal_service("cache-1", auth=auth_b))
        self.assertEqual(ctx_b.exception.status_code, 404)

        gw = asyncio.run(get_gateway_config("app.example.com", upstream="127.0.0.1:8000", auth=auth_a))
        self.assertIn("app.example.com", gw["caddyfile"])
        self.assertIn("reverse_proxy 127.0.0.1:8000", gw["caddyfile"])

    def test_github_and_gitlab_webhook_signature_and_replay_rejection(self):
        body = b'{"ref":"refs/heads/main","repository":{"clone_url":"https://github.com/org/repo.git"}}'
        secret = "wh-secret-123"
        sig = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()

        self.assertTrue(HostingPlatform.verify_github_webhook(body, sig, secret, "deliv-1", "push"))
        # Replay of same delivery_id must be rejected
        self.assertFalse(HostingPlatform.verify_github_webhook(body, sig, secret, "deliv-1", "push"))
        # Wrong signature must be rejected
        self.assertFalse(HostingPlatform.verify_github_webhook(body, "sha256=bad", secret, "deliv-2", "push"))

        self.assertTrue(HostingPlatform.verify_gitlab_webhook("gl-sec", "gl-sec", "gl-uuid-1", "Push Hook"))
        self.assertFalse(HostingPlatform.verify_gitlab_webhook("gl-sec", "gl-sec", "gl-uuid-1", "Push Hook"))
        self.assertFalse(HostingPlatform.verify_gitlab_webhook("wrong", "gl-sec", "gl-uuid-2", "Push Hook"))

    def test_manifest_drift_detection_and_multi_host_app_worker_selection(self):
        org = Database.create_organization("drift-org")["org_id"]
        y1 = "version: '1'\nname: drift-stack\nservices:\n  api:\n    port: 8080\n    image: app:v1\n"
        self.assertIsNone(manifest_drift(org, "drift-stack", parse_manifest(y1)))

        # Multi-host worker placement selects least-loaded ONLINE worker in requested region
        DurableScheduler.upsert_worker_state(worker_id="app-w-1", hostname="h1", gpus=[], cpu_count=4.0, ram_gb=8.0, max_containers=4, region="us-east")
        DurableScheduler.upsert_worker_state(worker_id="app-w-2", hostname="h2", gpus=[], cpu_count=4.0, ram_gb=16.0, max_containers=4, region="us-east")
        DurableScheduler.upsert_worker_state(worker_id="app-w-3", hostname="h3", gpus=[], cpu_count=4.0, ram_gb=32.0, max_containers=4, region="eu-west")

        chosen_us = HostingPlatform.select_target_worker(region="us-east")
        self.assertIsNotNone(chosen_us)
        self.assertEqual(chosen_us["worker_id"], "app-w-2")  # higher RAM tie-breaker at 0 active_tasks

        chosen_eu = HostingPlatform.select_target_worker(region="eu-west")
        self.assertIsNotNone(chosen_eu)
        self.assertEqual(chosen_eu["worker_id"], "app-w-3")


if __name__ == "__main__":
    import unittest

    unittest.main()
