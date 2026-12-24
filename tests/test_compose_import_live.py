"""`fereld import compose` output deployed end to end against real Docker.

Compose fixture (tests/fixtures/compose/live_stack: web app + Postgres + Redis) -> importer -> the
secrets the importer asks for, saved through the secrets route -> real manifest reconciler with
FERELD_HOSTING_RUNTIME=docker -> docker inspect, HTTP, drift and managed-service checks.

Skips when Docker (or the cached python:3.10-slim / postgres:17-alpine / redis:7-alpine images) is not
available, unless FERELD_REQUIRE_LIVE_DOCKER=1. Removes only the containers, volumes and image it created.
"""
import argparse
import asyncio
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import time
import unittest
import urllib.request
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT))

from fereld.compose_import import EXIT_OK, add_import_parser, parse_env_file, run_import  # noqa: E402

from control_plane import manifest as M  # noqa: E402
from control_plane import manifest_runtime  # noqa: E402
from control_plane.database import Database  # noqa: E402
from control_plane.security import decrypt_secret_payload  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402
from tests.test_manifest_drift import _rows  # noqa: E402

FIXTURE = ROOT / "tests" / "fixtures" / "compose" / "live_stack"
BASE_IMAGES = ("python:3.10-slim", "postgres:17-alpine", "redis:7-alpine")


def _docker(*args, check=False, timeout=120):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


def _inspect(name):
    return json.loads(_docker("inspect", name, check=True).stdout)[0]


def _http_json(port, path="/"):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(f"http://127.0.0.1:{port}{path}", timeout=5) as resp:
        return resp.status, json.loads(resp.read().decode())


def _wait(fn, timeout=60.0, interval=1.0):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        last = fn()
        if last:
            return last
        time.sleep(interval)
    return last


class LiveComposeImportDeployTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        require_live = os.getenv("FERELD_REQUIRE_LIVE_DOCKER", "").strip() == "1"
        if not shutil.which("docker") or _docker("info", timeout=20).returncode != 0:
            if require_live:
                self.fail("Docker required when FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker not available")
        missing = [img for img in BASE_IMAGES if _docker("image", "inspect", img, timeout=15).returncode != 0]
        if missing:
            if require_live:
                self.fail(f"cached images required: {missing}")
            self.skipTest(f"images not cached: {missing}")

    def _import(self, stack, image, out_path):
        parser = argparse.ArgumentParser()
        add_import_parser(parser.add_subparsers(dest="command"))
        args = parser.parse_args(["import", "compose", str(FIXTURE / "docker-compose.yml"), "-o", out_path, "--name", stack])
        buf = io.StringIO()
        code = run_import(args, environ={"WEB_IMAGE": image}, out=buf)
        return code, buf.getvalue()

    def test_imported_compose_stack_deploys_and_runs(self):
        from control_plane.routes.hosting import (
            ManifestApplyReq,
            apply_manifest_route,
            managed_service_connection_route,
            manifest_drift_route,
            rollback_manifest_route,
        )
        from control_plane.routes.secrets import SecretCreateRequest, create_or_update_secret

        run = uuid.uuid4().hex[:8]
        stack = f"compose-live-{run}"
        image = f"fereld-compose-live-web:{run}"
        org = Database.create_organization(f"compose-live-{run}")["org_id"]
        member = {"org_id": org, "role": "member"}
        uploads_volume = M.stack_volume_name(org, stack, "uploads")
        network = M.stack_network_name(org, stack)

        def app_containers():
            names = []
            for row in _rows("SELECT app_id FROM hosted_apps WHERE org_id = ?", (org,)):
                names += manifest_runtime._find_app_containers(row["app_id"])
            return names

        try:
            built = _docker("build", "-q", "-t", image, str(FIXTURE / "app"), timeout=300)
            self.assertEqual(built.returncode, 0, built.stderr)

            # 1. Import: the preview lists the secrets to create; their values never reach fereld.yaml.
            out_path = os.path.join(self._tmp.name, "fereld.yaml")
            code, preview = self._import(stack, image, out_path)
            self.assertEqual(code, EXIT_OK, preview)
            manifest_text = Path(out_path).read_text(encoding="utf-8")
            dotenv = parse_env_file(str(FIXTURE / ".env"))
            for value in (dotenv["POSTGRES_PASSWORD"], dotenv["API_TOKEN"]):
                self.assertNotIn(value, manifest_text)
                self.assertNotIn(value, preview)
            commands = re.findall(r"^\s*fereld secret set (\S+) (.+)$", preview, re.M)
            self.assertEqual([c[0] for c in commands], [f"{stack}-web"], preview)
            # Connection URLs to the databases became references that deploy resolves to the managed URIs.
            self.assertIn("DATABASE_URL: ${services.db.uri}", manifest_text)
            self.assertIn("REDIS_URL: ${services.cache.uri}", manifest_text)

            # 2. Create those secrets through the real secrets route, filled in from the Compose .env.
            real_values = {"API_TOKEN": dotenv["API_TOKEN"]}
            for secret_name, pairs in commands:
                keys = [p.split("=", 1)[0] for p in pairs.split()]
                self.assertEqual(keys, ["API_TOKEN"])
                asyncio.run(create_or_update_secret(
                    SecretCreateRequest(name=secret_name, env_vars={k: real_values[k] for k in keys}), auth=member))

            # 3. Deploy through the real manifest route + reconciler on Docker.
            with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker", "no_proxy": "127.0.0.1,localhost"}):
                res = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=manifest_text), auth=member))
                services = res["services"]
                self.assertEqual(res["status"], "ACTIVE", json.dumps(res, indent=1))
                self.assertEqual(res["order"], ["cache", "db", "web"])
                self.assertEqual({services["db"]["template"], services["cache"]["template"]}, {"postgres", "redis"})
                self.assertIn("was not executed", res["warnings"][0])  # compose `build:` kept, image deployed

                # 4. The web container really carries the Compose settings.
                names = app_containers()
                self.assertEqual(len(names), 1, names)
                doc = _inspect(names[0])
                self.assertTrue(doc["State"]["Running"])
                self.assertEqual(doc["State"]["Health"]["Status"], "healthy")
                env = dict(item.split("=", 1) for item in doc["Config"]["Env"])
                self.assertEqual(env["APP_MODE"], "production")
                self.assertEqual(env["GREETING"], "hello from fereld")  # ${GREETING_NAME:-compose} from .env
                self.assertEqual(env["API_TOKEN"], real_values["API_TOKEN"])
                pg_conn = asyncio.run(managed_service_connection_route(stack, "db", auth=member))
                redis_conn = asyncio.run(managed_service_connection_route(stack, "cache", auth=member))
                self.assertEqual(env["DATABASE_URL"], pg_conn["uri"])
                self.assertEqual(env["REDIS_URL"], redis_conn["uri"])
                self.assertTrue(pg_conn["uri"].startswith("postgresql://fereld:") and pg_conn["uri"].endswith("@db:5432/db"))
                self.assertTrue(redis_conn["uri"].startswith("redis://default:") and redis_conn["uri"].endswith("@cache:6379/0"))
                self.assertEqual(doc["NetworkSettings"]["Networks"][network]["Aliases"], ["web"])
                self.assertEqual(doc["Config"]["WorkingDir"], "/srv")
                self.assertEqual(doc["HostConfig"]["NanoCpus"], 500_000_000)
                self.assertEqual(doc["HostConfig"]["Memory"], 128 * 1024 * 1024)  # Compose `128mb`
                hc = doc["Config"]["Healthcheck"]
                self.assertEqual(hc["Test"][0], "CMD-SHELL")
                self.assertEqual(shlex.split(hc["Test"][1]), [  # Compose [CMD, ...] argv, shell-quoted
                    "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health')"])
                self.assertEqual((hc["Interval"], hc["Timeout"], hc["StartPeriod"], hc["Retries"]),
                                 (2_000_000_000, 3_000_000_000, 1_000_000_000, 10))
                self.assertEqual([(m["Type"], m["Name"], m["Destination"]) for m in doc["Mounts"]],
                                 [("volume", uploads_volume, "/data")])
                self.assertEqual(doc["Config"]["Labels"].get("fereld.manifest"), stack)

                # 5. Reachable over HTTP on the published port; state lands in the named volume.
                host_port = int(doc["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"])
                status, body = _http_json(host_port)
                self.assertEqual(status, 200)
                self.assertEqual(body, {"mode": "production", "greeting": "hello from fereld", "has_api_token": True,
                                        "has_database_url": True, "hits": 1, "cwd": "/srv"})
                self.assertEqual(_docker("exec", names[0], "cat", "/data/hits.txt").stdout, "hit\n")

                # 5b. The app reaches Postgres and Redis over the stack network by their Compose service names.
                _, deps = _http_json(host_port, "/deps")
                self.assertEqual(deps["postgres"], {"visits": 1, "user": "fereld"}, deps)
                self.assertEqual(deps["redis"], {"incr": 1}, deps)
                self.assertFalse(any(str(ip).startswith("error") for ip in deps["resolved"].values()), deps)
                _, deps = _http_json(host_port, "/deps")
                self.assertEqual((deps["postgres"]["visits"], deps["redis"]["incr"]), (2, 2))

                # 5c. The host-published URI works from the control-plane host; reads are audit-logged without the password.
                import psycopg

                with psycopg.connect(pg_conn["host_uri"], autocommit=True) as conn:
                    self.assertEqual(conn.execute("select count(*) from visits").fetchone()[0], 2)
                audits = _rows("SELECT action, resource_id, details_json FROM audit_logs WHERE org_id = ? AND action = ?",
                               (org, "MANAGED_SERVICE_CONNECTION_READ"))
                self.assertEqual(len(audits), 2)
                self.assertNotIn(urlsplit(pg_conn["uri"]).password, json.dumps(audits))

                # 6. Managed Postgres and Redis are running and answer with their generated credentials.
                rows = {r["template_type"]: r for r in _rows(
                    "SELECT service_id, template_type, status, connection_uri_enc FROM managed_services WHERE org_id = ?", (org,))}
                self.assertEqual({k: v["status"] for k, v in rows.items()}, {"postgres": "RUNNING", "redis": "RUNNING"})
                pg = f"fereld-svc-{rows['postgres']['service_id']}"
                redis = f"fereld-svc-{rows['redis']['service_id']}"
                self.assertTrue(_wait(lambda: _docker("exec", pg, "pg_isready", "-U", "fereld", "-d", "db").returncode == 0))
                self.assertEqual(_docker("exec", pg, "psql", "-U", "fereld", "-d", "db", "-tAc", "select 41 + 1").stdout.strip(), "42")
                redis_pwd = decrypt_secret_payload(rows["redis"]["connection_uri_enc"])["password"]
                pong = _wait(lambda: _docker("exec", "-e", f"REDISCLI_AUTH={redis_pwd}", redis, "redis-cli", "ping").stdout.strip() == "PONG")
                self.assertTrue(pong)
                self.assertIn("NOAUTH", _docker("exec", redis, "sh", "-c", "unset REDISCLI_AUTH; redis-cli ping").stdout)  # password required
                for name, alias in ((pg, "db"), (redis, "cache")):
                    svc_doc = _inspect(name)
                    self.assertEqual([m["Name"] for m in svc_doc["Mounts"] if m["Type"] == "volume"], [f"{name}-data"])
                    self.assertEqual(svc_doc["NetworkSettings"]["Networks"][network]["Aliases"], [alias])

                # 7. Drift: the deployed stack matches the imported manifest.
                rep = asyncio.run(manifest_drift_route(stack, auth=member))
                self.assertEqual(rep["status"], "ACTIVE", json.dumps(rep, indent=1))
                self.assertEqual({c["component"]: c["state"] for c in rep["components"]},
                                 {"cache": "in_sync", "db": "in_sync", "web": "in_sync"})
                stored = json.dumps(_rows("SELECT services_json FROM manifest_deployments WHERE org_id = ?", (org,)))
                for value in [*real_values.values(), urlsplit(pg_conn["uri"]).password, urlsplit(redis_conn["uri"]).password]:
                    self.assertNotIn(value, stored)

                # 8. Re-applying the same imported manifest is a no-op that keeps the same containers.
                again = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=manifest_text), auth=member))
                self.assertTrue(again["idempotent_noop"])
                self.assertEqual(again["status"], "ACTIVE")
                self.assertEqual(app_containers(), names)

                # 9. A database detached from the stack network is reported by drift and re-attached by the next deploy.
                _docker("network", "disconnect", network, pg, check=True)
                rep = asyncio.run(manifest_drift_route(stack, auth=member))
                db_comp = [c for c in rep["components"] if c["component"] == "db"][0]
                self.assertIn("network", [d["field"] for d in db_comp["diffs"]])
                self.assertEqual(rep["status"], "DEGRADED")
                again = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=manifest_text), auth=member))
                self.assertEqual(again["status"], "ACTIVE")
                self.assertEqual(_inspect(pg)["NetworkSettings"]["Networks"][network]["Aliases"], ["db"])
                self.assertEqual(_http_json(host_port, "/deps")[1]["postgres"]["visits"], 3)
                pg_conn = asyncio.run(managed_service_connection_route(stack, "db", auth=member))
                with psycopg.connect(pg_conn["host_uri"], autocommit=True) as conn:  # host publishing survived
                    self.assertEqual(conn.execute("select count(*) from visits").fetchone()[0], 3)

                # 10. A config change redeploys the app on the network; rolling back restores it, still connected.
                changed = manifest_text.replace("APP_MODE: production", "APP_MODE: staging")
                r2 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=changed), auth=member))
                self.assertEqual(r2["status"], "ACTIVE")
                new_names = app_containers()
                self.assertEqual(len(new_names), 1)
                self.assertNotEqual(new_names, names)
                port2 = int(_inspect(new_names[0])["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"])
                self.assertEqual(_http_json(port2)[1]["mode"], "staging")
                self.assertEqual(_http_json(port2, "/deps")[1]["redis"], {"incr": 4})
                rb = asyncio.run(rollback_manifest_route(stack, confirm=True, auth=member))
                self.assertEqual(rb["status"], "ROLLED_BACK", json.dumps(rb, indent=1))
                rb_names = app_containers()
                self.assertEqual(len(rb_names), 1)
                rb_doc = _inspect(rb_names[0])
                self.assertEqual(rb_doc["NetworkSettings"]["Networks"][network]["Aliases"], ["web"])
                port3 = int(rb_doc["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"])
                self.assertEqual(_http_json(port3)[1]["mode"], "production")
                self.assertEqual(_http_json(port3, "/deps")[1]["postgres"]["visits"], 5)
                self.assertEqual(asyncio.run(manifest_drift_route(stack, auth=member))["status"], "ACTIVE")

                # 11. The stack network is only removed once nothing is attached to it.
                from control_plane.hosting import HostingPlatform

                self.assertFalse(HostingPlatform.remove_network_if_empty(network))
        finally:
            for name in app_containers():
                _docker("rm", "-f", name)
            for row in _rows("SELECT service_id FROM managed_services WHERE org_id = ?", (org,)):
                sid = row["service_id"]
                _docker("rm", "-f", f"fereld-svc-{sid}")
                _docker("volume", "rm", "-f", f"fereld-svc-{sid}-data")
            _docker("volume", "rm", "-f", uploads_volume)
            _docker("rmi", "-f", image)
            from control_plane.hosting import HostingPlatform

            self.assertTrue(HostingPlatform.remove_network_if_empty(network))
            self.assertTrue(HostingPlatform.remove_network_if_empty(HostingPlatform.org_network_name(org)))

    def test_every_mapped_database_template_starts_with_its_connection_uri(self):
        """Compose database images the importer maps to managed templates really start, and the
        credentials in Fereld's stored connection URI log in. Templates whose image is not cached are skipped."""
        from urllib.parse import urlsplit

        clients = {  # template -> (compose image, argv run inside the container with the URI's credentials)
            "postgres": ("postgres:17-alpine", lambda u, db: ["psql", f"postgresql://{u.username}:{u.password}@127.0.0.1:5432/{db}", "-tAc", "select 1"]),
            "pgvector": ("pgvector/pgvector:pg17", lambda u, db: ["psql", f"postgresql://{u.username}:{u.password}@127.0.0.1:5432/{db}", "-tAc",
                                                                   "create extension if not exists vector; select 1"]),
            "mysql": ("mysql:8.4", lambda u, db: ["mysql", "-h127.0.0.1", f"-u{u.username}", f"-p{u.password}", db, "-N", "-e", "select 1"]),
            "mariadb": ("mariadb:11.4", lambda u, db: ["mariadb", "-h127.0.0.1", f"-u{u.username}", f"-p{u.password}", db, "-N", "-e", "select 1"]),
            "redis": ("redis:7-alpine", lambda u, db: ["redis-cli", "--no-auth-warning", "-u", f"redis://{u.username}:{u.password}@127.0.0.1:6379/{db}", "ping"]),
            "valkey": ("valkey/valkey:8.0-alpine", lambda u, db: ["valkey-cli", "--no-auth-warning", "-u", f"redis://{u.username}:{u.password}@127.0.0.1:6379/{db}", "ping"]),
            "mongodb": ("mongo:8.0", lambda u, db: ["mongosh", "--quiet", f"mongodb://{u.username}:{u.password}@127.0.0.1:27017/{db}?{u.query}",
                                                    "--eval", "db.runCommand({ping:1}).ok"]),
        }
        cached = {t: c for t, c in clients.items() if _docker("image", "inspect", c[0], timeout=15).returncode == 0}
        run = uuid.uuid4().hex[:8]
        org = Database.create_organization(f"compose-db-{run}")["org_id"]
        compose = "services:\n" + "".join(f"  {t}db:\n    image: {c[0]}\n" for t, c in cached.items())
        from control_plane.hosting import HostingPlatform
        from fereld.compose_import import convert_compose, render_manifest

        conv = convert_compose(compose, name=f"compose-db-{run}")
        self.assertEqual({s["template"] for s in conv.manifest["services"].values()}, set(cached))
        try:
            with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}):
                res = M.reconcile_manifest(org, M.parse_manifest(render_manifest(conv, "compose.yml")))
            self.assertEqual(res["status"], "ACTIVE", json.dumps(res, indent=1))
            rows = _rows("SELECT service_id, template_type, name, connection_uri_enc FROM managed_services WHERE org_id = ?", (org,))
            self.assertEqual({r["template_type"] for r in rows}, set(cached))
            for row in rows:
                uri = urlsplit(decrypt_secret_payload(row["connection_uri_enc"])["uri"])
                argv = cached[row["template_type"]][1](uri, uri.path.lstrip("/"))
                name = f"fereld-svc-{row['service_id']}"
                self.assertEqual(_docker("restart", name, timeout=60).returncode, 0)
                self.assertTrue(HostingPlatform._managed_service_ready(name, row["template_type"], None), row["template_type"])
                visible = _docker("top", name).stdout + _docker("inspect", "--format", "{{.Path}} {{.Args}}", name).stdout
                self.assertNotIn(uri.password, visible, row["template_type"])
                # No retry loop: provisioning only reports RUNNING once a real login succeeded.
                proc = _docker("exec", name, *argv, timeout=30)
                out = proc.returncode == 0 and proc.stdout.strip().splitlines()[-1]
                self.assertIn(out, ("1", "PONG"), f"{row['template_type']}: {_docker('logs', '--tail', '5', name).stderr}")
        finally:
            for row in _rows("SELECT service_id FROM managed_services WHERE org_id = ?", (org,)):
                _docker("rm", "-f", f"fereld-svc-{row['service_id']}")
                _docker("volume", "rm", "-f", f"fereld-svc-{row['service_id']}-data")
            self.assertTrue(HostingPlatform.remove_network_if_empty(M.stack_network_name(org, f"compose-db-{run}")))

    def test_image_that_cannot_be_pulled_fails_the_deploy_clearly(self):
        org = Database.create_organization(f"compose-pull-{uuid.uuid4().hex[:8]}")["org_id"]
        raw = "version: '1'\nname: pull-fail\nservices:\n  web:\n    image: localhost:1/fereld-missing:none\n"
        try:
            with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}):
                with self.assertRaises(M.ManifestApplyError) as ctx:
                    M.reconcile_manifest(org, M.parse_manifest(raw))
            self.assertIn("is not available locally and could not be pulled", str(ctx.exception))
            self.assertEqual(ctx.exception.report["failed_component"], "web")
        finally:
            for row in _rows("SELECT app_id FROM hosted_apps WHERE org_id = ?", (org,)):
                for name in manifest_runtime._find_app_containers(row["app_id"]):
                    _docker("rm", "-f", name)


if __name__ == "__main__":
    unittest.main()
