import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.build_runner import build_image_plan, run_build_if_available


from tests._isolated_db import IsolatedDatabaseTestCase


class HostingDeployTests(IsolatedDatabaseTestCase):
    def test_build_runner_plans_and_subprocess_execution(self):
        self.assertIn("compose", build_image_plan(repo_dir="/tmp/app", image_tag="app:v1", build_type="compose"))
        self.assertIn("pack", build_image_plan(repo_dir="/tmp/app", image_tag="app:v1", build_type="buildpacks"))
        with self.assertRaises(ValueError):
            build_image_plan(repo_dir="/tmp/app", image_tag="app:v1", build_type="unknown")

        fake_proc = MagicMock()
        fake_proc.poll.return_value = 0
        fake_proc.returncode = 0
        fake_proc.stdout.read.side_effect = ["built ok", ""]
        fake_proc.stderr.read.return_value = ""
        with patch("control_plane.build_runner.shutil.which", return_value="/usr/bin/docker"), patch(
            "control_plane.build_runner.subprocess.Popen",
            return_value=fake_proc,
        ):
            res = run_build_if_available(repo_dir="/tmp/app", image_tag="app:v1", build_type="dockerfile")
            self.assertEqual(res["status"], "SUCCEEDED")

    def test_hosting_digest_fail_closed_rollback_runner_webhook_and_managed_svc(self):
        from control_plane.hosting import HostingPlatform
        from control_plane.routes import hosting as hosting_routes
        from control_plane.durable_scheduler import DurableScheduler

        prj = HostingPlatform.create_project("org-audit", "p1")
        app = HostingPlatform.create_app(
            "org-audit",
            prj["project_id"],
            prj["default_env_id"],
            "web-api",
            git_url="https://github.com/org/web-api",
            git_branch="main",
        )
        # Missing digest + no docker binary must fail closed (never fabricate synthetic sha256)
        with patch("control_plane.hosting_containers.shutil.which", return_value=None):
            with self.assertRaises(ValueError):
                HostingPlatform.deploy_app(app["app_id"], "org-audit", "c1", "api:v1")

        # Failed container launch must mark deployment FAILED, not RUNNING
        failed_dep = HostingPlatform.deploy_app(
            app["app_id"], "org-audit", "c1", "api:v1", image_digest="sha256:aaa", deploy_runner=lambda _ctx: False
        )
        self.assertEqual(failed_dep["status"], "FAILED")

        # Successful deploy + rollback redeployment via route handler (no argument conflict)
        ok_dep = HostingPlatform.deploy_app(
            app["app_id"], "org-audit", "c1", "api:v1", image_digest="sha256:aaa", deploy_runner=lambda _ctx: True
        )
        self.assertEqual(ok_dep["status"], "ACTIVE")

        import asyncio
        # Route fails closed (500) when no container runtime is configured
        with self.assertRaises(Exception):
            asyncio.run(
                hosting_routes.rollback_app(
                    app["app_id"],
                    hosting_routes.RollbackReq(target_deployment_id=ok_dep["deployment_id"]),
                    {"org_id": "org-audit"},
                )
            )
        # Route succeeds when runtime (docker) is configured and healthcheck passes
        with (
            patch("control_plane.hosting_containers.shutil.which", side_effect=lambda b: "/usr/bin/docker" if b == "docker" else None),
            patch(
                "control_plane.hosting_containers.subprocess.run",
                side_effect=[
                    MagicMock(returncode=0, stdout="", stderr=""),  # _immutable_image_ref inspect
                    MagicMock(returncode=0, stdout="cid_rb\n", stderr=""),
                    MagicMock(returncode=0, stdout="127.0.0.1:49150\n", stderr=""),
                    MagicMock(returncode=0, stdout="", stderr=""),
                ],
            ),
            patch("control_plane.hosting.HostingPlatform._verify_container_health", return_value=True),
            patch("control_plane.hosting.HostingPlatform.ensure_network"),  # the org network
            patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}),
        ):
            rb_res = asyncio.run(
                hosting_routes.rollback_app(
                    app["app_id"],
                    hosting_routes.RollbackReq(target_deployment_id=ok_dep["deployment_id"]),
                    {"org_id": "org-audit"},
                )
            )
            self.assertEqual(rb_res["active_image_digest"], "sha256:aaa")

        # Rollback runner failure must raise RuntimeError rather than silently updating DB
        with self.assertRaises(RuntimeError):
            HostingPlatform.rollback_app(
                app["app_id"], "org-audit", ok_dep["deployment_id"], deploy_runner=lambda _ctx: False
            )

        # Managed service without runtime must NOT report RUNNING
        svc_pending = HostingPlatform.provision_managed_service(
            "org-audit", prj["project_id"], prj["default_env_id"], "postgres", "db-pending"
        )
        self.assertEqual(svc_pending["status"], "PENDING_PROVISION")
        svc_running = HostingPlatform.provision_managed_service(
            "org-audit", prj["project_id"], prj["default_env_id"], "redis", "cache-live", launch_runner=lambda _ctx: True
        )
        self.assertEqual(svc_running["status"], "RUNNING")

        # GitHub webhook trigger enqueues durable deployment task; compute workers CANNOT steal hosting.deploy jobs!
        triggered = HostingPlatform.trigger_webhook_deployments(
            "push",
            {"ref": "refs/heads/main", "after": "deadbeef", "repository": {"html_url": "https://github.com/org/web-api"}},
        )
        self.assertEqual(len(triggered), 1)
        self.assertIsNone(DurableScheduler.claim_next_task_for_worker("w-compute"))

        # Exercise OCI digest resolution & FERELD_HOSTING_RUNTIME=docker paths via mocked docker binary
        # Gateway config switch writes complete multi-app Caddyfile atomically & rolls back on reload failure
        gw_cfg_path = Path(self._tmp.name) / "Caddyfile"
        routes_json_path = Path(f"{gw_cfg_path}.routes.json")
        routes_json_path.write_text(json.dumps({"other.example.com": {"domain": "other.example.com", "upstream": "127.0.0.1:9999", "health_uri": "/health"}}))
        gw_cfg_path.write_text("other.example.com {\n  reverse_proxy 127.0.0.1:9999\n}\n")
        with (
            patch("control_plane.hosting_containers.shutil.which", side_effect=lambda b: "/usr/bin/docker" if b == "docker" else None),
            patch(
                "control_plane.hosting_containers.subprocess.run",
                side_effect=[
                    MagicMock(returncode=0, stdout="api@sha256:realoci123\n", stderr=""),
                    MagicMock(returncode=0, stdout="", stderr=""),  # _immutable_image_ref inspect
                    MagicMock(returncode=0, stdout="cid1\n", stderr=""),  # docker run
                    MagicMock(returncode=0, stdout="127.0.0.1:49152\n", stderr=""),  # docker port
                    MagicMock(returncode=0, stdout="", stderr=""),  # docker ps -a (retire old)
                    MagicMock(returncode=0, stdout="", stderr=""),  # _immutable_image_ref inspect (rollback)
                    MagicMock(returncode=0, stdout="cid2\n", stderr=""),  # rollback docker run
                    MagicMock(returncode=0, stdout="127.0.0.1:49153\n", stderr=""),  # rollback docker port
                    MagicMock(returncode=0, stdout="", stderr=""),  # rollback ps -a
                    MagicMock(returncode=0, stdout="[]", stderr=""),  # svc image already local (ensure_image)
                    MagicMock(returncode=0, stdout="cid3\n", stderr=""),  # svc docker run
                    MagicMock(returncode=0, stdout="127.0.0.1:49154\n", stderr=""),  # svc docker port
                ],
            ),
            patch("control_plane.hosting.HostingPlatform._verify_container_health", return_value=True),
            patch("control_plane.hosting.HostingPlatform._managed_service_ready", return_value=True),
            patch("control_plane.hosting.HostingPlatform.ensure_network"),  # the org network
            patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker", "FERELD_GATEWAY_CONFIG_PATH": str(gw_cfg_path)}),
        ):
            docker_dep = HostingPlatform.deploy_app(app["app_id"], "org-audit", "c2", "api:v2")
            self.assertEqual(docker_dep["image_digest"], "sha256:realoci123")
            self.assertTrue(gw_cfg_path.exists())
            gw_text = gw_cfg_path.read_text()
            self.assertIn("127.0.0.1:49152", gw_text)
            self.assertIn("other.example.com", gw_text)
            rb_docker = HostingPlatform.rollback_app(app["app_id"], "org-audit", docker_dep["deployment_id"])
            self.assertEqual(rb_docker["status"], "RUNNING")
            svc_docker = HostingPlatform.provision_managed_service(
                "org-audit", prj["project_id"], prj["default_env_id"], "redis", "cache-docker"
            )
            self.assertEqual(svc_docker["status"], "RUNNING")

        # Gateway reload failure AND reload timeout MUST restore previous Caddyfile and raise RuntimeError
        prev_gw = gw_cfg_path.read_text()
        with (
            patch("control_plane.hosting_containers.subprocess.run", return_value=MagicMock(returncode=1, stderr="caddy reload failed")),
            patch.dict(os.environ, {"FERELD_GATEWAY_CONFIG_PATH": str(gw_cfg_path), "FERELD_GATEWAY_RELOAD_CMD": "caddy reload"}),
        ):
            with self.assertRaises(RuntimeError):
                HostingPlatform._switch_gateway_traffic(app, "cand", 49999)
        self.assertEqual(gw_cfg_path.read_text(), prev_gw)

        with (
            patch("control_plane.hosting_containers.subprocess.run", side_effect=subprocess.TimeoutExpired("caddy", 15)),
            patch.dict(os.environ, {"FERELD_GATEWAY_CONFIG_PATH": str(gw_cfg_path), "FERELD_GATEWAY_RELOAD_CMD": "caddy reload"}),
        ):
            with self.assertRaises(RuntimeError):
                HostingPlatform._switch_gateway_traffic(app, "cand", 49998)
        self.assertEqual(gw_cfg_path.read_text(), prev_gw)

        with (
            patch("control_plane.hosting_containers.shutil.which", return_value="/usr/bin/caddy"),
            patch("control_plane.hosting_containers.subprocess.run", return_value=MagicMock(returncode=1, stderr="invalid caddyfile")),
            patch.dict(os.environ, {"FERELD_GATEWAY_CONFIG_PATH": str(gw_cfg_path), "FERELD_GATEWAY_RELOAD_CMD": ""}),
        ):
            with self.assertRaises(RuntimeError):
                HostingPlatform._switch_gateway_traffic(app, "cand", 49997)
        self.assertEqual(gw_cfg_path.read_text(), prev_gw)

        with patch.dict(os.environ, {"FERELD_GATEWAY_CONFIG_PATH": "", "FERELD_GATEWAY_REQUIRE": "1"}):
            with self.assertRaises(RuntimeError):
                HostingPlatform._switch_gateway_traffic(app, "cand", 49996)

        # Concurrent gateway updates from two different apps preserve both routes under distributed lock
        import concurrent.futures
        app2 = HostingPlatform.create_app("org-audit", prj["project_id"], prj["default_env_id"], "web-api-2")
        with patch.dict(os.environ, {"FERELD_GATEWAY_CONFIG_PATH": str(gw_cfg_path), "FERELD_GATEWAY_RELOAD_CMD": ""}):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as ex:
                f1 = ex.submit(HostingPlatform._switch_gateway_traffic, app, "cand-1", 49101)
                f2 = ex.submit(HostingPlatform._switch_gateway_traffic, app2, "cand-2", 49102)
                f1.result()
                f2.result()
        merged_gw = gw_cfg_path.read_text()
        self.assertIn("127.0.0.1:49101", merged_gw)
        self.assertIn("127.0.0.1:49102", merged_gw)

        # Directly verify _verify_container_health (HTTP + TCP) & _retire_other_app_containers
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        class _HealthHandler(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                return

        hsrv = HTTPServer(("127.0.0.1", 0), _HealthHandler)
        ht = threading.Thread(target=hsrv.serve_forever, daemon=True)
        ht.start()
        prev_np = os.environ.get("no_proxy")
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        try:
            self.assertTrue(HostingPlatform._verify_container_health(hsrv.server_address[1], "/health", timeout=2.0))
            self.assertTrue(HostingPlatform._verify_container_health(hsrv.server_address[1], "", timeout=2.0))
            self.assertFalse(HostingPlatform._verify_container_health(None, "/health", timeout=0.1))
        finally:
            if prev_np is None:
                os.environ.pop("no_proxy", None)
            else:
                os.environ["no_proxy"] = prev_np
            hsrv.shutdown()
            hsrv.server_close()

        with (
            patch("control_plane.hosting_containers.shutil.which", side_effect=lambda b: "/usr/bin/docker" if b == "docker" else None),
            patch(
                "control_plane.hosting_containers.subprocess.run",
                side_effect=[
                    MagicMock(returncode=0, stdout=f"fereld-app-{app['app_id']}-old\nfereld-app-{app['app_id']}-new\n", stderr=""),
                    MagicMock(returncode=0, stdout="", stderr=""),
                ],
            ),
        ):
            HostingPlatform._retire_other_app_containers(app["app_id"], f"fereld-app-{app['app_id']}-new")

        # Exercise postgres/mysql/mongodb/minio managed service credential wiring
        for tpl_name in ("postgres", "mysql", "mongodb", "minio"):
            svc_t = HostingPlatform.provision_managed_service(
                "org-audit", prj["project_id"], prj["default_env_id"], tpl_name, f"svc-{tpl_name}", launch_runner=lambda _c: True
            )
            self.assertEqual(svc_t["status"], "RUNNING")

        # Execute webhook deployment task through durable executor against a real local git repo (exact commit SHA!)
        repo_dir = Path(self._tmp.name) / "git_src"
        repo_dir.mkdir()
        subprocess.run(["git", "init", "-b", "main", str(repo_dir)], check=True, capture_output=True)
        subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "ci@fereld.local"], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "CI"], check=True)
        (repo_dir / "Dockerfile").write_text("FROM scratch\n")
        subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "c1"], check=True, capture_output=True)
        sha1 = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()
        (repo_dir / "Dockerfile").write_text("FROM alpine:latest\n")
        subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "c2"], check=True, capture_output=True)

        local_git = patch.dict(os.environ, {"FERELD_ALLOW_LOCAL_GIT": "1"})
        local_git.start()
        self.addCleanup(local_git.stop)
        app_git = HostingPlatform.create_app(
            "org-audit", prj["project_id"], prj["default_env_id"], "git-exact", git_url=str(repo_dir), git_branch="main"
        )
        with (
            patch.object(HostingPlatform, "resolve_oci_image_digest", return_value="sha256:whbuild123"),
            patch("control_plane.build_runner.run_build_if_available", return_value={"status": "SUCCEEDED"}),
        ):
            wh_dep = HostingPlatform.execute_webhook_deploy_task(
                {"app_id": app_git["app_id"], "commit_sha": sha1, "branch": "main"},
                "org-audit",
                deploy_runner=lambda ctx: ctx["image_tag"] == f"fereld/git-exact:{sha1[:12]}",
            )
            self.assertEqual(wh_dep["status"], "ACTIVE")

        # Distributed per-app deployment lock must reject concurrent deploy on another replica
        from control_plane.ha_coordinator import HACoordinator
        HACoordinator.try_acquire_or_renew_lease(f"app_deploy:{app_git['app_id']}", holder_id="other-replica", ttl_seconds=60.0)
        try:
            with self.assertRaises(RuntimeError):
                HostingPlatform.deploy_app(
                    app_git["app_id"], "org-audit", "c-lock", "api:v9", image_digest="sha256:999", deploy_runner=lambda _c: True
                )
        finally:
            HACoordinator.release_lease(f"app_deploy:{app_git['app_id']}", holder_id="other-replica")

        # Generic compute lease reclamation MUST NOT touch expired hosting.deploy tasks
        from control_plane.db_backend import db_transaction
        with db_transaction(immediate=True) as (_c, cur):
            cur.execute(
                """
                INSERT INTO tasks (task_id, org_id, app_name, function_name, status, lease_owner, lease_expires_at, created_at, invocation_json)
                VALUES ('depjob-expired-1', 'org-audit', 'hosting.deploy', 'deploy_from_webhook', 'RUNNING', 'dead-cp', ?, ?, ?)
                """,
                (time.time() - 5.0, time.time() - 20.0, json.dumps({"app_id": app_git["app_id"], "commit_sha": sha1, "branch": "main"})),
            )
        comp_rec = DurableScheduler.reclaim_expired_leases()
        self.assertEqual(comp_rec["failed"], [])
        self.assertEqual(comp_rec["requeued"], [])

        # Process queued + expired webhook deployment jobs end-to-end via HostingPlatform.process_pending_webhook_deployments
        trig2 = HostingPlatform.trigger_webhook_deployments(
            "push",
            {"ref": "refs/heads/main", "after": sha1, "repository": {"html_url": str(repo_dir)}},
        )
        self.assertEqual(len(trig2), 1)
        with (
            patch.object(HostingPlatform, "resolve_oci_image_digest", return_value="sha256:whproc123"),
            patch("control_plane.build_runner.run_build_if_available", return_value={"status": "SUCCEEDED"}),
        ):
            done_cnt = HostingPlatform.process_pending_webhook_deployments(limit=5, deploy_runner=lambda _c: True)
            self.assertEqual(done_cnt, 3)

        # Build failure MUST abort webhook deployment (never deploy stale image)
        with patch("control_plane.build_runner.run_build_if_available", return_value={"status": "FAILED", "stderr": "syntax error"}):
            with self.assertRaises(RuntimeError):
                HostingPlatform.execute_webhook_deploy_task(
                    {"app_id": app_git["app_id"], "commit_sha": sha1, "branch": "main"},
                    "org-audit",
                    deploy_runner=lambda _ctx: True,
                )

        # Local Docker image ID vs Registry OCI manifest digest
        with (
            patch("control_plane.hosting_containers.shutil.which", side_effect=lambda b: "/usr/bin/docker" if b == "docker" else None),
            patch("control_plane.hosting_containers.subprocess.run", return_value=MagicMock(returncode=0, stdout="sha256:localid999\n")),
        ):
            self.assertEqual(HostingPlatform._immutable_image_ref("myimg:v1", "sha256:localid999"), "sha256:localid999")
            self.assertEqual(HostingPlatform._immutable_image_ref("myimg:v1", "sha256:ocimanifest"), "myimg@sha256:ocimanifest")

    def test_live_docker_hosting_deploy_healthcheck_and_rollback(self):
        import re
        import shutil
        import urllib.request
        import uuid
        import socket
        require_live = os.getenv("FERELD_REQUIRE_LIVE_DOCKER", "").strip() == "1"
        if not shutil.which("docker"):
            if require_live:
                self.fail("docker CLI required when FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("docker CLI not installed")
        info = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=10)
        if info.returncode != 0:
            if require_live:
                self.fail(f"Docker daemon required when FERELD_REQUIRE_LIVE_DOCKER=1: {info.stderr}")
            self.skipTest("Docker daemon not running")
        has_base = subprocess.run(["docker", "image", "inspect", "python:3.10-slim"], capture_output=True, timeout=10)
        if has_base.returncode != 0:
            if require_live:
                self.fail("python:3.10-slim base image required when FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("python:3.10-slim base image not cached locally")

        from control_plane.hosting import HostingPlatform

        tag_v1 = f"fereld-live-test:{uuid.uuid4().hex[:8]}-v1"
        tag_v2 = f"fereld-live-test:{uuid.uuid4().hex[:8]}-v2"
        build_dir = Path(self._tmp.name) / "live_docker_app"
        build_dir.mkdir()
        (build_dir / "Dockerfile").write_text(
            "FROM python:3.10-slim\nRUN echo v1 > /tmp/ver.txt && ln -s /tmp/ver.txt /tmp/v1.txt\nWORKDIR /tmp\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n"
        )
        subprocess.run(["docker", "build", "-t", tag_v1, str(build_dir)], check=True, capture_output=True, timeout=60)
        (build_dir / "Dockerfile").write_text(
            "FROM python:3.10-slim\nRUN echo v2 > /tmp/ver.txt && ln -s /tmp/ver.txt /tmp/v2.txt\nWORKDIR /tmp\nCMD [\"python\", \"-m\", \"http.server\", \"8080\"]\n"
        )
        subprocess.run(["docker", "build", "-t", tag_v2, str(build_dir)], check=True, capture_output=True, timeout=60)

        prj = HostingPlatform.create_project("org-live-dkr", "live-proj")
        app = HostingPlatform.create_app(
            "org-live-dkr",
            prj["project_id"],
            prj["default_env_id"],
            "live-http",
            port=8080,
            healthcheck_path="/",
            custom_domain="live-http.fereld.local",
        )
        gw_cfg = Path(self._tmp.name) / "live_Caddyfile"
        proxy_cfg = Path(self._tmp.name) / "proxy_Caddyfile"
        # App containers publish on the host's 127.0.0.1. On Linux a bridged Caddy container cannot reach the
        # host loopback, so Caddy runs with host networking on a free port; Docker Desktop forwards
        # host.docker.internal to the host loopback, so there Caddy stays bridged.
        linux_host_net = sys.platform.startswith("linux")
        caddy_listen = 80
        if linux_host_net:
            with socket.socket() as _s:
                _s.bind(("127.0.0.1", 0))
                caddy_listen = _s.getsockname()[1]
        proxy_cfg.write_text(f":{caddy_listen} {{\n  respond \"booting\" 503\n}}\n")
        caddy_name = f"fereld-live-caddy-{uuid.uuid4().hex[:8]}"
        has_caddy_img = subprocess.run(["docker", "image", "inspect", "caddy:2-alpine"], capture_output=True, timeout=10).returncode == 0
        caddy_port = None
        if has_caddy_img:
            net_args = ["--network=host"] if linux_host_net else ["--add-host=host.docker.internal:host-gateway", "-p", "127.0.0.1::80"]
            subprocess.run(
                [
                    "docker", "run", "-d", "--name", caddy_name,
                    *net_args,
                    "-v", f"{proxy_cfg}:/etc/caddy/Caddyfile",
                    "caddy:2-alpine",
                ],
                check=True,
                capture_output=True,
                timeout=30,
            )
            if linux_host_net:
                caddy_port = caddy_listen
            else:
                p_out = subprocess.check_output(["docker", "port", caddy_name, "80"], text=True).strip().splitlines()[-1]
                caddy_port = int(p_out.rsplit(":", 1)[1])

        def _sync_and_verify_caddy(expected_file: str) -> None:
            if not caddy_port:
                return
            rendered = gw_cfg.read_text().replace("live-http.fereld.local", f"http://live-http.fereld.local:{caddy_listen}")
            if not linux_host_net:
                rendered = rendered.replace("127.0.0.1:", "host.docker.internal:")
            proxy_cfg.write_text(rendered)
            subprocess.run(["docker", "exec", caddy_name, "caddy", "reload", "--config", "/etc/caddy/Caddyfile"], check=True, capture_output=True, timeout=15)
            for _ in range(15):
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{caddy_port}/{expected_file}",
                        headers={"Host": "live-http.fereld.local"},
                    )
                    with urllib.request.urlopen(req, timeout=3) as resp:
                        if resp.status == 200:
                            return
                except Exception:
                    time.sleep(0.2)
            self.fail(f"Live Caddy proxy did not route /{expected_file} -> 200")

        prev_np = os.environ.get("no_proxy")
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        try:
            with patch.dict(
                os.environ,
                {"FERELD_HOSTING_RUNTIME": "docker", "FERELD_GATEWAY_CONFIG_PATH": str(gw_cfg)},
            ):
                d1 = HostingPlatform.deploy_app(app["app_id"], "org-live-dkr", "sha-live-1", tag_v1)
                self.assertEqual(d1["status"], "ACTIVE")
                self.assertTrue(d1["image_digest"].startswith("sha256:"))
                cfg1 = gw_cfg.read_text()
                self.assertIn("live-http.fereld.local", cfg1)
                m1 = re.search(r"reverse_proxy\s+(127\.0\.0\.1:\d+)", cfg1)
                self.assertIsNotNone(m1)
                with urllib.request.urlopen(f"http://{m1.group(1)}/", timeout=5) as resp1:
                    self.assertEqual(resp1.status, 200)
                _sync_and_verify_caddy("v1.txt")

                # Second live deployment must retire d1 container, update Caddyfile upstream, and serve v2 through Caddy
                d2 = HostingPlatform.deploy_app(app["app_id"], "org-live-dkr", "sha-live-2", tag_v2)
                self.assertEqual(d2["status"], "ACTIVE")
                cfg2 = gw_cfg.read_text()
                m2 = re.search(r"reverse_proxy\s+(127\.0\.0\.1:\d+)", cfg2)
                self.assertIsNotNone(m2)
                self.assertNotEqual(m1.group(1), m2.group(1))
                with urllib.request.urlopen(f"http://{m2.group(1)}/", timeout=5) as resp2:
                    self.assertEqual(resp2.status, 200)
                _sync_and_verify_caddy("v2.txt")

                # Live rollback to d1's immutable image digest and verify v1 traffic through Caddy
                rb = HostingPlatform.rollback_app(app["app_id"], "org-live-dkr", d1["deployment_id"])
                self.assertEqual(rb["status"], "RUNNING")
                self.assertEqual(rb["active_image_digest"], d1["image_digest"])
                cfg3 = gw_cfg.read_text()
                m3 = re.search(r"reverse_proxy\s+(127\.0\.0\.1:\d+)", cfg3)
                self.assertIsNotNone(m3)
                with urllib.request.urlopen(f"http://{m3.group(1)}/", timeout=5) as resp3:
                    self.assertEqual(resp3.status, 200)
                _sync_and_verify_caddy("v1.txt")
        finally:
            if caddy_port:
                subprocess.run(["docker", "rm", "-f", caddy_name], capture_output=True)
            if prev_np is None:
                os.environ.pop("no_proxy", None)
            else:
                os.environ["no_proxy"] = prev_np
            # Cleanup live containers and test images
            ps = subprocess.run(["docker", "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True)
            for cname in (ps.stdout or "").splitlines():
                if cname.strip().startswith(f"fereld-app-{app['app_id']}-"):
                    subprocess.run(["docker", "rm", "-f", cname.strip()], capture_output=True)
            subprocess.run(["docker", "rmi", "-f", tag_v1, tag_v2], capture_output=True)
            HostingPlatform.remove_network_if_empty(HostingPlatform.org_network_name("org-live-dkr"))

    def test_live_docker_managed_redis_connectivity(self):
        import shutil
        import socket
        import subprocess
        from control_plane.hosting import HostingPlatform
        from control_plane.database import get_db
        from control_plane.security import decrypt_secret_payload

        require_live = os.getenv("FERELD_REQUIRE_LIVE_DOCKER") == "1"
        if not shutil.which("docker"):
            if require_live:
                self.fail("Docker CLI missing while FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker CLI not installed")
        if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            if require_live:
                self.fail("Docker daemon unreachable while FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker daemon unreachable")
        if subprocess.run(["docker", "image", "inspect", "redis:7-alpine"], capture_output=True).returncode != 0:
            pull = subprocess.run(["docker", "pull", "redis:7-alpine"], capture_output=True, text=True, timeout=60)
            if pull.returncode != 0:
                if require_live:
                    self.fail(f"redis:7-alpine unavailable while FERELD_REQUIRE_LIVE_DOCKER=1: {pull.stderr}")
                self.skipTest("redis:7-alpine image not cached and could not be pulled")

        sid = None
        try:
            with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}):
                svc = HostingPlatform.provision_managed_service(
                    "org-live-svc",
                    "proj-svc",
                    "env-svc",
                    "redis",
                    "cache-e2e",
                )
            sid = svc["service_id"]
            self.assertEqual(svc["status"], "RUNNING")

            conn = get_db()
            cur = conn.cursor()
            try:
                cur.execute("SELECT connection_uri_enc FROM managed_services WHERE service_id = ?", (sid,))
                row = cur.fetchone()
            finally:
                cur.close()
                conn.close()
            self.assertIsNotNone(row)
            secret_payload = decrypt_secret_payload(row["connection_uri_enc"])
            password = secret_payload["password"]
            self.assertTrue(password)
            for command in (["top"], ["inspect", "--format", "{{.Path}} {{.Args}}"]):
                args = subprocess.run(["docker", *command, f"fereld-svc-{sid}"], capture_output=True, text=True, check=True, timeout=10).stdout
                self.assertIn("redis-server", args)
                self.assertNotIn(password, args)

            port_out = subprocess.run(
                ["docker", "port", f"fereld-svc-{sid}", "6379/tcp"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip()
            host_port = int(port_out.splitlines()[0].rsplit(":", 1)[1])

            auth_resp = ""
            for _ in range(15):
                try:
                    with socket.create_connection(("127.0.0.1", host_port), timeout=5.0) as sock:
                        sock.sendall(f"AUTH {password}\r\n".encode("utf-8"))
                        auth_resp = sock.recv(1024).decode("utf-8", errors="replace")
                        if not auth_resp.startswith("+OK"):
                            time.sleep(0.2)
                            continue
                        sock.sendall(b"SET fereld:e2e verified\r\n")
                        set_resp = sock.recv(1024).decode("utf-8", errors="replace")
                        self.assertTrue(set_resp.startswith("+OK"), f"Unexpected SET reply: {set_resp!r}")

                        sock.sendall(b"GET fereld:e2e\r\n")
                        get_resp = sock.recv(1024).decode("utf-8", errors="replace")
                        self.assertIn("verified", get_resp)

                        sock.sendall(b"SAVE\r\n")
                        save_resp = sock.recv(1024).decode("utf-8", errors="replace")
                        self.assertTrue(save_resp.startswith("+OK"), f"Unexpected SAVE reply: {save_resp!r}")
                        break
                except OSError:
                    time.sleep(0.2)
            else:
                self.fail(f"Unexpected AUTH reply from Redis: {auth_resp!r}")

            # Verify persistent volume survives container replacement
            subprocess.run(["docker", "rm", "-f", f"fereld-svc-{sid}"], capture_output=True, check=True, timeout=10)
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    f"fereld-svc-{sid}",
                    "-p",
                    "127.0.0.1::6379",
                    "-v",
                    f"fereld-svc-{sid}-data:/data",
                    "redis:7-alpine",
                    "redis-server",
                    "--requirepass",
                    password,
                ],
                capture_output=True,
                check=True,
                timeout=15,
            )
            port_out2 = subprocess.run(
                ["docker", "port", f"fereld-svc-{sid}", "6379/tcp"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip()
            host_port2 = int(port_out2.splitlines()[0].rsplit(":", 1)[1])
            for _ in range(15):
                try:
                    with socket.create_connection(("127.0.0.1", host_port2), timeout=2.0) as sock2:
                        sock2.sendall(f"AUTH {password}\r\n".encode("utf-8"))
                        if not sock2.recv(1024).decode("utf-8", errors="replace").startswith("+OK"):
                            time.sleep(0.2)
                            continue
                        sock2.sendall(b"GET fereld:e2e\r\n")
                        get_resp2 = sock2.recv(1024).decode("utf-8", errors="replace")
                        self.assertIn("verified", get_resp2)
                        break
                except OSError:
                    time.sleep(0.2)
            else:
                self.fail("Managed Redis volume did not persist across container replacement")
        finally:
            if sid:
                subprocess.run(["docker", "rm", "-f", f"fereld-svc-{sid}"], capture_output=True)
                subprocess.run(["docker", "volume", "rm", "-f", f"fereld-svc-{sid}-data"], capture_output=True)

    def test_live_docker_managed_postgres_connectivity(self):
        import shutil
        import subprocess
        from control_plane.hosting import HostingPlatform
        from control_plane.database import get_db
        from control_plane.security import decrypt_secret_payload

        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            self.skipTest("Docker unavailable")
        if subprocess.run(["docker", "image", "inspect", "postgres:17-alpine"], capture_output=True).returncode != 0:
            self.skipTest("postgres:17-alpine image not cached locally")

        import psycopg
        sid = None
        try:
            with patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker"}):
                svc = HostingPlatform.provision_managed_service(
                    "org-live-pg",
                    "proj-pg",
                    "env-pg",
                    "postgres",
                    "appdb",
                )
            sid = svc["service_id"]
            self.assertEqual(svc["status"], "RUNNING")

            conn = get_db()
            cur = conn.cursor()
            try:
                cur.execute("SELECT connection_uri_enc FROM managed_services WHERE service_id = ?", (sid,))
                row = cur.fetchone()
            finally:
                cur.close()
                conn.close()
            password = decrypt_secret_payload(row["connection_uri_enc"])["password"]
            port_out = subprocess.run(
                ["docker", "port", f"fereld-svc-{sid}", "5432/tcp"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip()
            host_port = int(port_out.splitlines()[0].rsplit(":", 1)[1])

            dsn = f"postgresql://fereld:{password}@127.0.0.1:{host_port}/appdb"
            for _ in range(25):
                try:
                    with psycopg.connect(dsn, autocommit=True) as pg_conn:
                        pg_conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
                        pg_conn.execute("INSERT INTO kv (k, v) VALUES ('hello', 'fereld-pg') ON CONFLICT (k) DO NOTHING")
                        res = pg_conn.execute("SELECT v FROM kv WHERE k = 'hello'").fetchone()
                        self.assertEqual(res[0], "fereld-pg")
                        return
                except Exception:
                    time.sleep(0.3)
            self.fail("Managed Postgres container did not accept authenticated psycopg connection")
        finally:
            if sid:
                subprocess.run(["docker", "rm", "-f", f"fereld-svc-{sid}"], capture_output=True)
                subprocess.run(["docker", "volume", "rm", "-f", f"fereld-svc-{sid}-data"], capture_output=True)

    def test_inference_forwarding_and_private_git_repo_auth(self):
        import json
        import subprocess
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from control_plane.agent_platform import InferenceEngineAdapter, InferenceMeter
        from control_plane.database import Database
        from control_plane.hosting import HostingPlatform

        # 1. InferenceEngineAdapter forwards JSON & streaming chat completions with Bearer auth & error handling
        seen_auth = []

        class _OpenAIServer(BaseHTTPRequestHandler):
            def do_POST(self):
                seen_auth.append(self.headers.get("Authorization"))
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                if body.get("force_error"):
                    err = b'{"error":"bad upstream"}'
                    self.send_response(502)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(err)))
                    self.end_headers()
                    self.wfile.write(err)
                    return
                if body.get("stream"):
                    chunks = (
                        b'data: {"id":"chatcmpl-s1","model":"llama-3.1-8b","choices":[{"delta":{"content":"hi"}}]}\n\n'
                        b'data: {"id":"chatcmpl-s1","model":"llama-3.1-8b","choices":[],"usage":{"prompt_tokens":5,"completion_tokens":3}}\n\n'
                        b"data: [DONE]\n\n"
                    )
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(chunks)))
                    self.end_headers()
                    self.wfile.write(chunks)
                    return
                payload = json.dumps(
                    {
                        "id": "chatcmpl-test",
                        "model": "llama-3.1-8b",
                        "choices": [{"message": {"role": "assistant", "content": "pong"}}],
                        "usage": {"prompt_tokens": 12, "completion_tokens": 8},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, fmt, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _OpenAIServer)
        port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with patch.dict(
                os.environ,
                {"FERELD_VLLM_URL": f"http://127.0.0.1:{port}/v1", "FERELD_VLLM_API_KEY": "sk-vllm-secret"},
            ):
                out = InferenceEngineAdapter.forward_chat_completion(
                    org_id="org-inf",
                    engine="vllm",
                    request_body={"model": "llama-3.1-8b", "messages": [{"role": "user", "content": "ping"}]},
                )
                self.assertEqual(out["choices"][0]["message"]["content"], "pong")
                streamed = b"".join(
                    InferenceEngineAdapter.stream_chat_completion(
                        org_id="org-inf",
                        engine="vllm",
                        request_body={"model": "llama-3.1-8b", "messages": [{"role": "user", "content": "hi"}]},
                    )
                ).decode("utf-8")
                self.assertIn("data: [DONE]", streamed)
                with self.assertRaises(RuntimeError) as err_ctx:
                    InferenceEngineAdapter.forward_chat_completion(
                        org_id="org-inf",
                        engine="vllm",
                        request_body={"model": "llama-3.1-8b", "force_error": True},
                    )
                self.assertIn("Inference upstream HTTP 502", str(err_ctx.exception))
            self.assertTrue(all(a == "Bearer sk-vllm-secret" for a in seen_auth))
            summary = InferenceMeter.get_usage_summary("org-inf")
            self.assertEqual(summary["prompt_tokens"], 17)
            self.assertEqual(summary["completion_tokens"], 11)
        finally:
            srv.shutdown()
            srv.server_close()

        # 2. Private Git HTTPS auth uses GIT_ASKPASS (never cmdline argv) and redacts token in errors
        org_git = Database.create_organization("git-priv-org")["org_id"]
        proj = HostingPlatform.create_project(org_git, "priv-proj")
        env = HostingPlatform.create_environment(org_git, proj["project_id"], "prod")
        app = HostingPlatform.create_app(org_git, proj["project_id"], env["env_id"], "priv-app", git_url="https://git.internal/org/repo.git")
        Database.save_secret("git-credentials", {"token": "glpat_super_secret_tok"}, org_git)

        seen_cmds = []
        seen_envs = []

        def _fail_clone(cmd, **kwargs):
            seen_cmds.append(cmd)
            seen_envs.append(kwargs.get("env") or {})
            return subprocess.CompletedProcess(cmd, 128, stdout="", stderr="fatal: auth failed for glpat_super_secret_tok")

        with patch("subprocess.run", side_effect=_fail_clone):
            with self.assertRaises(RuntimeError) as ctx:
                HostingPlatform.execute_webhook_deploy_task(
                    {"app_id": app["app_id"], "commit_sha": "abc1234", "branch": "main"},
                    org_id=org_git,
                )
        self.assertNotIn("glpat_super_secret_tok", str(ctx.exception))
        self.assertIn("[REDACTED]", str(ctx.exception))
        self.assertFalse(any("glpat_super_secret_tok" in str(arg) for arg in seen_cmds[0]))
        self.assertTrue(seen_envs[0].get("GIT_ASKPASS"))
        self.assertEqual(seen_envs[0].get("FERELD_GIT_ASKPASS_TOKEN"), "glpat_super_secret_tok")
        self.assertFalse(os.path.exists(seen_envs[0]["GIT_ASKPASS"]))

    def test_gateway_traffic_probe_failure_rolls_back_and_preserves_old_container(self):
        import tempfile
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        import threading
        from control_plane.hosting import HostingPlatform

        class _BadGateway(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(502)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _BadGateway)
        gw_port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                cfg_path = os.path.join(tmpdir, "Caddyfile")
                with open(cfg_path, "w") as f:
                    f.write("# previous-caddyfile\n")
                proj = HostingPlatform.create_project("org-gw-probe", "p-gw")
                env = HostingPlatform.create_environment("org-gw-probe", proj["project_id"], "prod")
                app = HostingPlatform.create_app("org-gw-probe", proj["project_id"], env["env_id"], "gw-app", custom_domain="probe.fereld.local")

                with patch.dict(
                    os.environ,
                    {
                        "FERELD_HOSTING_RUNTIME": "docker",
                        "FERELD_GATEWAY_CONFIG_PATH": cfg_path,
                        "FERELD_GATEWAY_PROBE_URL": f"http://127.0.0.1:{gw_port}",
                    },
                ), patch.object(
                    HostingPlatform, "_run_docker_container", return_value={"ok": True, "host_port": 18080}
                ), patch.object(
                    HostingPlatform, "_verify_container_health", return_value=True
                ), patch.object(HostingPlatform, "_retire_other_app_containers") as m_retire:
                    with self.assertRaises(RuntimeError) as ctx:
                        HostingPlatform.deploy_app(
                            app["app_id"],
                            "org-gw-probe",
                            "sha-bad-gw",
                            "app:v2",
                            image_digest="sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
                        )
                    self.assertIn("Gateway traffic probe failed", str(ctx.exception))
                    m_retire.assert_not_called()
                    with open(cfg_path) as f:
                        self.assertEqual(f.read(), "# previous-caddyfile\n")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_gateway_probe_rejects_redirects_and_wrong_deployment(self):
        import tempfile
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from control_plane.hosting import HostingPlatform

        class _RedirectOrWrongDep(BaseHTTPRequestHandler):
            mode = "redirect"

            def do_GET(self):
                if self.mode == "redirect":
                    self.send_response(302)
                    self.send_header("Location", "http://127.0.0.1:9/elsewhere")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("X-Fereld-Deployment", "dep-stale")
                    self.end_headers()

            def log_message(self, fmt, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _RedirectOrWrongDep)
        gw_port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                cfg_path = os.path.join(tmpdir, "Caddyfile")
                with open(cfg_path, "w") as f:
                    f.write("# prev\n")
                app = {
                    "app_id": "app-gw-redir",
                    "name": "gw-redir",
                    "org_id": "org-gw-redir",
                    "healthcheck_path": "/health",
                }
                with patch.dict(
                    os.environ,
                    {
                        "FERELD_GATEWAY_CONFIG_PATH": cfg_path,
                        "FERELD_GATEWAY_PROBE_URL": f"http://127.0.0.1:{gw_port}",
                    },
                ):
                    with self.assertRaisesRegex(RuntimeError, "Gateway traffic probe failed"):
                        HostingPlatform._switch_gateway_traffic(app, "cand-1", 18081, deployment_id="dep-new")
                    _RedirectOrWrongDep.mode = "wrong_dep"
                    with self.assertRaisesRegex(RuntimeError, "Gateway traffic probe failed"):
                        HostingPlatform._switch_gateway_traffic(app, "cand-1", 18081, deployment_id="dep-new")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_graceful_shutdown_terminates_active_build_and_fences_deployment(self):
        import sys
        import threading
        from control_plane.build_runner import run_build_if_available

        cancel_evt = threading.Event()
        timer = threading.Timer(0.25, cancel_evt.set)
        timer.start()
        t0 = time.monotonic()
        try:
            with patch(
                "control_plane.build_runner.build_image_plan",
                return_value=[sys.executable, "-c", "import time; time.sleep(30)"],
            ):
                res = run_build_if_available(
                    repo_dir=".",
                    image_tag="test:shutdown",
                    cancel_event=cancel_evt,
                    timeout_seconds=30.0,
                )
        finally:
            timer.cancel()
        elapsed = time.monotonic() - t0
        self.assertEqual(res["status"], "CANCELLED")
        self.assertLess(elapsed, 3.0)

        calls = {"n": 0}

        def _lose_fence():
            calls["n"] += 1
            if calls["n"] >= 2:
                raise RuntimeError("Deployment lease/fencing lost mid-build")

        t1 = time.monotonic()
        with patch(
            "control_plane.build_runner.build_image_plan",
            return_value=[sys.executable, "-c", "import time; time.sleep(30)"],
        ):
            with self.assertRaisesRegex(RuntimeError, "fencing lost"):
                run_build_if_available(
                    repo_dir=".",
                    image_tag="test:fenced",
                    fencing_check=_lose_fence,
                    timeout_seconds=30.0,
                )
        self.assertLess(time.monotonic() - t1, 3.0)

        with patch(
            "control_plane.build_runner.build_image_plan",
            return_value=[sys.executable, "-c", "import time; time.sleep(30)"],
        ):
            res_to = run_build_if_available(
                repo_dir=".",
                image_tag="test:timeout",
                timeout_seconds=0.2,
            )
        self.assertEqual(res_to["status"], "FAILED")
        self.assertIn("timed out", res_to["stderr"])

        # Verify _terminate_process_group escalation to SIGKILL when wait times out
        from control_plane.build_runner import _terminate_process_group
        import subprocess
        slow_p = MagicMock()
        slow_p.pid = 999999
        slow_p.wait.side_effect = [subprocess.TimeoutExpired("cmd", 2.0), 0]
        with patch("control_plane.build_runner.os.killpg", side_effect=[OSError("no pg"), None]):
            _terminate_process_group(slow_p)
        slow_p.terminate.assert_called_once()

        # Verify verbose >256KB stdout+stderr never deadlocks the build runner
        with patch(
            "control_plane.build_runner.build_image_plan",
            return_value=[
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('O'*262144); sys.stderr.write('E'*262144)",
            ],
        ):
            res_verbose = run_build_if_available(repo_dir=".", image_tag="test:verbose", timeout_seconds=10.0)
        self.assertEqual(res_verbose["status"], "SUCCEEDED")
        self.assertEqual(len(res_verbose["stdout"]), 4000)
        self.assertEqual(len(res_verbose["stderr"]), 4000)

    def test_live_caddy_https_tls_termination_and_traefik_config(self):
        import shutil
        import ssl
        import subprocess
        import tempfile
        import threading
        import urllib.request
        import uuid
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from control_plane.networking import generate_traefik_dynamic_config

        # 1. Traefik dynamic config validation
        traefik_cfg = generate_traefik_dynamic_config([{"domain": "tls-e2e.fereld.local", "upstream": "127.0.0.1:8080"}])
        self.assertEqual(traefik_cfg["http"]["routers"]["app-0"]["entryPoints"], ["websecure"])
        self.assertEqual(traefik_cfg["http"]["services"]["app-0"]["loadBalancer"]["servers"][0]["url"], "http://127.0.0.1:8080")

        require_live = os.getenv("FERELD_REQUIRE_LIVE_DOCKER") == "1"
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            if require_live:
                self.fail("Docker unavailable while FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker unavailable")
        if subprocess.run(["docker", "image", "inspect", "caddy:2-alpine"], capture_output=True).returncode != 0:
            if require_live:
                self.fail("caddy:2-alpine missing while FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("caddy:2-alpine not cached")
        if not shutil.which("openssl"):
            self.skipTest("openssl CLI unavailable")

        class _Backend(BaseHTTPRequestHandler):
            def do_GET(self):
                body = b"tls-ok"
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, fmt, *args):
                return

        srv = ThreadingHTTPServer(("0.0.0.0", 0), _Backend)
        app_port = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        caddy_name = f"fereld-tls-e2e-{uuid.uuid4().hex[:8]}"
        try:
            with tempfile.TemporaryDirectory() as tmpdir:
                cert_path = os.path.join(tmpdir, "cert.pem")
                key_path = os.path.join(tmpdir, "key.pem")
                caddyfile = os.path.join(tmpdir, "Caddyfile")
                subprocess.run(
                    [
                        "openssl",
                        "req",
                        "-x509",
                        "-newkey",
                        "rsa:2048",
                        "-nodes",
                        "-keyout",
                        key_path,
                        "-out",
                        cert_path,
                        "-days",
                        "1",
                        "-subj",
                        "/CN=tls-e2e.fereld.local",
                        "-addext",
                        "subjectAltName=DNS:tls-e2e.fereld.local,IP:127.0.0.1",
                    ],
                    check=True,
                    capture_output=True,
                    timeout=15,
                )
                with open(caddyfile, "w") as f:
                    f.write(
                        ":8443 {\n"
                        "    tls /etc/caddy/cert.pem /etc/caddy/key.pem\n"
                        f"    reverse_proxy host.docker.internal:{app_port}\n"
                        "}\n"
                    )
                subprocess.run(
                    [
                        "docker",
                        "run",
                        "-d",
                        "--name",
                        caddy_name,
                        "-p",
                        "127.0.0.1::8443",
                        "--add-host=host.docker.internal:host-gateway",
                        "-v",
                        f"{caddyfile}:/etc/caddy/Caddyfile:ro",
                        "-v",
                        f"{cert_path}:/etc/caddy/cert.pem:ro",
                        "-v",
                        f"{key_path}:/etc/caddy/key.pem:ro",
                        "caddy:2-alpine",
                    ],
                    check=True,
                    capture_output=True,
                    timeout=20,
                )
                port_out = subprocess.run(
                    ["docker", "port", caddy_name, "8443/tcp"],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=10,
                ).stdout.strip()
                tls_port = int(port_out.splitlines()[0].rsplit(":", 1)[1])

                ssl_ctx = ssl.create_default_context(cafile=cert_path)
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), urllib.request.HTTPSHandler(context=ssl_ctx))
                for _ in range(20):
                    try:
                        req = urllib.request.Request(
                            f"https://127.0.0.1:{tls_port}/",
                            headers={"Host": "tls-e2e.fereld.local"},
                        )
                        with opener.open(req, timeout=3) as resp:
                            self.assertEqual(resp.status, 200)
                            self.assertEqual(resp.read().decode("utf-8"), "tls-ok")
                            return
                    except Exception:
                        time.sleep(0.25)
                self.fail("Caddy HTTPS TLS proxy never returned 200")
        finally:
            subprocess.run(["docker", "rm", "-f", caddy_name], capture_output=True)
            srv.shutdown()
            srv.server_close()


if __name__ == "__main__":
    unittest.main()
