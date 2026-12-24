"""Per-service runtime config in fereld.yaml (env, secrets, volumes, command, healthcheck, limits...).

Real reconciler + real DB layer; `test_live_docker_*` runs against real Docker (skips when unavailable
unless FERELD_REQUIRE_LIVE_DOCKER=1).
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane import manifest as M  # noqa: E402
from control_plane import manifest_inspect, manifest_runtime  # noqa: E402
from control_plane.database import Database  # noqa: E402
from control_plane.hosting import HostingPlatform  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402
from tests.test_manifest_drift import FakeRuntime, _Patched, _rows  # noqa: E402

CONFIGURED = """
version: "1"
name: cfg
services:
  api:
    image: shop/api:v1
    port: 8080
    env: {MODE: prod, WORKERS: 4, DEBUG: false}
    secrets: [{name: api-creds, keys: [API_TOKEN]}]
    volumes: [{volume: uploads, target: /data}, {volume: cache, target: /cache, read_only: true}]
    entrypoint: [python, -u]
    command: -m http.server 8080
    working_dir: /srv
    user: "1000:1000"
    healthcheck: {test: [CMD, python, -c, "print(1)"], interval: 2s, timeout: 1, retries: 4, start_period: 5s}
    cpu: 0.5
    memory: 256m
