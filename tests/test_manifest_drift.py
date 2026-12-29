"""Manifest drift detection, accurate stack status, partial-failure recovery and repair.

Uses the real reconciler against the real (isolated SQLite) DB layer. Only the container runtime is
substituted in the unit tests (via the platform's own `deploy_runner` / `launch_runner` hooks and a
patched Docker inspector); `test_live_docker_*` exercises real Docker and skips when it is unavailable
unless FERELD_REQUIRE_LIVE_DOCKER=1.
"""
import asyncio
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane import manifest as M  # noqa: E402
from control_plane import manifest_inspect, manifest_runtime  # noqa: E402
from control_plane.database import Database  # noqa: E402
from control_plane.db_backend import get_db  # noqa: E402
from control_plane.hosting import HostingPlatform  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402

_real_deploy_app = HostingPlatform.deploy_app.__func__
_real_provision = HostingPlatform.provision_managed_service.__func__


def _rows(sql, params=()):
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        return [dict(r) for r in cur.fetchall()]
    finally:
        cur.close()
        conn.close()


class FakeRuntime:
    """Records platform calls; deploys go through the real HostingPlatform DB paths with a fake runner."""

    def __init__(self):
        self.fail_images = set()
        self.fail_templates = set()
        self.deploy_calls = []
        self.provision_calls = []
        self.rollback_calls = []

    def deploy_app(self, app_id, org_id, commit_sha, image_tag, **kwargs):
        self.deploy_calls.append((app_id, image_tag))
        ok = image_tag not in self.fail_images
        return _real_deploy_app(
            HostingPlatform, app_id, org_id, commit_sha, image_tag, image_digest=f"sha256:{uuid.uuid4().hex}",
            deploy_runner=lambda ctx: ok, healthcheck_fn=lambda: ok, fence_check=kwargs.get("fence_check"),
        )

    def provision(self, org_id, project_id, env_id, template_type, name, **kwargs):
        self.provision_calls.append((name, template_type))
        ok = template_type not in self.fail_templates
        return _real_provision(HostingPlatform, org_id, project_id, env_id, template_type, name, launch_runner=lambda ctx: ok)

    def rollback_app(self, app_id, org_id, target_deployment_id, **kwargs):
        self.rollback_calls.append((app_id, target_deployment_id))
        return {"app_id": app_id, "active_deployment_id": f"dep_rb_{uuid.uuid4().hex[:6]}", "status": "RUNNING"}

    def patches(self):
        return [
            patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}),
            patch.object(HostingPlatform, "deploy_app", side_effect=self.deploy_app),
            patch.object(HostingPlatform, "provision_managed_service", side_effect=self.provision),
            patch.object(HostingPlatform, "rollback_app", side_effect=self.rollback_app),
        ]


class _Patched:
    def __init__(self, patches):
        self.patches = patches

    def __enter__(self):
        for p in self.patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in reversed(self.patches):
            p.stop()


def _no_containers():
    """Docker reachable, but no Fereld container/volume exists."""
    return _Patched([
        patch.object(manifest_runtime, "_docker_inspect", return_value=(True, None)),
        patch.object(manifest_runtime, "_find_app_containers", return_value=[]),
    ])


def _fake_containers(running=True, image_ok=True):
    """Every container exists; app containers run the recorded digest unless image_ok=False."""

    def inspect(object_type, name):
        if object_type == "volume":
            return True, {"Name": name}
        doc = {
            "Name": "/" + name,
            "State": {"Running": running, "Status": "running" if running else "exited", "ExitCode": 0 if running else 137,
                      "Health": {"Status": "healthy"}},
            "Config": {"Image": "redis:7-alpine", "Hostname": "abc123", "ExposedPorts": {"8080/tcp": {}, "6379/tcp": {}}},
            "HostConfig": {"PortBindings": {"8080/tcp": [{"HostPort": "1"}]}},
            "Image": "sha256:running-image",
        }
        return True, doc

    return _Patched([
        patch.object(manifest_runtime, "_docker_inspect", side_effect=inspect),
        patch.object(manifest_inspect, "_image_matches_digest", return_value=image_ok),
    ])


