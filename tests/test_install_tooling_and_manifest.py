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
            self.assertIn("FERELD_CLUSTER_TOKEN=fereld_cluster_", text)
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
            patch.object(HostingPlatform, "rollback_app", return_value={"deployment_id": "dep-1", "status": "ACTIVE"}) as m_rb,
        ):
            r1 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_v1, dry_run=False), auth=member))
            self.assertEqual(r1["services"]["db"]["service_id"], "svc-1")
            self.assertEqual(r1["services"]["api"]["deployment_id"], "dep-1")
            m_svc.assert_called_once()
            # Manifest state must NOT live in user-writable kv_store
            self.assertIsNone(Database.kv_get("manifests", "manifest:web-stack", org))

            # Unchanged manifest must be an idempotent no-op (no duplicate deploy_app call)
            r1_noop = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_v1, dry_run=False), auth=member))
            self.assertTrue(r1_noop["idempotent_noop"])
            self.assertEqual(m_dep.call_count, 1)

            yaml_v2 = yaml_v1.replace("app:v1", "app:v2")
            r2 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_v2, dry_run=False), auth=member))
            self.assertEqual(r2["services"]["api"]["deployment_id"], "dep-2")
            self.assertEqual(m_dep.call_count, 2)

            # Removing a service in v3 cleans up the removed service
            yaml_v3 = """
version: "1"
name: web-stack
services:
  api:
    port: 8080
    image: app:v2
"""
            with patch("control_plane.manifest._cleanup_removed_service") as m_clean:
                r3 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_v3, dry_run=False), auth=member))
                self.assertNotIn("db", r3["services"])
                m_clean.assert_called_once()

            with self.assertRaises(HTTPException) as ctx_agent:
                asyncio.run(rollback_manifest_route("web-stack", confirm=True, auth=agent))
            self.assertEqual(ctx_agent.exception.status_code, 403)
            with self.assertRaises(HTTPException) as ctx_conf:
                asyncio.run(rollback_manifest_route("web-stack", confirm=False, auth=member))
            self.assertEqual(ctx_conf.exception.status_code, 400)

            rb = asyncio.run(rollback_manifest_route("web-stack", confirm=True, auth=member))
            self.assertEqual(rb["status"], "ROLLED_BACK")
            self.assertIn("db", rb["services"])
            self.assertEqual(rb["services"]["api"]["deployment_id"], "dep-1")
            m_rb.assert_called_once()

    def test_live_docker_manifest_reconcile_and_rollback(self):
        import asyncio
        import os
        import shutil
        import subprocess
        import tempfile
        import uuid
        from control_plane.routes.hosting import ManifestApplyReq, apply_manifest_route, rollback_manifest_route

        require_live = os.getenv("FERELD_REQUIRE_LIVE_DOCKER", "").strip() == "1"
        if not shutil.which("docker"):
            if require_live:
                self.fail("Docker required when LIVE_DOCKER=1")
            self.skipTest("Docker not installed")
        if subprocess.run(["docker", "image", "inspect", "python:3.10-slim"], capture_output=True, timeout=10).returncode != 0:
            if require_live:
                self.fail("python:3.10-slim base image required")
            self.skipTest("python:3.10-slim not cached")

        tag_v1 = f"fereld-manifest-test:{uuid.uuid4().hex[:8]}-v1"
        tag_v2 = f"fereld-manifest-test:{uuid.uuid4().hex[:8]}-v2"
        with tempfile.TemporaryDirectory() as bdir:
            bpath = Path(bdir)
            (bpath / "Dockerfile").write_text("FROM python:3.10-slim\nRUN echo ok > /tmp/health && echo v1 > /tmp/ver.txt\nWORKDIR /tmp\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n")
            subprocess.run(["docker", "build", "-t", tag_v1, str(bpath)], check=True, capture_output=True, timeout=60)
            (bpath / "Dockerfile").write_text("FROM python:3.10-slim\nRUN echo ok > /tmp/health && echo v2 > /tmp/ver.txt\nWORKDIR /tmp\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n")
            subprocess.run(["docker", "build", "-t", tag_v2, str(bpath)], check=True, capture_output=True, timeout=60)

        org = Database.create_organization("live-manifest-org")["org_id"]
        member = {"org_id": org, "role": "member"}
        y1 = f"version: '1'\nname: live-m\nservices:\n  web:\n    port: 8080\n    image: {tag_v1}\n"
        y2 = f"version: '1'\nname: live-m\nservices:\n  web:\n    port: 8080\n    image: {tag_v2}\n"
        try:
            with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker", "no_proxy": "127.0.0.1,localhost"}):
                r1 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=y1, dry_run=False), auth=member))
                self.assertEqual(r1["services"]["web"]["status"], "ACTIVE")
                r2 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=y2, dry_run=False), auth=member))
                self.assertEqual(r2["services"]["web"]["status"], "ACTIVE")
                rb = asyncio.run(rollback_manifest_route("live-m", confirm=True, auth=member))
                self.assertEqual(rb["status"], "ROLLED_BACK")
                from control_plane.manifest import _cleanup_removed_service
                _cleanup_removed_service(org, rb["services"]["web"])
        finally:
            subprocess.run(["docker", "rmi", "-f", tag_v1, tag_v2], capture_output=True, check=False)
            from control_plane.manifest import stack_network_name
            subprocess.run(["docker", "network", "rm", stack_network_name(org, "live-m")], capture_output=True, check=False)
            from control_plane.hosting import HostingPlatform
            subprocess.run(["docker", "network", "rm", HostingPlatform.org_network_name(org)], capture_output=True, check=False)

    def test_manifest_managed_service_failure_and_worker_inference_reconcile(self):
        import os
        from control_plane.agent_platform import InferenceEngineAdapter
        from control_plane.db_backend import get_db
        from control_plane.hosting import HostingPlatform
        from control_plane.manifest import parse_manifest, reconcile_manifest

        org = Database.create_organization("manifest-hardening-org")["org_id"]

        # 1. Failed managed service must abort reconciliation, clean up, and NOT mark manifest ACTIVE
        bad_yaml = """
version: "1"
name: failing-db-stack
services:
  db:
    template: postgres
"""
        with patch.object(
            HostingPlatform,
            "provision_managed_service",
            return_value={"service_id": "svc-failed-1", "status": "FAILED"},
        ), patch("control_plane.manifest._cleanup_removed_service") as m_clean:
            with self.assertRaisesRegex(RuntimeError, "provisioning failed"):
                reconcile_manifest(org, parse_manifest(bad_yaml))
            m_clean.assert_called_once()
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT status FROM manifest_deployments WHERE org_id = ? AND name = ?", (org, "failing-db-stack"))
            self.assertIsNone(cur.fetchone())
        finally:
            cur.close()
            conn.close()

        # 2. Worker + Inference services reconcile when healthy runtime/endpoint exists
        ai_yaml = """
version: "1"
name: ai-worker-stack
services:
  llm:
    engine: ollama
    model: qwen2.5:0.5b
  bg:
    runtime: python
    cpu: 2
    depends_on: [llm]
"""
        with (
            patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}),
            patch.object(InferenceEngineAdapter, "probe_engines", return_value={"ollama": {"installed": True, "endpoint": "http://127.0.0.1:11434/v1"}}),
            patch.object(InferenceEngineAdapter, "check_server_health", return_value=True),
            patch.object(HostingPlatform, "deploy_app", return_value={"deployment_id": "dep-wrk-1", "status": "ACTIVE"}),
        ):
            res = reconcile_manifest(org, parse_manifest(ai_yaml))
            self.assertEqual(res["status"], "ACTIVE")
            self.assertEqual(res["services"]["llm"]["kind"], "inference")
            self.assertEqual(res["services"]["llm"]["endpoint"], "http://127.0.0.1:11434/v1")
            self.assertEqual(res["services"]["bg"]["kind"], "worker")
            self.assertEqual(res["services"]["bg"]["deployment_id"], "dep-wrk-1")

    def test_manifest_lease_fencing_rejects_stale_writer(self):
        import os
        from control_plane.db_backend import get_db
        from control_plane.ha_coordinator import HACoordinator
        from control_plane.hosting import HostingPlatform
        from control_plane.manifest import parse_manifest, reconcile_manifest

        org = Database.create_organization("manifest-fence-org")["org_id"]
        y1 = "version: '1'\nname: fenced-app\nservices:\n  web:\n    port: 8080\n    image: app:v1\n"
        y2 = "version: '1'\nname: fenced-app\nservices:\n  web:\n    port: 8080\n    image: app:v2\n"

        with (
            patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}),
            patch.object(HostingPlatform, "deploy_app", return_value={"deployment_id": "dep-v2", "status": "ACTIVE"}),
            patch.object(HACoordinator, "try_acquire_or_renew_lease", return_value={"is_leader": True, "fencing_token": 5}),
        ):
            r2 = reconcile_manifest(org, parse_manifest(y2))
            self.assertEqual(r2["fencing_token"], 5)

        # Simulate stale writer with older fencing_token=3 attempting to overwrite v2 with v1
        with (
            patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}),
            patch.object(HostingPlatform, "deploy_app", return_value={"deployment_id": "dep-v1", "status": "ACTIVE"}),
            patch.object(HACoordinator, "try_acquire_or_renew_lease", return_value={"is_leader": True, "fencing_token": 3}),
        ):
            with self.assertRaisesRegex(RuntimeError, "Stale manifest fencing token"):
                reconcile_manifest(org, parse_manifest(y1))

        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT fencing_token, services_json FROM manifest_deployments WHERE org_id = ? AND name = ?", (org, "fenced-app"))
            row = dict(cur.fetchone())
            self.assertEqual(int(row["fencing_token"]), 5)
            self.assertIn("app:v2", row["services_json"])
        finally:
            cur.close()
            conn.close()


if __name__ == "__main__":
    unittest.main()
