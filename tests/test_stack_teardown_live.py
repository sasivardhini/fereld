"""Stack teardown and standalone managed services against real Docker.

Skips when Docker (or the cached python:3.10-slim / redis:7-alpine images) is not available, unless
FERELD_REQUIRE_LIVE_DOCKER=1. Removes only the containers, volumes and networks it created (by name).
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "sdk"))
sys.path.insert(0, str(ROOT))

from control_plane import manifest as M  # noqa: E402
from control_plane import manifest_runtime  # noqa: E402
from control_plane.database import Database  # noqa: E402
from control_plane.hosting import HostingPlatform  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402
from tests.test_manifest_drift import _rows  # noqa: E402

BASE_IMAGES = ("python:3.10-slim", "redis:7-alpine")
HEALTH = ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/')"]


def _docker(*args, check=False, timeout=120):
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check, timeout=timeout)


def _exists(kind, name):
    return _docker(kind, "inspect", name, timeout=20).returncode == 0


def _running(name):
    return _docker("inspect", "--format", "{{.State.Running}}", name).stdout.strip() == "true"


def _stack_yaml(stack):
    app = (f"    image: python:3.10-slim\n    port: 8080\n    command: [python, -m, http.server, '8080']\n"
           f"    healthcheck:\n      test: {json.dumps(HEALTH)}\n      interval: 1s\n      timeout: 3s\n      retries: 30\n")
    return (f"version: '1'\nname: {stack}\nservices:\n  db:\n    template: redis\n"
            f"  web:\n{app}  files:\n{app}    volumes: [{{volume: uploads, target: /data}}]\n")


def _redis_cli(container, password, *cmd):
    return _docker("exec", "-e", f"REDISCLI_AUTH={password}", container, "redis-cli", *cmd).stdout.strip()


class _LiveBase(IsolatedDatabaseTestCase):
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
        self.run_id = uuid.uuid4().hex[:8]
        self.org = Database.create_organization(f"td-live-{self.run_id}")["org_id"]
        self.admin = {"org_id": self.org, "role": "admin", "key_id": "live-admin"}
        self.member = {"org_id": self.org, "role": "member", "key_id": "live-member"}
        self.env = patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker", "no_proxy": "127.0.0.1,localhost"})
        self.env.start()
        self.extra_volumes = []
        self.extra_networks = [HostingPlatform.org_network_name(self.org)]

    def tearDown(self):
        if hasattr(self, "env"):
            try:
                self._cleanup()  # needs the isolated DB, so before super().tearDown()
            finally:
                self.env.stop()
        super().tearDown()

    def app_containers(self):
        names = []
        for row in _rows("SELECT app_id FROM hosted_apps WHERE org_id = ?", (self.org,)):
            names += manifest_runtime._find_app_containers(row["app_id"])
        return names

    def _cleanup(self):
        for name in self.app_containers():
            _docker("rm", "-f", name)
        for row in _rows("SELECT service_id FROM managed_services WHERE org_id = ?", (self.org,)):
            _docker("rm", "-f", f"fereld-svc-{row['service_id']}")
            _docker("volume", "rm", "-f", f"fereld-svc-{row['service_id']}-data")
        for vol in self.extra_volumes:
            _docker("volume", "rm", "-f", vol)
        for net in self.extra_networks:
            _docker("network", "rm", net)


class LiveStackTeardownTests(_LiveBase):
    def test_teardown_keeps_data_redeploy_readopts_and_delete_data_removes_everything(self):
        from fastapi import HTTPException

        from control_plane.routes.hosting import (
            ManifestApplyReq,
            ManifestTeardownReq,
            apply_manifest_route,
            manifest_drift_route,
            teardown_manifest_route,
        )

        stack = f"td-live-{self.run_id}"
        network = M.stack_network_name(self.org, stack)
        uploads = M.stack_volume_name(self.org, stack, "uploads")
        self.extra_volumes.append(uploads)
        self.extra_networks.append(network)
        yaml_text = _stack_yaml(stack)

        res = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_text), auth=self.member))
        self.assertEqual(res["status"], "ACTIVE", json.dumps(res, indent=1))
        svc = res["services"]
        db = f"fereld-svc-{svc['db']['service_id']}"
        db_volume = f"{db}-data"
        web = manifest_runtime._find_app_containers(svc["web"]["app_id"])
        files = manifest_runtime._find_app_containers(svc["files"]["app_id"])
        self.assertEqual((len(web), len(files)), (1, 1))
        password = urlsplit(M.managed_service_connection(self.org, stack, "db")["uri"]).password
        self.assertEqual(_redis_cli(db, password, "SET", "survives", "yes"), "OK")
        self.assertEqual(_redis_cli(db, password, "SAVE"), "OK")
        _docker("exec", files[0], "sh", "-c", "echo kept > /data/f.txt", check=True)

        # 1. Default teardown: the stateless app is gone; the database, the app with a volume and every volume stay.
        td = asyncio.run(teardown_manifest_route(stack, auth=self.admin))
        self.assertEqual(td["removed_services"], ["web"])
        self.assertEqual(td["retained_services"], ["db", "files"])
        self.assertEqual(set(td["retained_volumes"]), {db_volume, uploads})
        self.assertFalse(td["network_removed"])  # db and files are still attached
        self.assertFalse(_exists("container", web[0]))
        self.assertTrue(_running(db) and _running(files[0]))
        self.assertTrue(_exists("volume", db_volume) and _exists("volume", uploads))
        self.assertTrue(_exists("network", network))
        rep = asyncio.run(manifest_drift_route(stack, auth=self.member))
        self.assertEqual(rep["status"], "TORN_DOWN")
        self.assertEqual(sorted(c["component"] for c in rep["retained_services"]), ["db", "files"])

        # 2. Re-running is idempotent; delete_data without the stack name is refused.
        again = asyncio.run(teardown_manifest_route(stack, auth=self.admin))
        self.assertTrue(again["already_torn_down"])
        self.assertEqual(again["retained_services"], ["db", "files"])
        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(teardown_manifest_route(stack, delete_data=True, auth=self.admin))
        self.assertEqual(ctx.exception.status_code, 400)
        self.assertTrue(_running(db))

        # 3. Redeploy re-adopts the retained database and app (same containers, same data); web comes back.
        res2 = asyncio.run(apply_manifest_route(ManifestApplyReq(yaml_content=yaml_text), auth=self.member))
        self.assertEqual(res2["status"], "ACTIVE", json.dumps(res2, indent=1))
        self.assertEqual(sorted(res2["readopted"]), ["db", "files"])
        self.assertEqual(res2["services"]["db"]["service_id"], svc["db"]["service_id"])
        self.assertEqual(manifest_runtime._find_app_containers(svc["files"]["app_id"]), files)
        self.assertEqual(_redis_cli(db, password, "GET", "survives"), "yes")
        self.assertEqual(_docker("exec", files[0], "cat", "/data/f.txt").stdout.strip(), "kept")
        new_web = manifest_runtime._find_app_containers(res2["services"]["web"]["app_id"])
        self.assertEqual(len(new_web), 1)
        self.assertTrue(_running(new_web[0]))
        self.assertEqual(asyncio.run(manifest_drift_route(stack, auth=self.member))["status"], "ACTIVE")

        # 4. --delete-data with the confirmation removes every container, volume and the network.
        gone = asyncio.run(teardown_manifest_route(stack, req=ManifestTeardownReq(delete_data=True, confirm=stack), auth=self.admin))
        self.assertEqual(gone["errors"], [])
        self.assertEqual(gone["removed_services"], ["web"])
        self.assertEqual(gone["deleted_data_services"], ["db", "files"])
        self.assertEqual(set(gone["deleted_volumes"]), {db_volume, uploads})
        self.assertTrue(gone["network_removed"])
        for name in (db, files[0], new_web[0]):
            self.assertFalse(_exists("container", name), name)
        for vol in (db_volume, uploads):
            self.assertFalse(_exists("volume", vol), vol)
        self.assertFalse(_exists("network", network))
        audits = _rows("SELECT status FROM audit_logs WHERE org_id = ? AND action = 'MANIFEST_TEARDOWN' ORDER BY id", (self.org,))
        self.assertEqual([a["status"] for a in audits], ["ALLOWED", "ALLOWED", "REJECTED", "ALLOWED"])


class LiveStandaloneServiceTests(_LiveBase):
    def test_standalone_service_is_reachable_from_a_deployed_app_by_alias(self):
        from control_plane.routes.hosting import ServiceProvisionReq, provision_service, service_connection_route

        prj = HostingPlatform.create_project(self.org, "standalone")
        svc = asyncio.run(provision_service(
            ServiceProvisionReq(project_id=prj["project_id"], env_id=prj["default_env_id"], template_type="redis", name="cache"),
            auth=self.member))
        self.assertEqual(svc["status"], "RUNNING", svc)
        container = f"fereld-svc-{svc['service_id']}"
        org_net = HostingPlatform.org_network_name(self.org)
        aliases = json.loads(_docker("inspect", "--format", f"{{{{json (index .NetworkSettings.Networks \"{org_net}\").Aliases}}}}",
                                     container).stdout)
        self.assertEqual(set(aliases) & {"cache", f"cache.{self.org}.internal"}, {"cache", f"cache.{self.org}.internal"})

        conn = asyncio.run(service_connection_route(svc["service_id"], auth=self.member))
        self.assertEqual((conn["scope"], conn["host"], conn["network"]), ("org", "cache", org_net))
        self.assertTrue(conn["host_uri"].startswith("redis://default:"))

        app = HostingPlatform.create_app(self.org, prj["project_id"], prj["default_env_id"], "client", port=8080)
        hc = {"cmd": "python -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/')\"",
              "interval": "1s", "timeout": "3s", "retries": 30}
        dep = HostingPlatform.deploy_app(app["app_id"], self.org, "live", "python:3.10-slim",
                                         run_options={"command": ["python", "-m", "http.server", "8080"], "healthcheck": hc,
                                                      "health_timeout": 60})
        self.assertEqual(dep["status"], "ACTIVE", dep)
        client = manifest_runtime._find_app_containers(app["app_id"])[0]

        probe = (
            "import socket, sys\n"
            "from urllib.parse import urlsplit\n"
            "u = urlsplit(sys.argv[1])\n"
            "s = socket.create_connection((u.hostname, u.port), timeout=5)\n"
            "s.sendall(f'AUTH {u.username} {u.password}\\r\\nPING\\r\\n'.encode())\n"
            "data = b''\n"
            "while data.count(b'\\r\\n') < 2:\n"
            "    data += s.recv(64)\n"
            "print(data.decode().split())\n"
        )
        deadline = time.time() + 30
        out = None
        while time.time() < deadline:
            res = _docker("exec", client, "python", "-c", probe, conn["uri"])
            out = res.stdout.strip() or res.stderr.strip()
            if res.returncode == 0:
                break
            time.sleep(1)
        self.assertEqual(out, "['+OK', '+PONG']")
        res = _docker("exec", client, "python", "-c", probe, conn["internal_uri"])
        self.assertEqual(res.stdout.strip(), "['+OK', '+PONG']", res.stderr)
        res = _docker("exec", client, "python", "-c", probe, conn["uri"].replace(urlsplit(conn["uri"]).password, "wrong"))
        self.assertNotIn("+PONG", res.stdout)


if __name__ == "__main__":
    unittest.main()