"""


class ServiceConfigParsingTests(unittest.TestCase):
    def _err(self, body):
        with self.assertRaises(ValueError) as ctx:
            M.parse_manifest("version: '1'\nname: x\nservices:\n  w:\n    image: a\n" + body)
        return str(ctx.exception)

    def test_wrong_types_have_clear_errors(self):
        self.assertIn("env must be a mapping", self._err("    env: [A=1]\n"))
        self.assertIn("not a valid environment variable name", self._err("    env: {'1BAD': x}\n"))
        self.assertIn("require a 'name'", self._err("    secrets: [{keys: [A]}]\n"))
        self.assertIn("keys must be a non-empty list", self._err("    secrets: [{name: s, keys: A}]\n"))
        self.assertIn("no host-path allowlist", self._err("    volumes: [{bind: /etc, target: /x}]\n"))
        self.assertIn("absolute container path", self._err("    volumes: [{volume: v, target: data}]\n"))
        self.assertIn("volume name", self._err("    volumes: [{volume: '../x', target: /d}]\n"))
        self.assertIn("read_only must be a boolean", self._err("    volumes: [{volume: v, target: /d, read_only: 'yes'}]\n"))
        self.assertIn("command must be a string or a non-empty list", self._err("    command: {a: 1}\n"))
        self.assertIn("working_dir must be an absolute", self._err("    working_dir: srv\n"))
        self.assertIn("user must look like", self._err("    user: 'a b'\n"))
        self.assertIn("healthcheck must be a mapping with a 'test'", self._err("    healthcheck: {interval: 1s}\n"))
        self.assertIn("is not a duration", self._err("    healthcheck: {test: 'true', interval: soon}\n"))
        self.assertIn("retries must be a non-negative integer", self._err("    healthcheck: {test: 'true', retries: -1}\n"))
        self.assertIn("cpu must be a number", self._err("    cpu: lots\n"))
        self.assertIn("memory must be bytes", self._err("    memory: 1 gig\n"))
        self.assertIn("at least 6m", self._err("    memory: 1k\n"))
        self.assertIn("build must be", self._err("    build: [x]\n"))
        with self.assertRaisesRegex(ValueError, "only apply to image-based app/worker"):
            M.parse_manifest("version: '1'\nname: x\nservices:\n  db:\n    template: postgres\n    env: {A: b}\n")

    def test_plan_normalizes_config_and_leaves_plain_specs_unchanged(self):
        plan = M.plan_manifest(M.parse_manifest(CONFIGURED))
        cfg = plan["actions"][0]["config"]
        self.assertEqual(cfg["env"], {"DEBUG": "false", "MODE": "prod", "WORKERS": "4"})
        self.assertEqual(cfg["command"], ["-m", "http.server", "8080"])
        self.assertEqual(cfg["healthcheck"], {"test": ["CMD-SHELL", "python -c 'print(1)'"], "interval": "2s", "timeout": "1s", "retries": 4, "start_period": "5s"})
        self.assertEqual(cfg["secrets"], [{"name": "api-creds", "keys": ["API_TOKEN"]}])
        plain = M.plan_manifest(M.parse_manifest("version: '1'\nname: x\nservices:\n  w:\n    image: a\n"))
        self.assertNotIn("config", plain["actions"][0])

    def test_docker_args(self):
        opts = {
            "volumes": [{"source": "vol-a", "target": "/data", "read_only": True}],
            "entrypoint": "python", "working_dir": "/srv", "user": "1000",
            "healthcheck": {"cmd": "true", "interval": "2s", "retries": 3}, "cpus": 0.5, "memory": "256m",
            "labels": {"fereld.manifest": "cfg"},
        }
        args = HostingPlatform._run_option_args(opts)
        self.assertEqual(args, [
            "-v", "vol-a:/data:ro", "--entrypoint", "python", "-w", "/srv", "-u", "1000",
            "--health-cmd", "true", "--health-interval", "2s", "--health-retries", "3",
            "--cpus", "0.5", "--memory", "256m", "--label", "fereld.manifest=cfg",
        ])
        self.assertEqual(HostingPlatform._run_option_args({"healthcheck": {"disable": True}}), ["--no-healthcheck"])


class ServiceConfigReconcileTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.org = Database.create_organization(f"cfg-{uuid.uuid4().hex[:6]}")["org_id"]
        self.rt = FakeRuntime()
        self.run_options = []
        real = self.rt.deploy_app

        def capture(app_id, org_id, commit_sha, image_tag, **kw):
            self.run_options.append(kw.get("run_options"))
            return real(app_id, org_id, commit_sha, image_tag, **kw)

        self.rt.deploy_app = capture

    def _deploy(self, raw, **kw):
        with _Patched(self.rt.patches()):
            return M.reconcile_manifest(self.org, M.parse_manifest(raw), **kw)

    def test_config_is_applied_secrets_resolved_but_never_recorded(self):
        Database.save_secret("api-creds", {"API_TOKEN": "s3cr3t-value", "OTHER": "x"}, org_id=self.org)
        res = self._deploy(CONFIGURED)
        opts = self.run_options[-1]
        self.assertEqual(opts["env"]["API_TOKEN"], "s3cr3t-value")
        self.assertNotIn("OTHER", opts["env"])
        self.assertEqual(opts["env"]["MODE"], "prod")
        self.assertEqual(opts["entrypoint"], "python")
        self.assertEqual(opts["command"], ["-u", "-m", "http.server", "8080"])
        self.assertEqual(opts["volumes"][0]["source"], M.stack_volume_name(self.org, "cfg", "uploads"))
        self.assertTrue(opts["volumes"][0]["source"].startswith("fereld-mv-"))
        self.assertTrue(opts["volumes"][1]["read_only"])
        self.assertEqual(opts["healthcheck"]["cmd"], "python -c 'print(1)'")
        self.assertEqual((opts["cpus"], opts["memory"], opts["user"], opts["working_dir"]), (0.5, "256m", "1000:1000", "/srv"))
        self.assertEqual(res["services"]["api"]["config"]["secrets"], [{"name": "api-creds", "keys": ["API_TOKEN"]}])
        stored = json.dumps(_rows("SELECT * FROM manifest_deployments WHERE org_id = ?", (self.org,)))
        self.assertNotIn("s3cr3t-value", stored)
        self.assertNotIn("s3cr3t-value", json.dumps(res))

        # A config-only change redeploys; an identical spec does not.
        self._deploy(CONFIGURED)
        self.assertEqual(len(self.rt.deploy_calls), 1)
        self._deploy(CONFIGURED.replace("MODE: prod", "MODE: staging"))
        self.assertEqual(len(self.rt.deploy_calls), 2)
        self.assertEqual(self.run_options[-1]["env"]["MODE"], "staging")

    def test_missing_secret_fails_the_component_with_a_clear_error(self):
        with self.assertRaises(M.ManifestApplyError) as ctx:
            self._deploy(CONFIGURED)
        self.assertIn("secret 'api-creds' does not exist", str(ctx.exception))
        self.assertEqual(ctx.exception.report["failed_component"], "api")
        Database.save_secret("api-creds", {"NOPE": "1"}, org_id=self.org)
        with self.assertRaisesRegex(M.ManifestApplyError, r"has no key\(s\) \['API_TOKEN'\]"):
            self._deploy(CONFIGURED)
        Database.save_secret("api-creds", {"API_TOKEN": "t"}, org_id=self.org)
        self.assertTrue(self._deploy(CONFIGURED)["resumed"])

    def test_apps_with_volumes_are_data_bearing(self):
        Database.save_secret("api-creds", {"API_TOKEN": "t"}, org_id=self.org)
        self._deploy(CONFIGURED + "  web:\n    image: shop/web:v1\n")
        res = self._deploy("version: '1'\nname: cfg\nservices:\n  web:\n    image: shop/web:v1\n")
        self.assertIn("api", res["retained_services"])  # mounts named volumes: never removed implicitly
        with patch.object(manifest_runtime, "_docker_inspect", return_value=(True, None)), patch.object(manifest_runtime, "_find_app_containers", return_value=[]):
            res = self._deploy("version: '1'\nname: cfg\nservices:\n  web:\n    image: shop/web:v1\n", repair=True)
        self.assertEqual(res["repair"]["repaired"], ["web"])

    def test_build_without_image_keeps_a_clear_error_and_with_image_warns(self):
        with self.assertRaisesRegex(NotImplementedError, "build:` is not executed"):
            self._deploy("version: '1'\nname: b\nservices:\n  w:\n    build: {context: ., dockerfile: Dockerfile}\n")
        res = self._deploy("version: '1'\nname: b\nservices:\n  w:\n    image: shop/w:v1\n    build: {context: .}\n")
        self.assertIn("was not executed", res["warnings"][0])

    def test_drift_detects_config_mismatch(self):
        Database.save_secret("api-creds", {"API_TOKEN": "t1"}, org_id=self.org)
        self._deploy(CONFIGURED)
        vol = M.stack_volume_name(self.org, "cfg", "uploads")
        cache = M.stack_volume_name(self.org, "cfg", "cache")
        good = {
            "Name": "/x",
            "State": {"Running": True, "Status": "running", "Health": {"Status": "healthy"}},
            "Image": "sha256:img",
            "Config": {
                "Env": ["MODE=prod", "WORKERS=4", "DEBUG=false", "API_TOKEN=t1"],
                "Entrypoint": ["python"], "Cmd": ["-u", "-m", "http.server", "8080"],
                "WorkingDir": "/srv", "User": "1000:1000", "ExposedPorts": {"8080/tcp": {}},
                "Healthcheck": {"Test": ["CMD-SHELL", "python -c 'print(1)'"], "Interval": 2_000_000_000,
                                "Timeout": 1_000_000_000, "StartPeriod": 5_000_000_000, "Retries": 4},
            },
            "HostConfig": {"NanoCpus": 500_000_000, "Memory": 256 * 1024 * 1024, "PortBindings": {"8080/tcp": []}},
            "Mounts": [{"Type": "volume", "Name": vol, "Destination": "/data", "RW": True},
                       {"Type": "volume", "Name": cache, "Destination": "/cache", "RW": False}],
        }

        def drift_with(doc):
            with patch.object(manifest_runtime, "_docker_inspect", return_value=(True, doc)), patch.object(manifest_inspect, "_image_matches_digest", return_value=True):
                return M.manifest_drift(self.org, "cfg")

        rep = drift_with(good)
        self.assertEqual(rep["status"], "ACTIVE", json.dumps(rep["components"], indent=1))
        bad = json.loads(json.dumps(good))
        bad["Config"]["Env"] = ["MODE=dev", "WORKERS=4", "DEBUG=false", "API_TOKEN=old"]
        bad["Config"]["Cmd"] = ["-m", "other"]
        bad["Config"]["Healthcheck"]["Retries"] = 1
        bad["HostConfig"]["NanoCpus"] = 2_000_000_000
        bad["HostConfig"]["Memory"] = 0
        bad["Mounts"][1]["RW"] = True
        rep = drift_with(bad)
        self.assertEqual(rep["status"], "DEGRADED")
        api = rep["components"][0]
        self.assertEqual(api["state"], "drifted")
        fields = {d["field"] for d in api["diffs"]}
        self.assertEqual(fields, {"env.MODE", "secret.api-creds.API_TOKEN", "command", "healthcheck.retries", "cpu", "memory", "volume./cache"})
        secret_diff = [d for d in api["diffs"] if d["field"].startswith("secret.")][0]
        self.assertNotIn("old", json.dumps(secret_diff))
        self.assertNotIn("t1", json.dumps(secret_diff))
        self.assertTrue(api["data_bearing"])  # mounts volumes -> reported for manual action, not auto-repaired
        self.assertFalse(api["repairable"])


class LiveDockerServiceConfigTests(IsolatedDatabaseTestCase):
    def test_live_docker_service_config_applied_and_drift_detected(self):
        from control_plane.routes.hosting import ManifestApplyReq, apply_manifest_route, manifest_drift_route

        require_live = os.getenv("FERELD_REQUIRE_LIVE_DOCKER", "").strip() == "1"
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode != 0:
            if require_live:
                self.fail("Docker required when FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker not available")
        if subprocess.run(["docker", "image", "inspect", "python:3.10-slim"], capture_output=True, timeout=10).returncode != 0:
            if require_live:
                self.fail("python:3.10-slim base image required")
            self.skipTest("python:3.10-slim not cached")

        org = Database.create_organization("live-cfg-org")["org_id"]
        member = {"org_id": org, "role": "member"}
        Database.save_secret("live-creds", {"API_TOKEN": "live-secret"}, org_id=org)
        raw = """
