import sys
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database


from tests._isolated_db import IsolatedDatabaseTestCase


class InstallToolingAndManifestTests(IsolatedDatabaseTestCase):
    def test_doctor_diagnostics_collects_runtime_fields(self):
        from scripts.doctor import collect_diagnostics

        diag = collect_diagnostics("http://127.0.0.1:9")
        self.assertIn(diag["arch"], ("amd64", "arm64"))
        self.assertTrue(diag["python_ok"])
        self.assertFalse(diag["control_plane_healthy"])

    def test_setup_wizard_generates_0600_credentials_and_refuses_overwrite(self):
        import stat
        import tempfile
        from pathlib import Path
        from scripts.setup_wizard import generate_env_file

        with tempfile.TemporaryDirectory() as tmp:
            env_path = Path(tmp) / ".env.fereld"
            out = generate_env_file(env_path, host="0.0.0.0", database_url="postgresql://user:pw@db:5432/om")
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
            text = out.read_text(encoding="utf-8")
            self.assertIn("FERELD_API_KEY=om_live_", text)
            self.assertIn("FERELD_CLUSTER_TOKEN=om_cluster_", text)
            self.assertIn("FERELD_SECRET_KEY=", text)
            self.assertIn("FERELD_DATABASE_URL=postgresql://user:pw@db:5432/om", text)
            with self.assertRaises(FileExistsError):
                generate_env_file(env_path)

    def test_qualify_cuda_reports_blocked_without_gpu_and_passes_with_mocked_nvidia(self):
        import subprocess
        from scripts.qualify_cuda import run_cuda_qualification

        with patch("shutil.which", side_effect=lambda name: None if name == "nvidia-smi" else "/usr/bin/git"):
            blocked = run_cuda_qualification(execute_docker_gpu=False)
            self.assertEqual(blocked["status"], "BLOCKED_EXTERNAL")

        def _fake_which(name):
            return f"/usr/bin/{name}"

        def _fake_run(cmd, **kwargs):
            if cmd[0].endswith("nvidia-smi"):
                return subprocess.CompletedProcess(cmd, 0, stdout="GPU-123, NVIDIA RTX 4090, 24564 MiB, 550.54\n", stderr="")
            if cmd[0].endswith("docker"):
                return subprocess.CompletedProcess(cmd, 0, stdout="TENSOR_OK 1.23ms (256, 256)\n", stderr="")
            return subprocess.CompletedProcess(cmd, 0, stdout="ec7face\n", stderr="")

        with patch("shutil.which", side_effect=_fake_which), patch("subprocess.run", side_effect=_fake_run):
            ok = run_cuda_qualification(execute_docker_gpu=True)
            self.assertEqual(ok["status"], "PASS")
            self.assertTrue(ok["cuda_tensor_ok"])
            self.assertEqual(ok["gpus"][0]["uuid"], "GPU-123")

    def test_manifest_plan_is_ordered_and_does_not_claim_deployment(self):
        import asyncio
        from fastapi import HTTPException
        from control_plane.routes.hosting import ManifestApplyReq, apply_manifest_route

        raw = """
version: 1
name: private-ai-app
services:
  frontend:
    port: 3000
    depends_on: [backend]
  backend:
    port: 8000
    depends_on: [database, inference]
  database:
    template: postgres
  inference:
    engine: ollama
    model: qwen2.5:0.5b
  worker:
    runtime: python
policies:
  cloud_spending: disabled
"""
        org = Database.create_organization("manifest-org")["org_id"]
        agent = {"org_id": org, "role": "agent", "is_agent": True}
        draft = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=raw, dry_run=True), auth=agent))
        self.assertTrue(draft["dry_run"])
        order = draft["plan"]["order"]
        self.assertLess(order.index("database"), order.index("backend"))
        self.assertLess(order.index("inference"), order.index("backend"))
        self.assertLess(order.index("backend"), order.index("frontend"))
        for auth, status in ((agent, 403), ({"org_id": org, "role": "member"}, 501)):
            with self.assertRaises(HTTPException) as refused:
                asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=raw), auth=auth))
            self.assertEqual(refused.exception.status_code, status)
        self.assertIsNone(Database.kv_get("manifests", "manifest:private-ai-app", org))
        for invalid in (
            "invalid: [",
            raw.replace("version: 1", "version: 2"),
            raw.replace("depends_on: [backend]", "depends_on: [unknown]"),
            raw.replace("depends_on: [backend]", "depends_on: [frontend]"),
        ):
            with self.assertRaises(HTTPException) as error:
                asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=invalid, dry_run=True), auth=agent))
            self.assertEqual(error.exception.status_code, 400)

        # All 10 complete AI application stack templates parse and plan cleanly without claiming live deployment
        from control_plane.manifest import parse_manifest, plan_manifest
        from control_plane.routes.hosting import list_stack_templates
        stacks = asyncio.run(list_stack_templates(auth={"org_id": org, "role": "read_only"}))["stacks"]
        self.assertEqual(len(stacks), 10)
        for s_name, s_info in stacks.items():
            parsed = parse_manifest(s_info["yaml"])
            planned = plan_manifest(parsed)
            self.assertGreaterEqual(len(planned["actions"]), 2, s_name)

        for bad_yaml in (
            "- list-not-dict",
            "version: '1'\nname: 123\nservices:\n  a:\n    port: 80\n",
            "version: '1'\nname: app\nservices: {}\n",
            "version: '1'\nname: app\nservices:\n  a: not-a-dict\n",
            "version: '1'\nname: app\nservices:\n  a:\n    port: 99999\n",
            "version: '1'\nname: app\nservices:\n  a:\n    template: postgres\n    runtime: python\n",
        ):
            with self.assertRaises(ValueError):
                parse_manifest(bad_yaml)

    def test_reconcile_manifest_and_rollback(self):
        import asyncio
        import os
        from fastapi import HTTPException
        from control_plane.hosting import HostingPlatform
        from control_plane.routes.hosting import ManifestApplyReq, apply_manifest_route, rollback_manifest_route

        org = Database.create_organization("manifest-reconcile-org")["org_id"]
        member = {"org_id": org, "role": "member"}
        agent = {"org_id": org, "role": "agent", "is_agent": True}
        # A public Dict entry cannot supply project IDs or deployment history.
        Database.kv_set("manifests", "manifest:web-stack", {"project_id": "untrusted"}, org)

        # Managed service + image-backed app manifest fails closed when Docker hosting runtime is disabled
        yaml_v1 = """
version: "1"
name: web-stack
services:
  db:
    template: redis
  api:
    port: 8080
    image: app:v1
    depends_on: [db]
"""
        with self.assertRaises(HTTPException) as ctx_disabled:
            asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_v1, dry_run=False), auth=member))
        self.assertEqual(ctx_disabled.exception.status_code, 501)

        with (
            patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}),
            patch.object(HostingPlatform, "provision_managed_service", return_value={"service_id": "svc-1", "status": "RUNNING"}) as m_svc,
            patch.object(HostingPlatform, "deploy_app", side_effect=[
                {"deployment_id": "dep-1", "status": "ACTIVE"},
                {"deployment_id": "dep-2", "status": "ACTIVE"},
            ]) as m_dep,
            patch.object(HostingPlatform, "rollback_app", return_value={"active_deployment_id": "dep-rollback", "status": "RUNNING"}) as m_rb,
        ):
            r1 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_v1, dry_run=False), auth=member))
            self.assertNotEqual(r1["project_id"], "untrusted")
            self.assertEqual(Database.kv_get("manifests", "manifest:web-stack", org), {"project_id": "untrusted"})
            self.assertEqual(r1["services"]["db"]["service_id"], "svc-1")
            self.assertEqual(r1["services"]["api"]["deployment_id"], "dep-1")
            m_svc.assert_called_once()
            repeated = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_v1, dry_run=False), auth=member))
            self.assertEqual(repeated["services"], r1["services"])
            m_dep.assert_called_once()

            yaml_v2 = yaml_v1.replace("app:v1", "app:v2")
            r2 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_v2, dry_run=False), auth=member))
            self.assertEqual(r2["services"]["api"]["deployment_id"], "dep-2")
            self.assertEqual(m_dep.call_count, 2)

            with self.assertRaises(HTTPException) as ctx_agent:
                asyncio.run(rollback_manifest_route("web-stack", confirm=True, auth=agent))
            self.assertEqual(ctx_agent.exception.status_code, 403)
            with self.assertRaises(HTTPException) as ctx_conf:
                asyncio.run(rollback_manifest_route("web-stack", confirm=False, auth=member))
            self.assertEqual(ctx_conf.exception.status_code, 400)

            rb = asyncio.run(rollback_manifest_route("web-stack", confirm=True, auth=member))
            self.assertEqual(rb["status"], "ROLLED_BACK")
            self.assertEqual(rb["services"]["api"]["deployment_id"], "dep-rollback")
            self.assertEqual(rb["services"]["api"]["image"], "app:v1")
            m_rb.assert_called_once_with(r1["services"]["api"]["app_id"], org, "dep-1")


if __name__ == "__main__":
    unittest.main()
