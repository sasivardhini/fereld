"""Stack networks, `${services.<name>.uri}` references, the managed-service connection API/CLI, managed-service
readiness and image pulls. Unit level: Docker is mocked (the live path is tests/test_compose_import_live.py)."""
import asyncio
import io
import json
import os
import sys
import unittest
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402

from control_plane import manifest as M  # noqa: E402
from control_plane import manifest_inspect, manifest_runtime  # noqa: E402
from control_plane.database import Database  # noqa: E402
from control_plane.hosting import HostingPlatform  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402
from tests.test_manifest_drift import FakeRuntime, _Patched, _rows  # noqa: E402

STACK = """
version: "1"
name: shop
services:
  db:
    template: postgres
  cache:
    template: redis
  web:
    image: shop/web:v1
    env:
      MODE: prod
      DATABASE_URL: ${services.db.uri}
      REDIS_URL: "${services.cache.uri}"
"""


def _proc(rc=0, out="", err=""):
    return MagicMock(returncode=rc, stdout=out, stderr=err)


class ServiceUriReferenceParsingTests(unittest.TestCase):
    def test_references_are_split_from_env_and_ordered_as_dependencies(self):
        plan = M.plan_manifest(M.parse_manifest(STACK))
        web = [a for a in plan["actions"] if a["service"] == "web"][0]
        self.assertEqual(web["config"]["env"], {"MODE": "prod"})
        self.assertEqual(web["config"]["service_uris"], {"DATABASE_URL": "db", "REDIS_URL": "cache"})
        self.assertEqual(plan["order"][-1], "web")

    def test_invalid_references_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "must be the whole value"):
            M.parse_manifest(STACK.replace("${services.db.uri}", "x${services.db.uri}"))
        with self.assertRaisesRegex(ValueError, "'nope' is not a managed"):
            M.parse_manifest(STACK.replace("services.db.uri", "services.nope.uri"))
        with self.assertRaisesRegex(ValueError, "'web' is not a managed"):
            M.parse_manifest(STACK + "  api:\n    image: x\n    env: {U: '${services.web.uri}'}\n")

    def test_network_names_are_scoped_per_org_and_stack(self):
        a, b = M.stack_network_name("org-a", "shop"), M.stack_network_name("org-b", "shop")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("fereld-net-") and a.endswith("-shop"))
        self.assertEqual(M.stack_network_name("org-a", "shop"), a)

    def test_docker_run_flags_join_the_network_with_aliases(self):
        args = HostingPlatform._run_option_args({"network": {"name": "fereld-net-x", "aliases": ["db"]}})
        self.assertEqual(args, ["--network", "fereld-net-x", "--network-alias", "db"])


class StackNetworkReconcileTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.org = Database.create_organization(f"net-{uuid.uuid4().hex[:6]}")["org_id"]
        self.rt = FakeRuntime()
        self.calls = {"deploy": [], "provision": []}
        deploy, provision = self.rt.deploy_app, self.rt.provision

        def capture_deploy(app_id, org_id, sha, image, **kw):
            self.calls["deploy"].append(kw.get("run_options"))
            return deploy(app_id, org_id, sha, image, **kw)

        def capture_provision(org_id, project_id, env_id, template, name, **kw):
            self.calls["provision"].append((name, kw.get("network")))
            return provision(org_id, project_id, env_id, template, name, **kw)

        self.rt.deploy_app, self.rt.provision = capture_deploy, capture_provision

    def _deploy(self, raw):
        with _Patched(self.rt.patches()), patch.object(manifest_runtime, "_docker_cmd", return_value=None):
            return M.reconcile_manifest(self.org, M.parse_manifest(raw))

    def test_every_component_joins_the_stack_network_and_uris_are_resolved(self):
        res = self._deploy(STACK)
        net = M.stack_network_name(self.org, "shop")
        self.assertEqual({n: (v["name"], v["aliases"]) for n, v in self.calls["provision"]},
                         {"db": (net, ["db"]), "cache": (net, ["cache"])})
        opts = self.calls["deploy"][-1]
        self.assertEqual((opts["network"]["name"], opts["network"]["aliases"]), (net, ["web"]))
        db_uri = M.managed_service_connection(self.org, "shop", "db")["uri"]
        self.assertTrue(db_uri.startswith("postgresql://fereld:") and db_uri.endswith("@db:5432/db"))
        self.assertEqual(opts["env"]["DATABASE_URL"], db_uri)
        self.assertRegex(opts["env"]["REDIS_URL"], r"^redis://default:[^@]+@cache:6379/0$")
        password = db_uri.split(":")[2].split("@")[0]
        stored = json.dumps(_rows("SELECT * FROM manifest_deployments WHERE org_id = ?", (self.org,)))
        self.assertNotIn(password, stored)
        self.assertNotIn(password, json.dumps(res))

    def test_plain_apps_without_config_also_join_the_network(self):
        self._deploy("version: '1'\nname: plain\nservices:\n  w:\n    image: a/b:1\n")
        self.assertEqual(self.calls["deploy"][-1]["network"]["aliases"], ["w"])

    def test_drift_reports_network_membership(self):
        self._deploy(STACK)
        net = M.stack_network_name(self.org, "shop")
        db_uri = M.managed_service_connection(self.org, "shop", "db")["uri"]

        def inspect(object_type, name):
            if object_type == "volume":
                return True, {"Name": name}
            nets = {net: {"Aliases": ["db" if "svc" in name else "web"]}} if "detached" not in self.mode else {"bridge": {}}
            if self.mode == "wrong-uri" and "app" in name:
                env = ["MODE=prod", "DATABASE_URL=postgresql://old@db/db", "REDIS_URL=" + M.managed_service_connection(self.org, "shop", "cache")["uri"]]
            else:
                env = ["MODE=prod", "DATABASE_URL=" + db_uri, "REDIS_URL=" + M.managed_service_connection(self.org, "shop", "cache")["uri"]]
            return True, {
                "Name": "/" + name, "Image": "sha256:x",
                "State": {"Running": True, "Status": "running", "Health": {"Status": "healthy"}},
                "Config": {"Image": "postgres:17-alpine" if "svc" in name else "shop/web:v1", "Env": env,
                           "ExposedPorts": {"8080/tcp": {}}},
                "HostConfig": {"PortBindings": {"8080/tcp": []}},
                "NetworkSettings": {"Networks": nets},
            }

        def drift(mode):
            self.mode = mode
            with patch.object(manifest_runtime, "_docker_inspect", side_effect=inspect), patch.object(manifest_inspect, "_image_matches_digest", return_value=True), \
                    patch.object(manifest_runtime, "_docker_cmd", return_value=None):
                return M.manifest_drift(self.org, "shop")

        rep = drift("ok")
        web = [c for c in rep["components"] if c["component"] == "web"][0]
        self.assertEqual(web["diffs"], [])
        rep = drift("detached")
        diffs = {c["component"]: [d["field"] for d in c["diffs"]] for c in rep["components"]}
        self.assertIn("network", diffs["web"])
        self.assertIn("network", diffs["db"])
        rep = drift("wrong-uri")
        web = [c for c in rep["components"] if c["component"] == "web"][0]
        self.assertEqual([d["field"] for d in web["diffs"]], ["service_uri.db.DATABASE_URL"])
        self.assertNotIn(db_uri, json.dumps(rep))

    def test_reconcile_reattaches_recorded_containers_missing_from_the_network(self):
        self._deploy(STACK)
        net = M.stack_network_name(self.org, "shop")
        detached = {"NetworkSettings": {"Networks": {"bridge": {}}}}
        with _Patched(self.rt.patches()), \
                patch.object(manifest_runtime, "_docker_inspect", return_value=(True, detached)), \
                patch.object(manifest_inspect, "_image_matches_digest", return_value=True), patch.object(manifest_runtime, "_docker_cmd", return_value=None), \
                patch.object(HostingPlatform, "ensure_network") as ensure, patch.object(HostingPlatform, "connect_network") as connect:
            M.reconcile_manifest(self.org, M.parse_manifest(STACK))
        ensure.assert_called_with(net, {"fereld.org": self.org, "fereld.manifest": "shop"})
        self.assertEqual(sorted(c.args[2][0] for c in connect.call_args_list), ["cache", "db", "web"])
        self.assertTrue(all(c.args[1] == net for c in connect.call_args_list))


