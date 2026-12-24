"""Stack teardown (`DELETE /v1/hosting/manifests/{stack}`, `fereld teardown`) and standalone managed services on the
org network (`GET /v1/hosting/services/{id}/connection`, `fereld service uri --id`). Docker is mocked here; the live
path is tests/test_stack_teardown_live.py."""
import asyncio
import io
import json
import os
import sys
import uuid
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT))

from fastapi import HTTPException  # noqa: E402

from control_plane import manifest as M  # noqa: E402
from control_plane import manifest_runtime  # noqa: E402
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
  llm:
    template: ollama
  files:
    image: shop/files:v1
    volumes: [{volume: uploads, target: /data}]
  web:
    image: shop/web:v1
    env:
      DATABASE_URL: ${services.db.uri}
"""


def _proc(rc=0, out="", err=""):
    return MagicMock(returncode=rc, stdout=out, stderr=err)


class _TeardownBase(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.org = Database.create_organization(f"td-{uuid.uuid4().hex[:6]}")["org_id"]
        self.rt = FakeRuntime()
        self.network_checks = []
        self.volume_rms = []

    def _runtime(self):
        """Fake platform + no Docker binary for the cleanup helpers; network/volume removal recorded."""
        return _Patched([
            *self.rt.patches(),
            patch.object(manifest_runtime, "_docker_cmd", return_value=None),
            patch.object(manifest_runtime, "_docker_inspect", return_value=(False, None)),
            patch("shutil.which", return_value=None),
            patch.object(HostingPlatform, "remove_network_if_empty", side_effect=self._remove_network),
            patch.object(M, "_remove_volume", side_effect=self._remove_volume),
        ])

    def _remove_network(self, name):
        self.network_checks.append(name)
        return self.network_empty

    def _remove_volume(self, name):
        self.volume_rms.append(name)
        return True, None

    network_empty = False

    def deploy(self, raw=STACK):
        with self._runtime():
            return M.reconcile_manifest(self.org, M.parse_manifest(raw))

    def teardown(self, **kw):
        with self._runtime():
            return M.teardown_manifest(self.org, "shop", **kw)

    def row(self):
        return _rows("SELECT * FROM manifest_deployments WHERE org_id = ? AND name = 'shop'", (self.org,))[0]

    def svc_status(self, sid):
        return _rows("SELECT status FROM managed_services WHERE service_id = ?", (sid,))[0]["status"]


class StackTeardownTests(_TeardownBase):
    def test_default_teardown_removes_stateless_and_keeps_data_and_volumes(self):
        first = self.deploy()
        revisions = len(_rows("SELECT * FROM manifest_revisions WHERE org_id = ?", (self.org,)))
        res = self.teardown()

        self.assertEqual(res["status"], "TORN_DOWN")
        self.assertEqual(res["removed_services"], ["llm", "web"])
        self.assertEqual(res["retained_services"], ["db", "files"])
        self.assertEqual(res["deleted_data_services"], [])
        self.assertEqual(res["deleted_volumes"], [])
        self.assertEqual(self.volume_rms, [])  # nothing is deleted without delete_data
        svc = first["services"]
        self.assertEqual(set(res["retained_volumes"]), {
            f"fereld-svc-{svc['db']['service_id']}-data", f"fereld-svc-{svc['llm']['service_id']}-data",
            M.stack_volume_name(self.org, "shop", "uploads")})
        self.assertEqual(self.network_checks, [M.stack_network_name(self.org, "shop")])
        self.assertFalse(res["network_removed"])
        self.assertIn("--delete-data", res["hint"])

        self.assertEqual(self.svc_status(svc["db"]["service_id"]), "RUNNING")
        self.assertEqual(self.svc_status(svc["llm"]["service_id"]), "REMOVED")
        apps = {r["app_id"]: r["status"] for r in _rows("SELECT app_id, status FROM hosted_apps WHERE org_id = ?", (self.org,))}
        self.assertEqual(apps[svc["web"]["app_id"]], "REMOVED")
        self.assertNotEqual(apps[svc["files"]["app_id"]], "REMOVED")

        row = self.row()
        self.assertEqual(row["status"], "TORN_DOWN")
        recorded = json.loads(row["services_json"])
        self.assertEqual(sorted(recorded), ["db", "files"])
        self.assertTrue(all(v["retained"] for v in recorded.values()))
        self.assertEqual(len(_rows("SELECT * FROM manifest_revisions WHERE org_id = ?", (self.org,))), revisions)
        # The retained database's connection URI is still readable.
        self.assertTrue(M.managed_service_connection(self.org, "shop", "db")["uri"].endswith("@db:5432/db"))

    def test_teardown_is_idempotent_and_unknown_stacks_return_none(self):
        self.deploy()
        self.teardown()
        again = self.teardown()
        self.assertTrue(again["already_torn_down"])
        self.assertEqual((again["removed_services"], again["retained_services"]), ([], ["db", "files"]))
        self.assertEqual(self.row()["status"], "TORN_DOWN")
        with self._runtime():
            self.assertIsNone(M.teardown_manifest(self.org, "nope"))

    def test_network_is_removed_once_empty(self):
        self.deploy()
        self.network_empty = True
        res = self.teardown(delete_data=True, confirm="shop")
        self.assertTrue(res["network_removed"])
        self.assertNotIn("network_note", res)

    def test_delete_data_requires_the_stack_name_and_removes_everything(self):
        first = self.deploy()
        for confirm in (None, "", "other"):
            with self.assertRaisesRegex(ValueError, "confirm='shop'"):
                self.teardown(delete_data=True, confirm=confirm)
        self.assertNotEqual(self.row()["status"], "TORN_DOWN")  # rejected before touching anything

        res = self.teardown(delete_data=True, confirm="shop")
        svc = first["services"]
        self.assertEqual(res["removed_services"], ["llm", "web"])
        self.assertEqual(res["deleted_data_services"], ["db", "files"])
        self.assertEqual(res["retained_services"], [])
        expected_volumes = {f"fereld-svc-{svc['db']['service_id']}-data", f"fereld-svc-{svc['llm']['service_id']}-data",
                            M.stack_volume_name(self.org, "shop", "uploads")}
        self.assertEqual(set(res["deleted_volumes"]), expected_volumes)
        self.assertEqual(set(self.volume_rms), expected_volumes)
        self.assertEqual(self.svc_status(svc["db"]["service_id"]), "REMOVED")
        self.assertEqual(json.loads(self.row()["services_json"]), {})
        with self.assertRaises(LookupError):
            M.managed_service_connection(self.org, "shop", "db")

    def test_delete_data_after_a_default_teardown_removes_what_was_retained(self):
        first = self.deploy()
        self.teardown()
        res = self.teardown(delete_data=True, confirm="shop")
        self.assertEqual(res["deleted_data_services"], ["db", "files"])
        self.assertFalse(res["already_torn_down"])
        self.assertIn(f"fereld-svc-{first['services']['db']['service_id']}-data", res["deleted_volumes"])

    def test_redeploy_after_teardown_readopts_retained_data_services(self):
        first = self.deploy()
        self.teardown()
        self.rt.provision_calls.clear()
        again = self.deploy()
        self.assertFalse(again["idempotent_noop"])
        self.assertTrue(again["redeployed_after_teardown"])
        self.assertEqual(sorted(again["readopted"]), ["db", "files"])
        self.assertEqual([c[0] for c in self.rt.provision_calls], ["llm"])  # the database was not re-provisioned
        self.assertEqual(again["services"]["db"]["service_id"], first["services"]["db"]["service_id"])
        self.assertEqual(again["services"]["files"]["app_id"], first["services"]["files"]["app_id"])
        self.assertNotEqual(again["services"]["web"]["app_id"], first["services"]["web"]["app_id"])
        self.assertFalse(any(v.get("retained") for v in again["services"].values()))
        self.assertEqual(again["retained_services"], {})
        self.assertNotEqual(self.row()["status"], "TORN_DOWN")
        # The torn-down state was not pushed as a revision a rollback could return to.
        for rev in _rows("SELECT services_json FROM manifest_revisions WHERE org_id = ?", (self.org,)):
            self.assertIn("web", json.loads(rev["services_json"]))

    def test_redeploy_after_delete_data_provisions_fresh(self):
        first = self.deploy()
        self.teardown(delete_data=True, confirm="shop")
        again = self.deploy()
        self.assertEqual(again["readopted"], [])
        self.assertNotEqual(again["services"]["db"]["service_id"], first["services"]["db"]["service_id"])

    def test_drift_and_rollback_on_a_torn_down_stack(self):
        from fereld import cli

        self.deploy()
        self.deploy(STACK.replace("shop/web:v1", "shop/web:v2"))  # a revision exists
        self.teardown()
        with self._runtime():
            rep = M.manifest_drift(self.org, "shop")
            with self.assertRaisesRegex(ValueError, "torn down"):
                M.rollback_manifest(self.org, "shop")
        self.assertEqual(rep["status"], "TORN_DOWN")
        self.assertTrue(rep["torn_down"])
        self.assertFalse(rep["in_sync"])
        self.assertEqual(rep["components"], [])
        self.assertEqual(sorted(c["component"] for c in rep["retained_services"]), ["db", "files"])
        text = cli.format_drift_report(rep)
        self.assertIn("TORN_DOWN", text)
        self.assertIn("retained after teardown", text)
        self.assertIn("fereld deploy", text)


class TeardownRouteTests(_TeardownBase):
    def test_route_audits_and_validates(self):
        from control_plane.routes.hosting import ManifestTeardownReq, teardown_manifest_route

        self.deploy()
        admin = {"org_id": self.org, "role": "admin", "key_id": "k-admin"}
        with self._runtime():
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(teardown_manifest_route("shop", delete_data=True, confirm="wrong", auth=admin))
            self.assertEqual(ctx.exception.status_code, 400)
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(teardown_manifest_route("shop", auth={**admin, "is_agent": True}))
            self.assertEqual(ctx.exception.status_code, 403)
            with self.assertRaises(HTTPException) as ctx:  # other orgs do not see the stack
                asyncio.run(teardown_manifest_route("shop", auth={"org_id": "other-org", "role": "admin"}))
            self.assertEqual(ctx.exception.status_code, 404)
            res = asyncio.run(teardown_manifest_route("shop", auth=admin))
            self.assertEqual(res["retained_services"], ["db", "files"])
            body = asyncio.run(teardown_manifest_route("shop", req=ManifestTeardownReq(delete_data=True, confirm="shop"), auth=admin))
            self.assertEqual(body["deleted_data_services"], ["db", "files"])
        audits = _rows("SELECT actor_id, status, details_json FROM audit_logs WHERE org_id = ? AND action = 'MANIFEST_TEARDOWN' ORDER BY id",
                       (self.org,))
        self.assertEqual([(a["actor_id"], a["status"]) for a in audits], [("k-admin", "REJECTED"), ("k-admin", "ALLOWED"), ("k-admin", "ALLOWED")])
        self.assertTrue(json.loads(audits[2]["details_json"])["delete_data"])

    def test_delete_route_requires_admin(self):
        from control_plane.routes.hosting import router

        route = [r for r in router.routes if r.path == "/v1/hosting/manifests/{name}" and "DELETE" in r.methods][0]
        auth_dep = [d for d in route.dependant.dependencies if d.name == "auth"][0].call
        member = Database.create_api_key("m", org_id=self.org, role="member")["token"]
        admin = Database.create_api_key("a", org_id=self.org, role="admin")["token"]
        with self.assertRaises(HTTPException) as ctx:
            auth_dep(authorization=f"Bearer {member}")
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertEqual(auth_dep(authorization=f"Bearer {admin}")["org_id"], self.org)


class TeardownCliTests(_TeardownBase):
    def _run(self, argv, payload=None, tty=False, answer=None):
        from fereld import cli

        buf = io.StringIO()
        code = None
        stdin = MagicMock()
        stdin.isatty.return_value = tty
        with patch.object(cli, "api_request", return_value=payload or {"name": "shop", "status": "TORN_DOWN", "errors": []}) as api, \
                patch.object(sys, "argv", ["fereld", *argv]), patch.object(sys, "stdin", stdin), \
                patch("builtins.input", return_value=answer or ""), redirect_stdout(buf):
            try:
                cli.main()
            except SystemExit as exc:
                code = exc.code
        return code, api, buf.getvalue()

    def test_cli_teardown(self):
        code, api, out = self._run(["teardown", "shop", "--yes"], payload={
            "name": "shop", "status": "TORN_DOWN", "removed_services": ["web"], "retained_services": ["db"],
            "retained_volumes": ["fereld-svc-x-data"], "network": "fereld-net-x-shop", "network_removed": False,
            "network_note": "network kept: containers are still attached to it", "errors": [], "hint": "deploy re-adopts"})
        self.assertEqual(code, 0)
        api.assert_called_once_with("/v1/hosting/manifests/shop", method="DELETE")
        self.assertIn("retained (data)", out)
        self.assertIn("fereld-svc-x-data", out)

        code, api, _ = self._run(["teardown", "shop", "--delete-data", "--yes"])
        api.assert_called_once_with("/v1/hosting/manifests/shop?delete_data=true&confirm=shop", method="DELETE")

        code, api, _ = self._run(["teardown", "shop"])  # no tty, no --yes: refuses
        self.assertEqual(code, 2)
        api.assert_not_called()

        code, api, _ = self._run(["teardown", "shop", "--delete-data"], tty=True, answer="shop-typo")
        self.assertEqual(code, 1)
        api.assert_not_called()
        code, api, _ = self._run(["teardown", "shop", "--delete-data"], tty=True, answer="shop")
        self.assertEqual(code, 0)
        api.assert_called_once_with("/v1/hosting/manifests/shop?delete_data=true&confirm=shop", method="DELETE")

        path = os.path.join(self._tmp.name, "fereld.yaml")
        Path(path).write_text(STACK, encoding="utf-8")
        code, api, _ = self._run(["teardown", path, "--yes"])
        api.assert_called_once_with("/v1/hosting/manifests/shop", method="DELETE")


class StandaloneServiceTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self.org = Database.create_organization(f"sa-{uuid.uuid4().hex[:6]}")["org_id"]
        prj = HostingPlatform.create_project(self.org, "p")
        self.prj, self.env = prj["project_id"], prj["default_env_id"]
        self.member = {"org_id": self.org, "role": "member", "key_id": "k1"}

    def _provision(self, name="cache", template="redis"):
        from control_plane.routes.hosting import ServiceProvisionReq, provision_service

        return asyncio.run(provision_service(ServiceProvisionReq(project_id=self.prj, env_id=self.env, template_type=template, name=name),
                                             auth=self.member))

    def test_org_network_names(self):
        a, b = HostingPlatform.org_network_name("org-a"), HostingPlatform.org_network_name("org-b")
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("fereld-net-") and a.endswith("-org"))
        self.assertNotEqual(a, M.stack_network_name("org-a", "org"))

    def test_standalone_service_joins_the_org_network_with_its_names(self):
        captured = {}

        def run(name, image, port, env_vars=None, volume_mount=None, command_args=None, run_options=None):
            captured["opts"] = run_options
            return {"ok": True, "host_port": 1}

        with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}), patch.object(HostingPlatform, "ensure_image"), \
                patch.object(HostingPlatform, "_run_docker_container", side_effect=run), \
                patch.object(HostingPlatform, "_managed_service_ready", return_value=True):
            svc = self._provision()
        self.assertEqual(svc["status"], "RUNNING")
        net = captured["opts"]["network"]
        self.assertEqual(net["name"], HostingPlatform.org_network_name(self.org))
        self.assertEqual(net["aliases"], ["cache", f"cache.{self.org}.internal"])

    def test_standalone_names_are_unique_per_org_but_not_against_stacks(self):
        self._provision()
        with self.assertRaises(HTTPException) as ctx:
            self._provision()
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertIn("already exists", ctx.exception.detail)
        # Another org, and a stack service with the same name, do not clash.
        other = Database.create_organization(f"sa2-{uuid.uuid4().hex[:6]}")["org_id"]
        prj = HostingPlatform.create_project(other, "p")
        HostingPlatform.provision_managed_service(other, prj["project_id"], prj["default_env_id"], "redis", "cache", standalone=True)
        rt = FakeRuntime()
        with _Patched(rt.patches()), patch.object(manifest_runtime, "_docker_cmd", return_value=None):
            M.reconcile_manifest(self.org, M.parse_manifest("version: '1'\nname: s\nservices:\n  db:\n    template: redis\n"))
        self._provision(name="db")

    def test_connection_route_returns_a_resolvable_host_attaches_and_audits(self):
        from control_plane.routes.hosting import service_connection_route

        sid = self._provision()["service_id"]
        net = HostingPlatform.org_network_name(self.org)
        detached = {"NetworkSettings": {"Networks": {"bridge": {}}}}
        with patch.object(manifest_runtime, "_docker_inspect", return_value=(True, detached)), \
                patch.object(manifest_runtime, "_docker_cmd", return_value=_proc(0, "127.0.0.1:55002\n")), \
                patch.object(HostingPlatform, "ensure_network") as ensure, patch.object(HostingPlatform, "connect_network") as connect:
            res = asyncio.run(service_connection_route(sid, auth=self.member))
        self.assertEqual(res["scope"], "org")
        self.assertEqual(res["network"], net)
        self.assertRegex(res["uri"], r"^redis://default:[^@]+@cache:6379/0$")
        self.assertTrue(res["internal_uri"].endswith(f"@cache.{self.org}.internal:6379/0"))
        self.assertTrue(res["host_uri"].endswith("@127.0.0.1:55002/0"))
        ensure.assert_called_once()
        connect.assert_called_once_with(f"fereld-svc-{sid}", net, ["cache", f"cache.{self.org}.internal"])

        password = res["uri"].split(":")[2].split("@")[0]
        logs = _rows("SELECT actor_id, status, resource_id, details_json FROM audit_logs WHERE org_id = ? AND action = 'MANAGED_SERVICE_CONNECTION_READ'",
                     (self.org,))
        self.assertEqual([(r["actor_id"], r["status"], r["resource_id"]) for r in logs], [("k1", "ALLOWED", sid)])
        self.assertNotIn(password, json.dumps(logs))

        with patch.object(manifest_runtime, "_docker_inspect", return_value=(False, None)), patch.object(manifest_runtime, "_docker_cmd", return_value=None):
            for auth, code in (({"org_id": "other", "role": "member"}, 404), ({**self.member, "is_agent": True}, 403)):
                with self.assertRaises(HTTPException) as ctx:
                    asyncio.run(service_connection_route(sid, auth=auth))
                self.assertEqual(ctx.exception.status_code, code)

    def test_connection_by_id_of_a_stack_service_uses_the_stack_alias(self):
        rt = FakeRuntime()
        with _Patched(rt.patches()), patch.object(manifest_runtime, "_docker_cmd", return_value=None):
            res = M.reconcile_manifest(self.org, M.parse_manifest("version: '1'\nname: s\nservices:\n  db:\n    template: postgres\n"))
            conn = M.standalone_service_connection(self.org, res["services"]["db"]["service_id"])
        self.assertEqual((conn["scope"], conn["host"], conn["network"]), ("stack", "db", M.stack_network_name(self.org, "s")))

    def test_cli_service_uri_by_id(self):
        from fereld import cli

        payload = {"uri": "redis://default:pw@cache:6379/0", "host_uri": "redis://default:pw@127.0.0.1:1/0"}
        buf = io.StringIO()
        with patch.object(cli, "api_request", return_value=payload) as api, \
                patch.object(sys, "argv", ["fereld", "service", "uri", "--id", "svc_1"]), redirect_stdout(buf):
            cli.main()
        api.assert_called_once_with("/v1/hosting/services/svc_1/connection")
        self.assertEqual(buf.getvalue().strip(), payload["uri"])
        for argv in (["service", "uri"], ["service", "uri", "shop"], ["service", "uri", "shop", "db", "--id", "svc_1"]):
            with patch.object(cli, "api_request") as api, patch.object(sys, "argv", ["fereld", *argv]), redirect_stdout(io.StringIO()):
                with self.assertRaises(SystemExit) as ctx:
                    cli.main()
            self.assertEqual(ctx.exception.code, 2)
            api.assert_not_called()


class AppsJoinTheOrgNetworkTests(IsolatedDatabaseTestCase):
    def test_with_org_network(self):
        org_net = HostingPlatform.org_network_name("o")
        plain = HostingPlatform._with_org_network("o", None)
        self.assertEqual(plain["network"]["name"], org_net)
        self.assertNotIn("extra_networks", plain)
        stack = HostingPlatform._with_org_network("o", {"network": {"name": "fereld-net-x-shop", "aliases": ["web"]}})
        self.assertEqual(stack["network"]["name"], "fereld-net-x-shop")
        self.assertEqual([n["name"] for n in stack["extra_networks"]], [org_net])
        self.assertEqual(HostingPlatform._with_org_network("o", stack)["extra_networks"], stack["extra_networks"])

    def test_extra_networks_are_attached_before_the_container_starts(self):
        calls = []

        def run(cmd, **kw):
            calls.append(cmd[1:3])
            return _proc(0, "127.0.0.1:41000\n" if cmd[1] == "port" else "cid\n")

        opts = HostingPlatform._with_org_network("o", {"network": {"name": "fereld-net-x-shop", "aliases": ["web"]}})
        with patch("control_plane.hosting_containers.shutil.which", return_value="/usr/bin/docker"), \
                patch("control_plane.hosting_containers.subprocess.run", side_effect=run), \
                patch.object(HostingPlatform, "ensure_network"), \
                patch.object(HostingPlatform, "connect_network", side_effect=lambda *a: calls.append(["connect", a[1]])):
            res = HostingPlatform._run_docker_container("c1", "img", 8080, run_options=opts)
        self.assertEqual(res, {"ok": True, "host_port": 41000})
        self.assertEqual([c[0] for c in calls], ["create", "connect", "start", "port"])
        self.assertEqual(calls[1][1], HostingPlatform.org_network_name("o"))

    def test_deploy_app_joins_the_org_network(self):
        prj = HostingPlatform.create_project("o", "p")
        app = HostingPlatform.create_app("o", prj["project_id"], prj["default_env_id"], "web")
        seen = {}

        def launch(name, image, port, env, run_options=None):
            seen["opts"] = run_options
            return {"ok": True, "host_port": 1}

        with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}), \
                patch.object(HostingPlatform, "_run_docker_container", side_effect=launch), \
                patch.object(HostingPlatform, "_verify_container_health", return_value=True), \
                patch.object(HostingPlatform, "_switch_gateway_traffic"), patch.object(HostingPlatform, "_retire_other_app_containers"), \
                patch.object(HostingPlatform, "_immutable_image_ref", return_value="img@sha256:x"):
            dep = HostingPlatform.deploy_app(app["app_id"], "o", "c", "img:1", image_digest="sha256:x")
        self.assertEqual(dep["status"], "ACTIVE")
        self.assertEqual(seen["opts"]["network"]["name"], HostingPlatform.org_network_name("o"))