STACK = """
version: "1"
name: shop
services:
  db:
    template: redis
  api:
    image: shop/api:v1
    port: 8080
    depends_on: [db]
  web:
    image: shop/web:v1
    port: 8080
    depends_on: [api]
"""


class StackStatusTests(unittest.TestCase):
    def _c(self, state, required=True, running=None, retained=False):
        return {"component": "x", "state": state, "required": required, "running": running, "retained": retained}

    def test_status_rules(self):
        s = M.compute_stack_status
        self.assertEqual(s([self._c("in_sync"), self._c("in_sync")]), "ACTIVE")
        self.assertEqual(s([self._c("in_sync")], apply_complete=False), "FAILED")
        self.assertEqual(s([self._c("in_sync"), self._c("missing")]), "FAILED")
        self.assertEqual(s([self._c("in_sync"), self._c("missing", required=False)]), "DEGRADED")
        self.assertEqual(s([self._c("in_sync"), self._c("unhealthy", running=True)]), "DEGRADED")
        self.assertEqual(s([self._c("in_sync"), self._c("unhealthy", running=False)]), "FAILED")
        self.assertEqual(s([self._c("in_sync"), self._c("drifted")]), "DEGRADED")
        self.assertEqual(s([self._c("in_sync"), self._c("unknown")]), "UNKNOWN")
        self.assertEqual(s([self._c("in_sync"), self._c("pending")]), "FAILED")
        # retained (undeclared, preserved) data services never affect stack status
        self.assertEqual(s([self._c("in_sync"), self._c("missing", retained=True)]), "ACTIVE")

    def test_parse_rejects_non_boolean_required_and_plan_marks_data_bearing(self):
        with self.assertRaisesRegex(ValueError, "required"):
            M.parse_manifest("version: '1'\nname: a\nservices:\n  w:\n    image: x\n    required: maybe\n")
        plan = M.plan_manifest(M.parse_manifest(STACK))
        self.assertEqual(plan["data_bearing"], ["db"])
        self.assertNotIn("required", plan["actions"][0])
        opt = M.plan_manifest(M.parse_manifest(STACK.replace("    image: shop/web:v1\n", "    image: shop/web:v1\n    required: false\n")))
        self.assertFalse([a for a in opt["actions"] if a["service"] == "web"][0]["required"])


class ManifestDriftTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.org = Database.create_organization(f"drift-{uuid.uuid4().hex[:6]}")["org_id"]
        self.rt = FakeRuntime()

    def _deploy(self, raw, **kw):
        with _Patched(self.rt.patches()):
            return M.reconcile_manifest(self.org, M.parse_manifest(raw), **kw)

    def _row(self, name="shop"):
        rows = _rows("SELECT * FROM manifest_deployments WHERE org_id = ? AND name = ?", (self.org, name))
        return rows[0] if rows else None

    def test_drift_reports_each_component_and_stack_is_not_active_when_containers_are_gone(self):
        res = self._deploy(STACK)
        self.assertEqual(res["status"], "ACTIVE")  # all three verified at apply time
        with _fake_containers():
            report = M.manifest_drift(self.org, "shop")
        self.assertEqual(report["status"], "ACTIVE")
        self.assertEqual({c["state"] for c in report["components"]}, {"in_sync"})
        db = [c for c in report["components"] if c["component"] == "db"][0]
        self.assertTrue(db["data_bearing"])
        self.assertTrue(db["volume_present"])

        with _no_containers():
            report = M.manifest_drift(self.org, "shop")
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual(report["summary"], {"missing": 3})
        self.assertEqual(report["manual_action_required"], ["db"])  # data-bearing: never auto-fixed
        api = [c for c in report["components"] if c["component"] == "api"][0]
        self.assertTrue(api["repairable"])
        self.assertEqual(api["diffs"][0]["field"], "container")

        with _fake_containers(image_ok=False):
            report = M.manifest_drift(self.org, "shop")
        self.assertEqual(report["status"], "DEGRADED")
        api = [c for c in report["components"] if c["component"] == "api"][0]
        self.assertEqual(api["state"], "drifted")
        self.assertEqual(api["diffs"][0]["field"], "image_digest")

        with _fake_containers(running=False):
            report = M.manifest_drift(self.org, "shop")
        self.assertEqual(report["status"], "FAILED")
        self.assertEqual({c["state"] for c in report["components"]}, {"unhealthy"})

        # A docker-unreachable host must not claim ACTIVE either.
        with patch.object(manifest_runtime, "_docker_inspect", return_value=(False, None)):
            self.assertEqual(M.manifest_drift(self.org, "shop")["status"], "UNKNOWN")

        # Out-of-band redeploy of api is detected as config drift.
        api_id = res["services"]["api"]["app_id"]
        with _Patched(self.rt.patches()):
            HostingPlatform.deploy_app(api_id, self.org, "manual", "shop/api:hotfix")
        with _fake_containers():
            report = M.manifest_drift(self.org, "shop")
        api = [c for c in report["components"] if c["component"] == "api"][0]
        self.assertEqual(api["state"], "drifted")
        self.assertEqual({d["field"] for d in api["diffs"]}, {"deployment_id", "image"})

    def test_noop_redeploy_persists_live_status_instead_of_claiming_active(self):
        self._deploy(STACK)
        with _no_containers():
            res = self._deploy(STACK)
        self.assertTrue(res["idempotent_noop"])
        self.assertEqual(res["status"], "FAILED")
        self.assertEqual(self._row()["status"], "FAILED")
        self.assertEqual(len(self.rt.deploy_calls), 2)  # nothing redeployed without --repair
        with _fake_containers():
            res = self._deploy(STACK)
        self.assertTrue(res["idempotent_noop"])
        self.assertEqual(self._row()["status"], "ACTIVE")

    def test_inference_drift_checks_the_declared_model_is_served(self):
        from control_plane.agent_platform import InferenceEngineAdapter

        raw = "version: '1'\nname: llm\nservices:\n  llm:\n    engine: ollama\n    model: qwen2.5:0.5b\n"
        with (
            patch.object(InferenceEngineAdapter, "probe_engines", return_value={"ollama": {"installed": True, "endpoint": "http://127.0.0.1:1/v1"}}),
            patch.object(InferenceEngineAdapter, "check_server_health", return_value=True),
        ):
            M.reconcile_manifest(self.org, M.parse_manifest(raw))
            with patch.object(manifest_inspect, "_served_models", return_value=["qwen2.5:0.5b"]):
                self.assertEqual(M.manifest_drift(self.org, "llm")["status"], "ACTIVE")
            with patch.object(manifest_inspect, "_served_models", return_value=["llama3:latest"]):
                rep = M.manifest_drift(self.org, "llm")
                self.assertEqual(rep["status"], "DEGRADED")
                self.assertEqual(rep["components"][0]["diffs"][0]["field"], "model")
                self.assertFalse(rep["components"][0]["repairable"])
            with patch.object(manifest_inspect, "_served_models", return_value=None):
                rep = M.manifest_drift(self.org, "llm")
                self.assertEqual(rep["status"], "ACTIVE")
                self.assertIsNone(rep["components"][0]["model_verified"])
        with patch.object(InferenceEngineAdapter, "check_server_health", return_value=False):
            rep = M.manifest_drift(self.org, "llm")
            self.assertEqual(rep["status"], "FAILED")
            self.assertEqual(rep["components"][0]["state"], "unhealthy")

    def test_partial_failure_is_recorded_and_rerun_resumes_without_duplicates(self):
        self.rt.fail_images.add("shop/web:v1")
        with self.assertRaises(M.ManifestApplyError) as ctx:
            self._deploy(STACK)
        report = ctx.exception.report
        self.assertEqual(report["failed_component"], "web")
        self.assertEqual(report["applied"], ["db", "api"])
        self.assertTrue(report["recorded"])
        row = self._row()
        self.assertEqual(row["status"], "FAILED")
        services = json.loads(row["services_json"])
        self.assertEqual(services["web"]["apply_state"], "failed")
        self.assertTrue(services["web"]["app_id"])
        with _fake_containers():
            drift = M.manifest_drift(self.org, "shop")
        self.assertEqual(drift["status"], "FAILED")
        self.assertFalse(drift["apply_complete"])
        self.assertEqual([c["state"] for c in drift["components"]], ["in_sync", "in_sync", "failed"])

        self.rt.fail_images.clear()
        res = self._deploy(STACK)
        self.assertTrue(res["resumed"])
        self.assertEqual(res["applied"], ["web"])
        self.assertEqual(res["status"], "FAILED")  # db/api re-checked live: no real containers here
        self.assertEqual(len(self.rt.provision_calls), 1)  # db provisioned exactly once
        self.assertEqual([c[1] for c in self.rt.deploy_calls], ["shop/api:v1", "shop/web:v1", "shop/web:v1"])
        apps = _rows("SELECT name FROM hosted_apps WHERE org_id = ?", (self.org,))
        self.assertEqual(sorted(a["name"] for a in apps), ["api", "web"])  # failed app reused, not duplicated
        self.assertEqual(len(_rows("SELECT project_id FROM projects WHERE org_id = ?", (self.org,))), 1)
        self.assertEqual(_rows("SELECT COUNT(*) AS n FROM manifest_revisions WHERE org_id = ?", (self.org,))[0]["n"], 0)

    def test_failed_first_apply_reuses_its_project(self):
        self.rt.fail_templates.add("redis")
        with self.assertRaisesRegex(M.ManifestApplyError, "provisioning failed"):
            self._deploy(STACK)
        self.assertIsNone(self._row())  # nothing was applied: nothing to resume
        svc = _rows("SELECT status FROM managed_services WHERE org_id = ?", (self.org,))
        self.assertEqual([s["status"] for s in svc], ["FAILED"])
        self.rt.fail_templates.clear()
        self._deploy(STACK)
        self.assertEqual(len(_rows("SELECT project_id FROM projects WHERE org_id = ?", (self.org,))), 1)

    def test_rollback_on_failure_compensates_and_preserves_new_databases(self):
        self._deploy(STACK)
        v1_hash = self._row()["spec_hash"]
        v1_api = json.loads(self._row()["services_json"])["api"]
        v2 = STACK.replace("shop/api:v1", "shop/api:v2").replace("shop/web:v1", "shop/web:v2") + "  cache:\n    template: postgres\n  extra:\n    template: open-webui\n"
        self.rt.fail_images.add("shop/web:v2")
        with self.assertRaises(M.ManifestApplyError) as ctx:
            self._deploy(v2, rollback_on_failure=True)
        report = ctx.exception.report
        self.assertTrue(report["rolled_back"])
        self.assertEqual(report["status"], "ROLLED_BACK")
        actions = {c["service"]: c["action"] for c in report["rollback"]["compensated"]}
        self.assertEqual(actions, {"api": "rolled_back", "extra": "removed", "cache": "retained"})
        self.assertEqual(self.rt.rollback_calls, [(v1_api["app_id"], v1_api["deployment_id"])])
        row = self._row()
        self.assertEqual(row["status"], "ROLLED_BACK")
        self.assertEqual(row["spec_hash"], v1_hash)
        services = json.loads(row["services_json"])
        self.assertTrue(services["cache"]["retained"])  # new postgres preserved, reported, tracked
        self.assertNotIn("extra", services)
        self.assertNotIn("v2", services["api"]["image"])
        statuses = {r["template_type"]: r["status"] for r in _rows("SELECT template_type, status FROM managed_services WHERE org_id = ?", (self.org,))}
        self.assertEqual(statuses, {"redis": "RUNNING", "postgres": "RUNNING", "open-webui": "REMOVED"})
        # next deploy re-adopts the retained database instead of provisioning a second one
        self.rt.fail_images.clear()
        res = self._deploy(v2)
        self.assertEqual(res["services"]["cache"]["service_id"], services["cache"]["service_id"])
        self.assertNotIn("retained", res["services"]["cache"])

    def test_removing_a_database_from_the_manifest_retains_it(self):
        self._deploy(STACK)
        db = json.loads(self._row()["services_json"])["db"]
        res = self._deploy(STACK.replace("  db:\n    template: redis\n", "").replace("    depends_on: [db]\n", ""))
        self.assertIn("db", res["retained_services"])
        self.assertNotIn("db", res["services"])
        self.assertEqual(res["removed_services"], [])
        self.assertEqual(_rows("SELECT status FROM managed_services WHERE service_id = ?", (db["service_id"],))[0]["status"], "RUNNING")
        with _fake_containers():
            drift = M.manifest_drift(self.org, "shop")
        self.assertEqual([c["component"] for c in drift["retained_services"]], ["db"])
        self.assertEqual(drift["status"], "ACTIVE")
        # an explicit rollback also never deletes it
        with _Patched(self.rt.patches()):
            rb = M.rollback_manifest(self.org, "shop")
        self.assertIn("db", rb["services"])

    def test_repair_fixes_stateless_components_only(self):
        self._deploy(STACK)
        before = json.loads(self._row()["services_json"])
        with _no_containers():
            res = self._deploy(STACK, repair=True)
        self.assertFalse(res["idempotent_noop"])
        self.assertEqual(res["repair"]["repaired"], ["api", "web"])
        self.assertEqual([m["component"] for m in res["repair"]["manual_actions"]], ["db"])
        self.assertTrue(res["repair"]["manual_actions"][0]["data_bearing"])
        self.assertEqual(len(self.rt.provision_calls), 1)  # database not re-provisioned
        self.assertEqual(res["services"]["db"]["service_id"], before["db"]["service_id"])
        self.assertEqual(res["services"]["api"]["app_id"], before["api"]["app_id"])  # same app, new deployment
        self.assertNotEqual(res["services"]["api"]["deployment_id"], before["api"]["deployment_id"])
        self.assertEqual(_rows("SELECT COUNT(*) AS n FROM manifest_revisions WHERE org_id = ?", (self.org,))[0]["n"], 0)
        with _fake_containers():
            res = self._deploy(STACK, repair=True)
        self.assertTrue(res["idempotent_noop"])
        self.assertEqual(res["repair"], {"repaired": [], "manual_actions": []})
        self.assertEqual(res["status"], "ACTIVE")

    def test_step_slower_than_the_lease_keeps_it(self):
        real = M.stack_network

        def network(*args, **kwargs):
            time.sleep(6)
            return real(*args, **kwargs)

        with patch.object(M, "LEASE_TTL_S", 4.0), patch.object(M, "stack_network", side_effect=network):
            self.assertEqual(self._deploy(STACK)["status"], "ACTIVE")
        # Released for good: nothing takes it again after the deploy returned.
        time.sleep(1.2)
        self.assertEqual(_rows("SELECT COUNT(*) AS n FROM scheduler_leases WHERE lease_name LIKE 'manifest:%' AND holder_id != ''", ())[0]["n"], 0)

    def test_lost_fence_mid_apply_stops_side_effects_and_commits_nothing(self):
        from control_plane.ha_coordinator import HACoordinator

        tokens = iter([7, 7, 7, 8])  # acquire, fence(db), fence(api), then another holder takes over

        def lease(*_a, **_k):
            tok = next(tokens, 8)
            return {"is_leader": True, "fencing_token": tok}

        with patch.object(HACoordinator, "try_acquire_or_renew_lease", side_effect=lease):
            with self.assertRaises(M.ManifestFenceLost):
                self._deploy(STACK)
        self.assertIsNone(self._row())
        self.assertEqual(len(self.rt.deploy_calls), 0)

    def test_routes_and_cli(self):
        from fastapi import HTTPException

        from control_plane.routes.hosting import (
            ManifestApplyReq,
            ManifestDriftReq,
            apply_manifest_route,
            manifest_drift_from_yaml_route,
            manifest_drift_route,
        )
        member = {"org_id": self.org, "role": "member"}
        with self.assertRaises(HTTPException) as nf:
            asyncio.run(manifest_drift_route("shop", auth=member))
        self.assertEqual(nf.exception.status_code, 404)

        self.rt.fail_images.add("shop/web:v1")
        with _Patched(self.rt.patches()):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=STACK), auth=member))
        self.assertEqual(ctx.exception.status_code, 409)
        self.assertEqual(ctx.exception.detail["report"]["failed_component"], "web")
        self.rt.fail_images.clear()
        with _Patched(self.rt.patches()):
            asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=STACK), auth=member))

        with _fake_containers():
            rep = asyncio.run(manifest_drift_route("shop", auth=member))
            self.assertEqual(rep["status"], "ACTIVE")
            changed = asyncio.run(manifest_drift_from_yaml_route(ManifestDriftReq(yaml_content=STACK.replace("v1", "v9")), auth=member))
            self.assertTrue(changed["spec_changed"])
        with _no_containers():
            rep = asyncio.run(manifest_drift_route("shop", auth=member))

        from fereld import cli

        text = cli.format_drift_report(rep)
        self.assertIn("FAILED", text)
        self.assertIn("missing", text)
        self.assertIn("(manual)", text)
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "fereld.yaml"
            path.write_text(STACK)
            with patch.object(cli, "api_request", return_value=rep) as m_api, redirect_stdout(io.StringIO()):
                self.assertEqual(cli.manifest_drift_command(str(path)), 1)
                self.assertEqual(m_api.call_args[0][0], "/v1/hosting/manifests/drift")
                self.assertEqual(cli.manifest_drift_command("shop"), 1)
                self.assertEqual(m_api.call_args[0][0], "/v1/hosting/manifests/shop/drift")