class ConnectionApiTests(IsolatedDatabaseTestCase):
    def test_route_returns_uris_and_audits_without_the_password(self):
        from control_plane.routes.hosting import managed_service_connection_route

        org = Database.create_organization("conn-org")["org_id"]
        rt = FakeRuntime()
        with _Patched(rt.patches()), patch.object(manifest_runtime, "_docker_cmd", return_value=None):
            M.reconcile_manifest(org, M.parse_manifest(STACK))
        member = {"org_id": org, "role": "member", "key_id": "k1"}
        with patch.object(manifest_runtime, "_docker_cmd", return_value=_proc(0, "127.0.0.1:55001\n")):
            res = asyncio.run(managed_service_connection_route("shop", "db", auth=member))
        self.assertTrue(res["uri"].endswith("@db:5432/db"))
        self.assertTrue(res["host_uri"].endswith("@127.0.0.1:55001/db"))
        self.assertEqual((res["username"], res["database"], res["template"]), ("fereld", "db", "postgres"))
        password = res["uri"].split(":")[2].split("@")[0]
        logs = _rows("SELECT * FROM audit_logs WHERE org_id = ? AND action = 'MANAGED_SERVICE_CONNECTION_READ'", (org,))
        self.assertEqual([(r["actor_id"], r["status"]) for r in logs], [("k1", "ALLOWED")])
        self.assertNotIn(password, json.dumps(logs))

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(managed_service_connection_route("shop", "web", auth=member))
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(HTTPException) as ctx:  # other orgs cannot read it
            asyncio.run(managed_service_connection_route("shop", "db", auth={"org_id": "other", "role": "member"}))
        self.assertEqual(ctx.exception.status_code, 404)
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(managed_service_connection_route("shop", "db", auth={**member, "is_agent": True}))
        self.assertEqual(ctx.exception.status_code, 403)

    def test_cli_service_uri(self):
        from fereld import cli

        payload = {"uri": "postgresql://fereld:pw@db:5432/db", "host_uri": "postgresql://fereld:pw@127.0.0.1:1/db"}
        for argv, want in ((["service", "uri", "shop", "db"], payload["uri"]),
                           (["service", "uri", "shop", "db", "--host"], payload["host_uri"])):
            buf = io.StringIO()
            with patch.object(cli, "api_request", return_value=payload) as api, patch.object(sys, "argv", ["fereld", *argv]), \
                    redirect_stdout(buf):
                cli.main()
            api.assert_called_once_with("/v1/hosting/manifests/shop/services/db/connection")
            self.assertEqual(buf.getvalue().strip(), want)