version: "1"
name: live-cfg
services:
  api:
    image: python:3.10-slim
    port: 8080
    env: {MODE: prod}
    secrets: [{name: live-creds, keys: [API_TOKEN]}]
    volumes: [{volume: uploads, target: /data}]
    entrypoint: [python, -u]
    command: [-m, http.server, "8080"]
    working_dir: /srv
    user: "0"
    healthcheck:
      test: [CMD, python, -c, "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/')"]
      interval: 1s
      timeout: 2s
      retries: 5
      start_period: 30s
    cpu: 0.5
    memory: 128m
"""
        vol = M.stack_volume_name(org, "live-cfg", "uploads")
        app_id = None

        def containers():
            out = subprocess.run(["docker", "ps", "-a", "--filter", f"name=fereld-app-{app_id}-", "--format", "{{.Names}}"],
                                 capture_output=True, text=True).stdout
            return [n for n in out.split() if n]

        try:
            with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker", "no_proxy": "127.0.0.1,localhost"}):
                r1 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=raw), auth=member))
                app_id = r1["services"]["api"]["app_id"]
                self.assertEqual(r1["status"], "ACTIVE")
                name = containers()[0]
                doc = json.loads(subprocess.run(["docker", "inspect", name], capture_output=True, text=True).stdout)[0]
                self.assertIn("API_TOKEN=live-secret", doc["Config"]["Env"])
                self.assertIn("MODE=prod", doc["Config"]["Env"])
                self.assertEqual(doc["Config"]["WorkingDir"], "/srv")
                self.assertEqual(doc["HostConfig"]["NanoCpus"], 500_000_000)
                self.assertEqual(doc["HostConfig"]["Memory"], 128 * 1024 * 1024)
                self.assertEqual([m["Name"] for m in doc["Mounts"]], [vol])
                self.assertEqual(doc["State"]["Health"]["Status"], "healthy")
                rep = asyncio.run(manifest_drift_route("live-cfg", auth=member))
                self.assertEqual(rep["status"], "ACTIVE", json.dumps(rep, indent=1))
                stored = json.dumps(_rows("SELECT services_json FROM manifest_deployments WHERE org_id = ?", (org,)))
                self.assertNotIn("live-secret", stored)

                # write data into the named volume, then change config -> redeploy keeps the data
                subprocess.run(["docker", "exec", name, "sh", "-c", "echo keep > /data/f.txt"], check=True, capture_output=True)
                subprocess.run(["docker", "update", "--cpus", "1", name], check=True, capture_output=True)
                rep = asyncio.run(manifest_drift_route("live-cfg", auth=member))
                api = rep["components"][0]
                self.assertEqual(api["state"], "drifted")
                self.assertEqual([d["field"] for d in api["diffs"]], ["cpu"])
                self.assertEqual(rep["status"], "DEGRADED")

                r2 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=raw.replace("MODE: prod", "MODE: staging")), auth=member))
                self.assertEqual(r2["status"], "ACTIVE")
                self.assertEqual(len(containers()), 1)
                new_name = containers()[0]
                self.assertNotEqual(new_name, name)
                out = subprocess.run(["docker", "exec", new_name, "cat", "/data/f.txt"], capture_output=True, text=True).stdout
                self.assertEqual(out.strip(), "keep")
                self.assertEqual(asyncio.run(manifest_drift_route("live-cfg", auth=member))["status"], "ACTIVE")
        finally:
            if app_id:
                for n in containers():
                    subprocess.run(["docker", "rm", "-f", n], capture_output=True)
            subprocess.run(["docker", "volume", "rm", "-f", vol], capture_output=True)
            subprocess.run(["docker", "network", "rm", M.stack_network_name(org, "live-cfg")], capture_output=True)
            subprocess.run(["docker", "network", "rm", HostingPlatform.org_network_name(org)], capture_output=True)


if __name__ == "__main__":
    unittest.main()