class LiveDockerManifestDriftTests(IsolatedDatabaseTestCase):
    def test_live_docker_drift_repair_and_partial_failure(self):
        from control_plane.routes.hosting import ManifestApplyReq, apply_manifest_route, manifest_drift_route

        require_live = os.getenv("FERELD_REQUIRE_LIVE_DOCKER", "").strip() == "1"
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode != 0:
            if require_live:
                self.fail("Docker required when FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker not available")
        for image in ("python:3.10-slim", "redis:7-alpine"):
            if subprocess.run(["docker", "image", "inspect", image], capture_output=True, timeout=10).returncode != 0:
                if require_live:
                    self.fail(f"{image} base image required")
                self.skipTest(f"{image} not cached")

        tag = f"fereld-drift-test:{uuid.uuid4().hex[:8]}"
        bad = f"fereld-drift-test:{uuid.uuid4().hex[:8]}-bad"
        with tempfile.TemporaryDirectory() as bdir:
            (Path(bdir) / "Dockerfile").write_text("FROM python:3.10-slim\nRUN echo ok > /tmp/health\nWORKDIR /tmp\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n")
            subprocess.run(["docker", "build", "-t", tag, bdir], check=True, capture_output=True, timeout=120)
            (Path(bdir) / "Dockerfile").write_text("FROM python:3.10-slim\nWORKDIR /\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n")
            subprocess.run(["docker", "build", "-t", bad, bdir], check=True, capture_output=True, timeout=120)

        org = Database.create_organization("live-drift-org")["org_id"]
        member = {"org_id": org, "role": "member"}
        base = f"version: '1'\nname: live-drift\nservices:\n  cache:\n    template: redis\n  web:\n    port: 8080\n    image: {tag}\n"
        with_bad = base + f"  side:\n    port: 8080\n    image: {bad}\n"
        with_fixed = base + f"  side:\n    port: 8080\n    image: {tag}\n"

        def apply(raw, **kw):
            return asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=raw, **kw), auth=member))

        def drift():
            return asyncio.run(manifest_drift_route("live-drift", auth=member))

        def comp(rep, name):
            return [c for c in rep["components"] + rep["retained_services"] if c["component"] == name][0]

        def app_containers(app_id):
            out = subprocess.run(["docker", "ps", "-a", "--filter", f"name=fereld-app-{app_id}-", "--format", "{{.Names}}"],
                                 capture_output=True, text=True).stdout
            return [n for n in out.split() if n]

        cache_sid = None
        app_ids = []
        try:
            with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker", "no_proxy": "127.0.0.1,localhost"}):
                r1 = apply(base)
                self.assertEqual(r1["status"], "ACTIVE")
                cache_sid = r1["services"]["cache"]["service_id"]
                web_id = r1["services"]["web"]["app_id"]
                app_ids.append(web_id)
                rep = drift()
                self.assertEqual(rep["status"], "ACTIVE", json.dumps(rep, indent=1))
                self.assertTrue(comp(rep, "cache")["volume_present"])

                # 1. stateless container deleted out-of-band -> missing / FAILED -> repair recreates it
                for name in app_containers(web_id):
                    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
                rep = drift()
                self.assertEqual(comp(rep, "web")["state"], "missing")
                self.assertEqual(rep["status"], "FAILED")
                fixed = apply(base, repair=True)
                self.assertEqual(fixed["repair"]["repaired"], ["web"])
                self.assertEqual(drift()["status"], "ACTIVE")
                self.assertEqual(len(app_containers(web_id)), 1)

                # 2. database stopped -> FAILED; repair reports it and leaves it alone
                subprocess.run(["docker", "stop", f"fereld-svc-{cache_sid}"], capture_output=True, timeout=30)
                rep = drift()
                self.assertEqual(comp(rep, "cache")["state"], "unhealthy")
                self.assertEqual(rep["status"], "FAILED")
                res = apply(base, repair=True)
                self.assertEqual([m["component"] for m in res["repair"]["manual_actions"]], ["cache"])
                state = subprocess.run(["docker", "inspect", "-f", "{{.State.Running}}", f"fereld-svc-{cache_sid}"],
                                       capture_output=True, text=True).stdout.strip()
                self.assertEqual(state, "false")
                subprocess.run(["docker", "start", f"fereld-svc-{cache_sid}"], capture_output=True, timeout=30)

                # 3. partial failure: unhealthy new component recorded; fixed re-run resumes without duplicates
                from fastapi import HTTPException
                with self.assertRaises(HTTPException) as ctx:
                    apply(with_bad)
                report = ctx.exception.detail["report"]
                self.assertEqual(report["failed_component"], "side")
                self.assertEqual(drift()["status"], "FAILED")
                r3 = apply(with_fixed)
                self.assertTrue(r3["resumed"])
                self.assertEqual(r3["applied"], ["side"])
                app_ids.append(r3["services"]["side"]["app_id"])
                self.assertEqual(len(app_containers(web_id)), 1)
                self.assertEqual(len(app_containers(r3["services"]["side"]["app_id"])), 1)
                self.assertEqual(drift()["status"], "ACTIVE")

                # 4. dropping the database from the manifest keeps the container and volume
                r4 = apply(f"version: '1'\nname: live-drift\nservices:\n  web:\n    port: 8080\n    image: {tag}\n")
                self.assertIn("cache", r4["retained_services"])
                self.assertEqual(subprocess.run(["docker", "inspect", f"fereld-svc-{cache_sid}"], capture_output=True).returncode, 0)
                self.assertEqual(subprocess.run(["docker", "volume", "inspect", f"fereld-svc-{cache_sid}-data"], capture_output=True).returncode, 0)
                self.assertEqual(app_containers(app_ids[1]), [])  # stateless 'side' removed
        finally:
            for app_id in app_ids:
                for name in app_containers(app_id):
                    subprocess.run(["docker", "rm", "-f", name], capture_output=True)
            if cache_sid:
                subprocess.run(["docker", "rm", "-f", f"fereld-svc-{cache_sid}"], capture_output=True)
                subprocess.run(["docker", "volume", "rm", "-f", f"fereld-svc-{cache_sid}-data"], capture_output=True)
            subprocess.run(["docker", "rmi", "-f", tag, bad], capture_output=True)
            subprocess.run(["docker", "network", "rm", M.stack_network_name(org, "live-drift")], capture_output=True)
            HostingPlatform.remove_network_if_empty(HostingPlatform.org_network_name(org))


if __name__ == "__main__":
    unittest.main()