class ReadinessAndPullTests(unittest.TestCase):
    def setUp(self):
        which = patch("control_plane.hosting_containers.shutil.which", return_value="/usr/bin/docker")
        which.start()
        self.addCleanup(which.stop)

    def test_exited_container_is_not_ready(self):
        with patch("control_plane.hosting_containers.subprocess.run", return_value=_proc(0, "false \n")):
            self.assertFalse(HostingPlatform._managed_service_ready("c", "postgres", 5432, timeout=5))

    def test_protocol_probe_must_answer_before_ready(self):
        seq = [_proc(0, "true \n"), _proc(2, "", "no response"),  # still initialising
               _proc(0, "true \n"), _proc(0, "1\n")]
        with patch("control_plane.hosting_containers.subprocess.run", side_effect=seq) as run, patch("control_plane.hosting_containers.time.sleep"):
            self.assertTrue(HostingPlatform._managed_service_ready("c", "postgres", 5432, timeout=30))
        probe = run.call_args_list[1].args[0]
        self.assertEqual(probe[:4], ["/usr/bin/docker", "exec", "c", "sh"])
        self.assertIn('PGPASSWORD="$POSTGRES_PASSWORD"', probe[-1])  # the password is read inside the container

    def test_unhealthy_docker_health_is_not_ready(self):
        with patch("control_plane.hosting_containers.subprocess.run", return_value=_proc(0, "true unhealthy\n")):
            self.assertFalse(HostingPlatform._managed_service_ready("c", "qdrant", 6333, timeout=5))

    def test_missing_image_is_pulled_and_pull_errors_are_clear(self):
        with patch("control_plane.hosting_containers.subprocess.run", side_effect=[_proc(1, "", "No such image"), _proc(0, "pulled")]) as run:
            HostingPlatform.ensure_image("redis:7-alpine")
        self.assertEqual(run.call_args_list[1].args[0], ["/usr/bin/docker", "pull", "redis:7-alpine"])
        with patch("control_plane.hosting_containers.subprocess.run",
                   side_effect=[_proc(1, "", "No such image"), _proc(1, "", "Error response: pull access denied for nope\n")]):
            with self.assertRaisesRegex(RuntimeError, "could not be pulled: Error response: pull access denied"):
                HostingPlatform.ensure_image("nope:1")
        with patch("control_plane.hosting_containers.subprocess.run", return_value=_proc(0, "[]")) as run:
            HostingPlatform.ensure_image("present:1")
        self.assertEqual(run.call_count, 1)

    def test_app_deploy_digest_resolution_pulls_in_docker_mode_only(self):
        missing = [_proc(1, "", "No such image"), _proc(1, "", "No such image")]
        with patch("control_plane.hosting_containers.subprocess.run", side_effect=missing):
            with self.assertRaisesRegex(ValueError, "Cannot resolve real OCI digest"):
                HostingPlatform.resolve_oci_image_digest("app:1")
        seq = missing + [_proc(1, "", "No such image"), _proc(0, "ok"), _proc(0, "app@sha256:abc\n")]
        with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}), patch("control_plane.hosting_containers.subprocess.run", side_effect=seq):
            self.assertEqual(HostingPlatform.resolve_oci_image_digest("app:1"), "sha256:abc")

    def test_network_is_removed_only_when_empty(self):
        with patch("control_plane.hosting_containers.subprocess.run", return_value=_proc(0, "2\n")) as run:
            self.assertFalse(HostingPlatform.remove_network_if_empty("n"))
        self.assertEqual(run.call_count, 1)
        with patch("control_plane.hosting_containers.subprocess.run", side_effect=[_proc(0, "0\n"), _proc(0)]) as run:
            self.assertTrue(HostingPlatform.remove_network_if_empty("n"))
        self.assertEqual(run.call_args_list[1].args[0], ["/usr/bin/docker", "network", "rm", "n"])


class ProvisionReadinessTests(IsolatedDatabaseTestCase):
    def test_not_ready_service_fails_with_a_reason(self):
        with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}), \
                patch.object(HostingPlatform, "ensure_image"), \
                patch.object(HostingPlatform, "_run_docker_container", return_value={"ok": True, "host_port": 1}) as run, \
                patch.object(HostingPlatform, "_managed_service_ready", return_value=False):
            res = HostingPlatform.provision_managed_service("o", "p", "e", "mariadb", "db",
                                                            network={"name": "fereld-net-x", "aliases": ["db"]})
        self.assertEqual(res["status"], "FAILED")
        self.assertIn("did not become ready", res["error"])
        kwargs = run.call_args.kwargs
        self.assertEqual(kwargs["run_options"], {"network": {"name": "fereld-net-x", "aliases": ["db"]}})
        self.assertEqual(kwargs["env_vars"]["MARIADB_USER"], "fereld")


if __name__ == "__main__":
    unittest.main()
