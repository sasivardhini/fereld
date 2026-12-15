import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane import config
from control_plane.agent_platform import BrowserSandboxRunner, TemporalWorkflowAdapter
from control_plane.build_runner import build_image_plan, run_build_if_available
from control_plane.database import Database, init_db
from control_plane.durable_scheduler import DurableScheduler, PersistentWorkflowEngine
from control_plane.migrations import get_schema_status, rollback_migration, run_migrations
from control_plane.observability import export_otlp_span, send_alertmanager_alert


class Phase291314GateTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._prev_db_url = os.environ.pop("OPENMODAL_DATABASE_URL", None)
        self._prev_db_path = config.DB_PATH
        config.DB_PATH = Path(self._tmp.name) / "test_gates.db"
        init_db()

    def tearDown(self):
        config.DB_PATH = self._prev_db_path
        if self._prev_db_url is not None:
            os.environ["OPENMODAL_DATABASE_URL"] = self._prev_db_url
        self._tmp.cleanup()

    def test_persistent_dag_workflow_execution_and_restart_recovery(self):
        # Cycle and missing dependency rejected
        with self.assertRaises(ValueError):
            PersistentWorkflowEngine.create_run(
                "org-wf",
                "bad-cycle",
                [
                    {"step_id": "a", "action": "fn1", "depends_on": ["b"]},
                    {"step_id": "b", "action": "fn2", "depends_on": ["a"]},
                ],
            )
        with self.assertRaises(ValueError):
            PersistentWorkflowEngine.create_run(
                "org-wf",
                "bad-dep",
                [{"step_id": "a", "action": "fn1", "depends_on": ["missing"]}],
            )

        run = PersistentWorkflowEngine.create_run(
            "org-wf",
            "etl-dag",
            [
                {"step_id": "extract", "action": "etl.extract", "max_retries": 2},
                {"step_id": "transform", "action": "etl.transform", "depends_on": ["extract"], "max_retries": 1},
                {"step_id": "load", "action": "etl.load", "depends_on": ["transform"]},
            ],
            payload={"source": "s3://data"},
        )
        run_id = run["run_id"]

        # Only extract is initially claimable
        claimed1 = PersistentWorkflowEngine.claim_ready_steps(run_id, "org-wf", "worker-1")
        self.assertEqual([s["step_id"] for s in claimed1], ["extract"])

        # Simulate control-plane / worker crash mid-step -> recover_interrupted_runs resets extract to PENDING
        recovered = PersistentWorkflowEngine.recover_interrupted_runs("org-wf")
        self.assertEqual(recovered, 1)

        # Re-claim and complete extract
        claimed2 = PersistentWorkflowEngine.claim_ready_steps(run_id, "org-wf", "worker-2")
        self.assertEqual([s["step_id"] for s in claimed2], ["extract"])
        for report in (
            lambda: PersistentWorkflowEngine.complete_step(
                run_id, "extract", "org-wf", worker_id="worker-1", attempt=claimed1[0]["attempt"],
            ),
            lambda: PersistentWorkflowEngine.fail_step(
                run_id, "extract", "org-wf", "stale failure", worker_id="worker-1", attempt=claimed1[0]["attempt"],
            ),
        ):
            with self.assertRaises(KeyError):
                report()
        PersistentWorkflowEngine.complete_step(
            run_id, "extract", "org-wf", {"rows": 100}, worker_id="worker-2", attempt=claimed2[0]["attempt"],
        )

        # Now transform is ready; test fail_step retry then completion
        claimed3 = PersistentWorkflowEngine.claim_ready_steps(run_id, "org-wf", "worker-2")
        self.assertEqual([s["step_id"] for s in claimed3], ["transform"])
        PersistentWorkflowEngine.fail_step(
            run_id, "transform", "org-wf", "transient error", worker_id="worker-2", attempt=claimed3[0]["attempt"],
        )
        claimed4 = PersistentWorkflowEngine.claim_ready_steps(run_id, "org-wf", "worker-3")
        self.assertEqual([s["step_id"] for s in claimed4], ["transform"])
        PersistentWorkflowEngine.complete_step(
            run_id, "transform", "org-wf", {"ok": True}, worker_id="worker-3", attempt=claimed4[0]["attempt"],
        )

        # Finally load becomes ready and completes the workflow run
        claimed5 = PersistentWorkflowEngine.claim_ready_steps(run_id, "org-wf", "worker-3")
        self.assertEqual([s["step_id"] for s in claimed5], ["load"])
        final_run = PersistentWorkflowEngine.complete_step(
            run_id, "load", "org-wf", {"loaded": 100}, worker_id="worker-3", attempt=claimed5[0]["attempt"],
        )
        self.assertEqual(final_run["status"], "COMPLETED")

    def test_dag_workflow_exhausted_attempts_stay_terminal(self):
        for interrupted in (True, False):
            with self.subTest(interrupted=interrupted):
                tenant = "org-retry"
                run = PersistentWorkflowEngine.create_run(
                    tenant, "retry-limit", [{"step_id": "only", "action": "load", "max_retries": 0}],
                )
                run_id = run["run_id"]
                self.assertEqual(PersistentWorkflowEngine.claim_ready_steps(run_id, "org-other", "worker"), [])
                with self.assertRaises(KeyError):
                    PersistentWorkflowEngine.complete_step(run_id, "only", tenant, worker_id="worker", attempt=1)
                first = PersistentWorkflowEngine.claim_ready_steps(run_id, tenant, "worker")[0]
                if interrupted:
                    self.assertEqual(PersistentWorkflowEngine.recover_interrupted_runs(tenant), 1)
                else:
                    PersistentWorkflowEngine.fail_step(
                        run_id, "only", tenant, "worker failed", worker_id="worker", attempt=first["attempt"],
                    )
                self.assertEqual(PersistentWorkflowEngine.get_run(run_id, tenant)["status"], "FAILED")
                self.assertEqual(PersistentWorkflowEngine.claim_ready_steps(run_id, tenant, "replacement"), [])
                with self.assertRaises(KeyError):
                    PersistentWorkflowEngine.complete_step(
                        run_id, "only", tenant, worker_id="worker", attempt=first["attempt"],
                    )
                with self.assertRaises(KeyError):
                    PersistentWorkflowEngine.fail_step(
                        run_id, "only", tenant, "late report", worker_id="worker", attempt=first["attempt"],
                    )

    def test_temporal_adapter_and_browser_sandbox_ssrf_guards(self):
        tcfg = TemporalWorkflowAdapter.build_worker_config(task_queue="agent-q")
        self.assertEqual(tcfg["task_queue"], "agent-q")
        self.assertEqual(tcfg["backend"], "temporal")
        with self.assertRaises(ValueError):
            TemporalWorkflowAdapter.build_worker_config(task_queue="  ")

        # SSRF and insecure runtime rejections
        for bad_url in ("http://localhost:8000", "http://127.0.0.1/admin", "http://169.254.169.254/latest", "ftp://example.com"):
            with self.assertRaises(ValueError):
                BrowserSandboxRunner.create_session_spec("org-b", "ws-1", bad_url)
        with self.assertRaises(ValueError):
            BrowserSandboxRunner.create_session_spec("org-b", "ws-1", "https://example.com", runtime="docker")

        spec = BrowserSandboxRunner.create_session_spec("org-b", "ws-1", "https://example.com/docs", runtime="gvisor")
        self.assertTrue(spec["headless"])
        self.assertEqual(spec["network_egress"], "controlled-https-only")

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

    def test_durable_scheduler_dlq_cancel_outbox_retention_and_backup(self):
        DurableScheduler.enqueue_task({
            "task_id": "t-cancel",
            "org_id": "org-cov",
            "app_name": "app",
            "function_name": "fn",
            "payload_b64": "e30=",
        })
        cancel_res = DurableScheduler.cancel_task_durable("t-cancel", org_id="org-cov")
        self.assertTrue(cancel_res["cancelled"])
        self.assertFalse(DurableScheduler.cancel_task_durable("t-cancel", org_id="org-cov")["cancelled"])
        self.assertFalse(DurableScheduler.cancel_task_durable("nonexistent", org_id="org-cov")["cancelled"])

        # Lease expiry exhausting recovery budget -> dead letter queue -> requeue
        DurableScheduler.enqueue_task({
            "task_id": "t-dlq",
            "org_id": "org-cov",
            "app_name": "app",
            "function_name": "fn",
            "payload_b64": "e30=",
            "max_worker_recoveries": 0,
        })
        claimed = DurableScheduler.claim_next_task_for_worker("w-cov", lease_ttl=0.01)
        self.assertIsNotNone(claimed)
        self.assertTrue(
            DurableScheduler.renew_task_lease(
                claimed["task_id"], "w-cov", attempt_id=claimed["attempt_id"], fencing_token=claimed["fencing_token"], lease_ttl=0.01
            )
        )
        self.assertEqual(DurableScheduler.renew_worker_leases("w-cov", lease_ttl=0.01), 1)
        time.sleep(0.03)
        rec = DurableScheduler.reclaim_expired_leases()
        self.assertEqual(len(rec["failed"]), 1)

        dlq_items = DurableScheduler.list_dead_letter_tasks("org-cov")
        self.assertEqual(len(dlq_items), 1)
        self.assertTrue(DurableScheduler.requeue_dead_letter_task("t-dlq", "org-cov"))
        self.assertFalse(DurableScheduler.requeue_dead_letter_task("missing-task", "org-cov"))

        # Outbox delivery + retention purge
        pending = DurableScheduler.fetch_pending_outbox()
        self.assertGreater(len(pending), 0)
        for item in pending:
            DurableScheduler.mark_outbox_delivered(item["id"])
        purge_res = DurableScheduler.purge_expired_tasks_and_logs(retention_days=-1.0, max_logs_per_task=2)
        self.assertGreaterEqual(purge_res["deleted_outbox"], 1)

        # Backup & restore SQLite
        bkp_path = Path(self._tmp.name) / "bkp.db"
        bkp_meta = DurableScheduler.backup_database(str(bkp_path))
        self.assertEqual(bkp_meta["backend"], "sqlite")
        restored = DurableScheduler.restore_database(str(bkp_path))
        self.assertEqual(restored["backend"], "sqlite")
        with self.assertRaises(FileNotFoundError):
            DurableScheduler.restore_database(str(Path(self._tmp.name) / "no_such.db"))

        # Migration status & rollback round-trip for v9
        status = get_schema_status()
        self.assertTrue(status["compatible"])
        self.assertTrue(rollback_migration(9))
        self.assertEqual(run_migrations()["applied"], ["0009_workflow_dag_state"])

    def test_alertmanager_and_otlp_collector_delivery(self):
        import threading
        from http.server import BaseHTTPRequestHandler, HTTPServer

        received: list[tuple[str, object]] = []

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                received.append((self.path, body))
                self.send_response(200)
                self.end_headers()

            def log_message(self, format, *args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        prev_no_proxy = os.environ.get("no_proxy")
        prev_NO_PROXY = os.environ.get("NO_PROXY")
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        try:
            base = f"http://127.0.0.1:{srv.server_address[1]}"
            a_res = send_alertmanager_alert(
                f"{base}/api/v2/alerts",
                "HighQueueDepth",
                "warning",
                "Queue exceeded threshold",
                labels={"api_key": "secret-should-redact", "org_id": "org-obs"},
            )
            self.assertTrue(a_res["delivered"])

            o_res = export_otlp_span(
                f"{base}/v1/traces",
                "0123456789abcdef0123456789abcdef",
                "scheduler.claim",
                attributes={"token": "secret-token", "task_id": "t-1"},
            )
            self.assertTrue(o_res["exported"])
        finally:
            if prev_no_proxy is None:
                os.environ.pop("no_proxy", None)
            else:
                os.environ["no_proxy"] = prev_no_proxy
            if prev_NO_PROXY is None:
                os.environ.pop("NO_PROXY", None)
            else:
                os.environ["NO_PROXY"] = prev_NO_PROXY
            srv.shutdown()
            srv.server_close()

        self.assertEqual(len(received), 2)
        self.assertEqual(received[0][0], "/api/v2/alerts")
        self.assertEqual(received[0][1][0]["labels"]["api_key"], "[REDACTED]")
        self.assertEqual(received[1][0], "/v1/traces")
        span_attrs = {
            a["key"]: a["value"]["stringValue"]
            for a in received[1][1]["resourceSpans"][0]["scopeSpans"][0]["spans"][0]["attributes"]
        }
        self.assertEqual(span_attrs["token"], "[REDACTED]")
        self.assertEqual(span_attrs["task_id"], "t-1")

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
        with patch("control_plane.hosting.shutil.which", return_value=None):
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
            patch("control_plane.hosting.shutil.which", side_effect=lambda b: "/usr/bin/docker" if b == "docker" else None),
            patch(
                "control_plane.hosting.subprocess.run",
                side_effect=[
                    MagicMock(returncode=0, stdout="", stderr=""),  # _immutable_image_ref inspect
                    MagicMock(returncode=0, stdout="cid_rb\n", stderr=""),
                    MagicMock(returncode=0, stdout="127.0.0.1:49150\n", stderr=""),
                    MagicMock(returncode=0, stdout="", stderr=""),
                ],
            ),
            patch("control_plane.hosting.HostingPlatform._verify_container_health", return_value=True),
            patch.dict(os.environ, {"OPENMODAL_HOSTING_RUNTIME": "docker"}),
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

        # Exercise OCI digest resolution & OPENMODAL_HOSTING_RUNTIME=docker paths via mocked docker binary
        # Gateway config switch writes complete multi-app Caddyfile atomically & rolls back on reload failure
        gw_cfg_path = Path(self._tmp.name) / "Caddyfile"
        routes_json_path = Path(f"{gw_cfg_path}.routes.json")
        routes_json_path.write_text(json.dumps({"other.example.com": {"domain": "other.example.com", "upstream": "127.0.0.1:9999", "health_uri": "/health"}}))
        gw_cfg_path.write_text("other.example.com {\n  reverse_proxy 127.0.0.1:9999\n}\n")
        with (
            patch("control_plane.hosting.shutil.which", side_effect=lambda b: "/usr/bin/docker" if b == "docker" else None),
            patch(
                "control_plane.hosting.subprocess.run",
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
                    MagicMock(returncode=0, stdout="cid3\n", stderr=""),  # svc docker run
                    MagicMock(returncode=0, stdout="127.0.0.1:49154\n", stderr=""),  # svc docker port
                ],
            ),
            patch("control_plane.hosting.HostingPlatform._verify_container_health", return_value=True),
            patch.dict(os.environ, {"OPENMODAL_HOSTING_RUNTIME": "docker", "OPENMODAL_GATEWAY_CONFIG_PATH": str(gw_cfg_path)}),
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
            patch("control_plane.hosting.subprocess.run", return_value=MagicMock(returncode=1, stderr="caddy reload failed")),
            patch.dict(os.environ, {"OPENMODAL_GATEWAY_CONFIG_PATH": str(gw_cfg_path), "OPENMODAL_GATEWAY_RELOAD_CMD": "caddy reload"}),
        ):
            with self.assertRaises(RuntimeError):
                HostingPlatform._switch_gateway_traffic(app, "cand", 49999)
        self.assertEqual(gw_cfg_path.read_text(), prev_gw)

        with (
            patch("control_plane.hosting.subprocess.run", side_effect=subprocess.TimeoutExpired("caddy", 15)),
            patch.dict(os.environ, {"OPENMODAL_GATEWAY_CONFIG_PATH": str(gw_cfg_path), "OPENMODAL_GATEWAY_RELOAD_CMD": "caddy reload"}),
        ):
            with self.assertRaises(RuntimeError):
                HostingPlatform._switch_gateway_traffic(app, "cand", 49998)
        self.assertEqual(gw_cfg_path.read_text(), prev_gw)

        with (
            patch("control_plane.hosting.shutil.which", return_value="/usr/bin/caddy"),
            patch("control_plane.hosting.subprocess.run", return_value=MagicMock(returncode=1, stderr="invalid caddyfile")),
            patch.dict(os.environ, {"OPENMODAL_GATEWAY_CONFIG_PATH": str(gw_cfg_path), "OPENMODAL_GATEWAY_RELOAD_CMD": ""}),
        ):
            with self.assertRaises(RuntimeError):
                HostingPlatform._switch_gateway_traffic(app, "cand", 49997)
        self.assertEqual(gw_cfg_path.read_text(), prev_gw)

        with patch.dict(os.environ, {"OPENMODAL_GATEWAY_CONFIG_PATH": "", "OPENMODAL_GATEWAY_REQUIRE": "1"}):
            with self.assertRaises(RuntimeError):
                HostingPlatform._switch_gateway_traffic(app, "cand", 49996)

        # Concurrent gateway updates from two different apps preserve both routes under distributed lock
        import concurrent.futures
        app2 = HostingPlatform.create_app("org-audit", prj["project_id"], prj["default_env_id"], "web-api-2")
        with patch.dict(os.environ, {"OPENMODAL_GATEWAY_CONFIG_PATH": str(gw_cfg_path), "OPENMODAL_GATEWAY_RELOAD_CMD": ""}):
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
            patch("control_plane.hosting.shutil.which", side_effect=lambda b: "/usr/bin/docker" if b == "docker" else None),
            patch(
                "control_plane.hosting.subprocess.run",
                side_effect=[
                    MagicMock(returncode=0, stdout=f"openmodal-app-{app['app_id']}-old\nopenmodal-app-{app['app_id']}-new\n", stderr=""),
                    MagicMock(returncode=0, stdout="", stderr=""),
                ],
            ),
        ):
            HostingPlatform._retire_other_app_containers(app["app_id"], f"openmodal-app-{app['app_id']}-new")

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
        subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "ci@openmodal.local"], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "CI"], check=True)
        (repo_dir / "Dockerfile").write_text("FROM scratch\n")
        subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "c1"], check=True, capture_output=True)
        sha1 = subprocess.check_output(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], text=True).strip()
        (repo_dir / "Dockerfile").write_text("FROM alpine:latest\n")
        subprocess.run(["git", "-C", str(repo_dir), "add", "."], check=True)
        subprocess.run(["git", "-C", str(repo_dir), "commit", "-m", "c2"], check=True, capture_output=True)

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
                deploy_runner=lambda ctx: ctx["image_tag"] == f"openmodal/git-exact:{sha1[:12]}",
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
            patch("control_plane.hosting.shutil.which", side_effect=lambda b: "/usr/bin/docker" if b == "docker" else None),
            patch("control_plane.hosting.subprocess.run", return_value=MagicMock(returncode=0, stdout="sha256:localid999\n")),
        ):
            self.assertEqual(HostingPlatform._immutable_image_ref("myimg:v1", "sha256:localid999"), "sha256:localid999")
            self.assertEqual(HostingPlatform._immutable_image_ref("myimg:v1", "sha256:ocimanifest"), "myimg@sha256:ocimanifest")

    def test_ha_replica_ack_nack_and_stripe_reconciliation(self):
        import asyncio
        import hmac
        import hashlib
        import control_plane.config as cp_config
        from control_plane.database import Database
        from control_plane.ha_coordinator import HACoordinator
        from control_plane.main import app
        from tests.test_recovery_and_trust import _asgi_request

        # HA replica message: stale IN_FLIGHT recovery after replica crash + fenced ack/nack
        mid = HACoordinator.enqueue_replica_message("node-r2", "w-99", {"cmd": "CANCEL"})
        msgs = HACoordinator.fetch_pending_replica_messages("node-r2", now=1000.0)
        self.assertEqual(len(msgs), 1)
        stale_ts = msgs[0]["in_flight_ts"]
        # Reclaim stale IN_FLIGHT after TTL expires (simulating crashed replica)
        reclaimed_msgs = HACoordinator.reclaim_stale_in_flight_messages(ttl_seconds=30.0, now=1035.0)
        self.assertEqual(reclaimed_msgs, 1)
        msgs_retry = HACoordinator.fetch_pending_replica_messages("node-r2", now=1036.0)
        self.assertEqual(len(msgs_retry), 1)
        # Stale delivery attempt MUST NOT ack or nack newer attempt
        self.assertFalse(HACoordinator.ack_replica_message(mid, in_flight_ts=stale_ts))
        self.assertFalse(HACoordinator.nack_replica_message(mid, in_flight_ts=stale_ts))
        self.assertTrue(HACoordinator.nack_replica_message(mid, in_flight_ts=msgs_retry[0]["in_flight_ts"]))
        msgs_retry2 = HACoordinator.fetch_pending_replica_messages("node-r2", now=1037.0)
        self.assertEqual(len(msgs_retry2), 1)
        self.assertTrue(HACoordinator.ack_replica_message(mid, in_flight_ts=msgs_retry2[0]["in_flight_ts"]))
        self.assertEqual(HACoordinator.fetch_pending_replica_messages("node-r2"), [])

        # Monotonic leadership fencing across release & reacquisition (even same node)
        l1 = HACoordinator.try_acquire_or_renew_lease("leader-mono", holder_id="cp-1", ttl_seconds=10.0, now=2000.0)
        self.assertTrue(l1["is_leader"])
        self.assertEqual(l1["fencing_token"], 1)
        self.assertTrue(HACoordinator.release_lease("leader-mono", holder_id="cp-1"))
        l2 = HACoordinator.try_acquire_or_renew_lease("leader-mono", holder_id="cp-1", ttl_seconds=10.0, now=2001.0)
        self.assertTrue(l2["is_leader"])
        self.assertEqual(l2["fencing_token"], 2)

        # Real multi-process leadership fencing verification (two OS processes)
        proc_code = (
            "import sys, json; "
            "from pathlib import Path; "
            "from control_plane import config; "
            "from control_plane.ha_coordinator import HACoordinator; "
            "config.DB_PATH = Path(sys.argv[1]); "
            "res = HACoordinator.try_acquire_or_renew_lease('mp-leader', holder_id=sys.argv[2], ttl_seconds=15.0, now=5000.0); "
            "print(json.dumps(res))"
        )
        p1 = subprocess.check_output([sys.executable, "-c", proc_code, str(config.DB_PATH), "proc-a"], text=True)
        p2 = subprocess.check_output([sys.executable, "-c", proc_code, str(config.DB_PATH), "proc-b"], text=True)
        r1, r2 = json.loads(p1), json.loads(p2)
        self.assertTrue(r1["is_leader"])
        self.assertFalse(r2["is_leader"])
        self.assertEqual(r1["holder_id"], "proc-a")
        self.assertEqual(r2["holder_id"], "proc-a")

        # Reroute messages addressed to a dead replica once worker reconnects to a live replica
        from control_plane.db_backend import db_transaction
        with db_transaction(immediate=True) as (_conn, cur):
            cur.execute(
                """
                INSERT INTO workers_state (worker_id, hostname, region, status, connected_at, last_heartbeat, control_plane_node_id)
                VALUES ('w-reroute', 'h-rr', 'local', 'ONLINE', ?, ?, 'node-live')
                ON CONFLICT (worker_id) DO UPDATE SET status = 'ONLINE', control_plane_node_id = 'node-live'
                """,
                (time.time(), time.time()),
            )
        HACoordinator.enqueue_replica_message("node-dead", "w-reroute", {"cmd": "PING"})
        self.assertEqual(HACoordinator.reroute_dead_replica_messages(), 1)
        self.assertEqual(len(HACoordinator.fetch_pending_replica_messages("node-live")), 1)

        # Multi-replica startup recovery must NOT hijack tasks with active unexpired leases
        from control_plane.durable_scheduler import DurableScheduler
        DurableScheduler.enqueue_task({
            "task_id": "t-replica-live",
            "org_id": "org-ha",
            "app_name": "ha",
            "function_name": "fn",
            "payload_b64": "e30=",
        })
        live_claim = DurableScheduler.claim_next_task_for_worker("w-replica-a", lease_ttl=60.0)
        self.assertIsNotNone(live_claim)
        rec_summary = Database.prepare_startup_recovery()
        self.assertGreaterEqual(rec_summary["skipped_active_leases"], 1)
        from control_plane.db_backend import get_db
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT status FROM tasks WHERE task_id = 't-replica-live'")
            still_running = dict(cur.fetchone())
        finally:
            cur.close()
            conn.close()
        self.assertEqual(still_running["status"], "RUNNING")

        # Server-created Stripe payment binding, idempotency, and cumulative refund delta accounting
        org_info = Database.create_organization("Stripe Org")
        stripe_org_id = org_info["org_id"]
        binding = Database.create_payment_binding(stripe_org_id, 25.00, currency="usd")
        secret = "whsec_test_audit_123"
        ts = str(int(time.time()))

        def _post_stripe(payload_dict):
            raw = json.dumps(payload_dict).encode("utf-8")
            sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
            return asyncio.run(
                _asgi_request(
                    app,
                    "POST",
                    "/v1/billing/webhook/stripe",
                    headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"},
                    body=raw,
                )
            )

        with patch.object(cp_config, "STRIPE_WEBHOOK_SECRET", secret):
            # Unknown binding must fail 404 (cannot credit from metadata alone)
            st_unk, _ = _post_stripe({
                "id": "evt_unk",
                "type": "checkout.session.completed",
                "data": {"object": {"id": "cs_forged", "payment_status": "paid", "currency": "usd", "amount_total": 2500}},
            })
            self.assertEqual(st_unk, 404)

            # Valid server-created binding credit (with payment_intent_id recorded)
            evt = {
                "id": "evt_100",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": binding["binding_id"],
                        "payment_intent": "pi_test_100",
                        "charge": "ch_test_100",
                        "payment_status": "paid",
                        "currency": "usd",
                        "amount_total": 2500,
                    }
                },
            }
            st1, body1 = _post_stripe(evt)
            self.assertEqual(st1, 200)
            self.assertEqual(json.loads(body1.decode())["wallet"]["balance_cents"], 2500)

            # Duplicate event must NOT double-credit
            st2, body2 = _post_stripe(evt)
            self.assertEqual(st2, 200)
            self.assertEqual(json.loads(body2.decode())["wallet"]["balance_cents"], 2500)

            # Payment-level deduplication: a DIFFERENT event ID for the SAME binding_id must NOT double-credit!
            evt_diff_id = {**evt, "id": "evt_100_different_event_id"}
            st3, body3 = _post_stripe(evt_diff_id)
            self.assertEqual(st3, 200)
            self.assertEqual(json.loads(body3.decode())["status"], "ALREADY_SETTLED")
            self.assertEqual(json.loads(body3.decode())["wallet"]["balance_cents"], 2500)

            # Cumulative refund via payment_intent (without binding_id): first $10, then cumulative $15
            st_r1, body_r1 = _post_stripe({
                "id": "evt_ref_1",
                "type": "charge.refunded",
                "data": {"object": {"id": "ch_test_100", "payment_intent": "pi_test_100", "currency": "usd", "amount_refunded": 1000}},
            })
            self.assertEqual(st_r1, 200)
            self.assertEqual(json.loads(body_r1.decode())["wallet"]["balance_cents"], 1500)

            st_r2, body_r2 = _post_stripe({
                "id": "evt_ref_2",
                "type": "charge.refunded",
                "data": {"object": {"id": "ch_test_100", "payment_intent": "pi_test_100", "currency": "usd", "amount_refunded": 1500}},
            })
            self.assertEqual(st_r2, 200)
            self.assertEqual(json.loads(body_r2.decode())["wallet"]["balance_cents"], 1000)

    def test_real_scheduler_loop_iteration_no_unboundlocal_and_nonblocking(self):
        import asyncio
        from unittest.mock import AsyncMock
        from control_plane.scheduler import CronScheduler
        from control_plane.ha_coordinator import HACoordinator
        from control_plane.state import state

        sched = CronScheduler()
        sched.is_running = True
        mock_ws = AsyncMock()
        state.worker_sockets["w-loop-1"] = mock_ws
        HACoordinator.enqueue_replica_message(HACoordinator.get_node_id(), "w-loop-1", {"type": "PING"})

        async def _run_one_tick():
            async def _stop_after_sleep(_secs):
                sched.is_running = False

            with (
                patch("control_plane.scheduler.asyncio.sleep", side_effect=_stop_after_sleep),
                patch.dict(os.environ, {"OPENMODAL_HOSTING_RUNTIME": "docker", "OPENMODAL_BACKUP_DIR": ""}),
                patch("control_plane.hosting.HostingPlatform.process_pending_webhook_deployments", return_value=0) as wh_mock,
            ):
                await sched._loop()
                await sched.drain(timeout=2.0)
                wh_mock.assert_called_once()

        try:
            asyncio.run(_run_one_tick())
        finally:
            state.worker_sockets.pop("w-loop-1", None)
            from control_plane.hosting import HostingPlatform
            HostingPlatform._shutdown_event.clear()

        mock_ws.send_json.assert_awaited_once_with({"type": "PING"})
        self.assertEqual(HACoordinator.fetch_pending_replica_messages(HACoordinator.get_node_id()), [])

        # FastAPI lifespan shutdown must await scheduler.drain()
        from control_plane.main import app as fastapi_app, lifespan
        with (
            patch("control_plane.main.scheduler.start"),
            patch("control_plane.main.autoscaler.start"),
            patch("control_plane.main.autoscaler.stop"),
            patch("control_plane.main.scheduler.drain", new_callable=AsyncMock) as drain_mock,
        ):
            async def _enter_exit():
                async with lifespan(fastapi_app):
                    pass
            asyncio.run(_enter_exit())
            drain_mock.assert_awaited_once()
            from control_plane.hosting import HostingPlatform
            HostingPlatform._shutdown_event.clear()

    def test_live_docker_hosting_deploy_healthcheck_and_rollback(self):
        import re
        import shutil
        import urllib.request
        import uuid
        import socket
        require_live = os.getenv("OPENMODAL_REQUIRE_LIVE_DOCKER", "").strip() == "1"
        if not shutil.which("docker"):
            if require_live:
                self.fail("docker CLI required when OPENMODAL_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("docker CLI not installed")
        info = subprocess.run(["docker", "info"], capture_output=True, text=True, timeout=10)
        if info.returncode != 0:
            if require_live:
                self.fail(f"Docker daemon required when OPENMODAL_REQUIRE_LIVE_DOCKER=1: {info.stderr}")
            self.skipTest("Docker daemon not running")
        has_base = subprocess.run(["docker", "image", "inspect", "python:3.10-slim"], capture_output=True, timeout=10)
        if has_base.returncode != 0:
            if require_live:
                self.fail("python:3.10-slim base image required when OPENMODAL_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("python:3.10-slim base image not cached locally")

        from control_plane.hosting import HostingPlatform

        tag_v1 = f"openmodal-live-test:{uuid.uuid4().hex[:8]}-v1"
        tag_v2 = f"openmodal-live-test:{uuid.uuid4().hex[:8]}-v2"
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
            custom_domain="live-http.openmodal.local",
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
        caddy_name = f"openmodal-live-caddy-{uuid.uuid4().hex[:8]}"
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
            rendered = gw_cfg.read_text().replace("live-http.openmodal.local", f"http://live-http.openmodal.local:{caddy_listen}")
            if not linux_host_net:
                rendered = rendered.replace("127.0.0.1:", "host.docker.internal:")
            proxy_cfg.write_text(rendered)
            subprocess.run(["docker", "exec", caddy_name, "caddy", "reload", "--config", "/etc/caddy/Caddyfile"], check=True, capture_output=True, timeout=15)
            for _ in range(15):
                try:
                    req = urllib.request.Request(
                        f"http://127.0.0.1:{caddy_port}/{expected_file}",
                        headers={"Host": "live-http.openmodal.local"},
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
                {"OPENMODAL_HOSTING_RUNTIME": "docker", "OPENMODAL_GATEWAY_CONFIG_PATH": str(gw_cfg)},
            ):
                d1 = HostingPlatform.deploy_app(app["app_id"], "org-live-dkr", "sha-live-1", tag_v1)
                self.assertEqual(d1["status"], "ACTIVE")
                self.assertTrue(d1["image_digest"].startswith("sha256:"))
                cfg1 = gw_cfg.read_text()
                self.assertIn("live-http.openmodal.local", cfg1)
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
                if cname.strip().startswith(f"openmodal-app-{app['app_id']}-"):
                    subprocess.run(["docker", "rm", "-f", cname.strip()], capture_output=True)
            subprocess.run(["docker", "rmi", "-f", tag_v1, tag_v2], capture_output=True)

    def test_gpu_zero_free_vram_is_not_treated_as_full_free(self):
        from control_plane.gpu_manager import GPUInventoryManager

        GPUInventoryManager.register_worker_gpus(
            "w-gpu-zero",
            [{"uuid": "GPU-ZERO-FREE", "name": "NVIDIA A100", "vram_total_mb": 81920, "vram_free_mb": 0}],
        )
        # Must NOT allocate a 0-free-VRAM GPU when 1024 MB is required
        self.assertEqual(GPUInventoryManager.allocate_gpu("t-need-vram", required_vram_mb=1024), [])

    def test_live_docker_managed_redis_connectivity(self):
        import shutil
        import socket
        import subprocess
        from control_plane.hosting import HostingPlatform
        from control_plane.database import get_db
        from control_plane.security import decrypt_secret_payload

        require_live = os.getenv("OPENMODAL_REQUIRE_LIVE_DOCKER") == "1"
        if not shutil.which("docker"):
            if require_live:
                self.fail("Docker CLI missing while OPENMODAL_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker CLI not installed")
        if subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            if require_live:
                self.fail("Docker daemon unreachable while OPENMODAL_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker daemon unreachable")
        if subprocess.run(["docker", "image", "inspect", "redis:7-alpine"], capture_output=True).returncode != 0:
            pull = subprocess.run(["docker", "pull", "redis:7-alpine"], capture_output=True, text=True, timeout=60)
            if pull.returncode != 0:
                if require_live:
                    self.fail(f"redis:7-alpine unavailable while OPENMODAL_REQUIRE_LIVE_DOCKER=1: {pull.stderr}")
                self.skipTest("redis:7-alpine image not cached and could not be pulled")

        sid = None
        try:
            with patch.dict(os.environ, {"OPENMODAL_HOSTING_RUNTIME": "docker"}):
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

            port_out = subprocess.run(
                ["docker", "port", f"openmodal-svc-{sid}", "6379/tcp"],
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
                        sock.sendall(b"SET openmodal:e2e verified\r\n")
                        set_resp = sock.recv(1024).decode("utf-8", errors="replace")
                        self.assertTrue(set_resp.startswith("+OK"), f"Unexpected SET reply: {set_resp!r}")

                        sock.sendall(b"GET openmodal:e2e\r\n")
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
            subprocess.run(["docker", "rm", "-f", f"openmodal-svc-{sid}"], capture_output=True, check=True, timeout=10)
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    f"openmodal-svc-{sid}",
                    "-p",
                    "127.0.0.1::6379",
                    "-v",
                    f"openmodal-svc-{sid}-data:/data",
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
                ["docker", "port", f"openmodal-svc-{sid}", "6379/tcp"],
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
                        sock2.sendall(b"GET openmodal:e2e\r\n")
                        get_resp2 = sock2.recv(1024).decode("utf-8", errors="replace")
                        self.assertIn("verified", get_resp2)
                        break
                except OSError:
                    time.sleep(0.2)
            else:
                self.fail("Managed Redis volume did not persist across container replacement")
        finally:
            if sid:
                subprocess.run(["docker", "rm", "-f", f"openmodal-svc-{sid}"], capture_output=True)
                subprocess.run(["docker", "volume", "rm", "-f", f"openmodal-svc-{sid}-data"], capture_output=True)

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
                {"OPENMODAL_VLLM_URL": f"http://127.0.0.1:{port}/v1", "OPENMODAL_VLLM_API_KEY": "sk-vllm-secret"},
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
        self.assertEqual(seen_envs[0].get("OPENMODAL_GIT_ASKPASS_TOKEN"), "glpat_super_secret_tok")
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
                app = HostingPlatform.create_app("org-gw-probe", proj["project_id"], env["env_id"], "gw-app", custom_domain="probe.openmodal.local")

                with patch.dict(
                    os.environ,
                    {
                        "OPENMODAL_HOSTING_RUNTIME": "docker",
                        "OPENMODAL_GATEWAY_CONFIG_PATH": cfg_path,
                        "OPENMODAL_GATEWAY_PROBE_URL": f"http://127.0.0.1:{gw_port}",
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

    def test_browser_sandbox_enforces_dns_redirect_and_isolated_runtime(self):
        import json
        import socket
        import subprocess

        # 1. DNS resolution returning private/metadata IP must be blocked
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 443))]):
            with self.assertRaises(ValueError):
                BrowserSandboxRunner.validate_target_url("https://rebind.example/meta", strict_dns=True)

        # 2. Must fail closed when requested gVisor/Kata runtime is unavailable on host
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]):
            with patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(["docker", "info"], 0, stdout='{"runc":{}}', stderr=""),
            ):
                with self.assertRaises(RuntimeError):
                    BrowserSandboxRunner.execute_session("org-b", "ws-1", "https://example.com", runtime="gvisor")
                with self.assertRaises(RuntimeError):
                    BrowserSandboxRunner.execute_session("org-b", "ws-1", "https://example.com", runtime="kata")

        # 3. Verify execution runs strictly in isolated container with hardened flags (not in control plane)
        captured_cmds = []

        def _fake_run(cmd, **kwargs):
            captured_cmds.append(cmd)
            if cmd[1:3] == ["info", "--format"]:
                return subprocess.CompletedProcess(cmd, 0, stdout='{"runc":{},"runsc":{"path":"/usr/bin/runsc"}}', stderr="")
            if cmd[1:3] == ["network", "inspect"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="true\n", stderr="")
            return subprocess.CompletedProcess(
                cmd,
                0,
                stdout=json.dumps({"http_status": 200, "title": "Example", "content_excerpt": "Isolated OK"}) + "\n",
                stderr="",
            )

        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]), patch(
            "shutil.which", return_value="/usr/bin/docker"
        ), patch("subprocess.run", side_effect=_fake_run):
            # Must fail closed by default when no --internal egress network + proxy is configured
            with patch.dict(os.environ, {}, clear=False):
                os.environ.pop("OPENMODAL_BROWSER_EGRESS_NETWORK", None)
                os.environ.pop("OPENMODAL_BROWSER_EGRESS_PROXY", None)
                os.environ.pop("OPENMODAL_ALLOW_UNFILTERED_SANDBOX_EGRESS", None)
                with self.assertRaisesRegex(RuntimeError, "genuine network-level egress policy required"):
                    BrowserSandboxRunner.execute_session("org-b", "ws-1", "https://example.com", runtime="gvisor")
            # With --internal network + filtering proxy configured, passes --network=<egress_net> + proxy env
            with patch.dict(
                os.environ,
                {
                    "OPENMODAL_BROWSER_EGRESS_NETWORK": "openmodal-egress",
                    "OPENMODAL_BROWSER_EGRESS_PROXY": "http://10.89.0.2:3128",
                },
            ):
                res = BrowserSandboxRunner.execute_session(
                    "org-b",
                    "ws-1",
                    "https://example.com",
                    runtime="gvisor",
                    selector="body",
                    allowed_domains=["example.com"],
                )
        self.assertEqual(res["status"], "COMPLETED")
        self.assertEqual(res["isolated_runtime"], "runsc")
        self.assertEqual(res["title"], "Example")
        run_cmd = captured_cmds[-1]
        self.assertIn("--runtime=runsc", run_cmd)
        self.assertIn("--cap-drop=ALL", run_cmd)
        self.assertIn("--security-opt=no-new-privileges:true", run_cmd)
        self.assertIn("--read-only", run_cmd)
        self.assertIn("--user=65534:65534", run_cmd)
        self.assertIn("--network=openmodal-egress", run_cmd)
        self.assertIn("HTTP_PROXY=http://10.89.0.2:3128", run_cmd)

        # 3b. Verify network_mode='none' passes --network=none
        with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]), patch(
            "shutil.which", return_value="/usr/bin/docker"
        ), patch("subprocess.run", side_effect=_fake_run):
            captured_cmds.clear()
            BrowserSandboxRunner.execute_session("org-b", "ws-1", "https://example.com", runtime="gvisor", network_mode="none")
            self.assertIn("--network=none", captured_cmds[-1])

        # 4. Verify generated sandbox script enforces redirect & egress domain restrictions
        script = BrowserSandboxRunner._build_sandbox_browser_script("https://example.com", "body", 5000, ["example.com"])
        self.assertIn("max_redirects=0", script)
        self.assertIn("Blocked by egress allowlist", script)
        self.assertIn("Blocked non-public DNS IP", script)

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

    def test_browser_runtime_resolver_edge_cases(self):
        import socket
        import subprocess

        with patch("shutil.which", return_value=None):
            with self.assertRaises(RuntimeError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("gvisor")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 1, stdout="", stderr="err")
        ):
            with self.assertRaises(RuntimeError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("gvisor")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, stdout="not-json", stderr="")
        ):
            with self.assertRaises(RuntimeError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("gvisor")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, stdout='{"kata-runtime":{}}', stderr="")
        ):
            self.assertEqual(BrowserSandboxRunner._resolve_isolated_docker_runtime("kata"), "kata-runtime")
            # Requesting firecracker MUST NOT fall back to kata-runtime
            with self.assertRaises(RuntimeError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("firecracker")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, stdout='{"firecracker":{}}', stderr="")
        ):
            self.assertEqual(BrowserSandboxRunner._resolve_isolated_docker_runtime("firecracker"), "firecracker")
        with patch("shutil.which", return_value="/usr/bin/docker"), patch(
            "subprocess.run", return_value=subprocess.CompletedProcess(["docker"], 0, stdout='{"runc":{}}', stderr="")
        ):
            with self.assertRaises(ValueError):
                BrowserSandboxRunner._resolve_isolated_docker_runtime("docker")
        with patch("socket.getaddrinfo", side_effect=socket.gaierror("offline")):
            self.assertEqual(BrowserSandboxRunner.validate_target_url("https://example.com", strict_dns=False), "https://example.com")
            with self.assertRaises(ValueError):
                BrowserSandboxRunner.validate_target_url("https://example.com", strict_dns=True)

    def test_live_multiprocess_control_plane_failover_and_worker_execution(self):
        import json
        import shutil
        import socket
        import subprocess
        import sys
        import urllib.request
        import uuid

        pg_url = (
            os.getenv("OPENMODAL_TEST_POSTGRES_URL")
            or os.getenv("OPENMODAL_POSTGRES_TEST_URL")
            or os.getenv("OPENMODAL_TEST_DATABASE_URL")
            or os.getenv("OPENMODAL_DATABASE_URL")
            or ""
        ).strip()
        if not pg_url.startswith("postgres"):
            if os.getenv("OPENMODAL_REQUIRE_POSTGRES") == "1":
                self.fail("PostgreSQL URL missing while OPENMODAL_REQUIRE_POSTGRES=1")
            self.skipTest("PostgreSQL URL not configured for multi-process control-plane failover test")
        require_live = os.getenv("OPENMODAL_REQUIRE_LIVE_DOCKER") == "1"
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            if require_live:
                self.fail("Docker daemon unavailable while OPENMODAL_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker daemon unavailable")
        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        p1 = _free_port()
        p2 = _free_port()
        api_key = f"om_live_{uuid.uuid4().hex}"
        cluster_token = f"om_cluster_{uuid.uuid4().hex}"
        repo_root = str(Path(__file__).resolve().parent.parent)
        runtime_python = sys.executable
        if subprocess.run(
            [runtime_python, "-c", "import uvicorn, websockets, docker, openmodal"],
            cwd=repo_root,
            env={**os.environ, "PYTHONPATH": f"{repo_root}{os.pathsep}{os.path.join(repo_root, 'sdk')}"},
            capture_output=True,
        ).returncode != 0:
            venv_py = os.path.join(repo_root, ".venv", "bin", "python")
            if os.path.exists(venv_py) and subprocess.run(
                [venv_py, "-c", "import uvicorn, websockets, docker, openmodal"],
                cwd=repo_root,
                env={**os.environ, "PYTHONPATH": f"{repo_root}{os.pathsep}{os.path.join(repo_root, 'sdk')}"},
                capture_output=True,
            ).returncode == 0:
                runtime_python = venv_py
            else:
                if require_live:
                    self.fail("uvicorn/websockets/docker/openmodal unavailable while OPENMODAL_REQUIRE_LIVE_DOCKER=1")
                self.skipTest("uvicorn/websockets/docker/openmodal not installed in active Python or .venv")

        # Cloudpickle payloads must be produced and executed with the same Python minor version.
        smoke_image = subprocess.check_output(
            [runtime_python, "-c", "import sys; print(f'python:{sys.version_info.major}.{sys.version_info.minor}-slim')"],
            text=True,
        ).strip()
        if subprocess.run(["docker", "image", "inspect", smoke_image], capture_output=True).returncode != 0:
            if require_live:
                self.fail(f"{smoke_image} missing while OPENMODAL_REQUIRE_LIVE_DOCKER=1")
            self.skipTest(f"{smoke_image} not cached locally")

        base_env = {
            **os.environ,
            "PYTHONPATH": f"{repo_root}{os.pathsep}{os.path.join(repo_root, 'sdk')}",
            "OPENMODAL_DATABASE_URL": pg_url,
            "OPENMODAL_API_KEY": api_key,
            "OPENMODAL_CLUSTER_TOKEN": cluster_token,
            "OPENMODAL_HOST": "127.0.0.1",
            "no_proxy": "127.0.0.1,localhost",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        procs = []

        def _urlopen(req_or_url, timeout: float = 2.0):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            return opener.open(req_or_url, timeout=timeout)

        def _wait_ready(proc, port: int, timeout: float = 25.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < timeout + (deadline - timeout):
                if proc.poll() is not None:
                    out = proc.stdout.read() if proc.stdout else ""
                    self.fail(f"Control plane on port {port} exited early ({proc.returncode}):\n{out}")
                try:
                    with _urlopen(f"http://127.0.0.1:{port}/health/ready", timeout=2) as r:
                        if r.status == 200:
                            return
                except Exception:
                    time.sleep(0.25)
            out = ""
            if proc.poll() is None:
                proc.terminate()
                try:
                    out = proc.communicate(timeout=3)[0] or ""
                except Exception:
                    pass
            elif proc.stdout:
                out = proc.stdout.read() or ""
            self.fail(f"Control plane on port {port} never became ready:\n{out}")

        def _wait_workers(port: int, min_count: int, region: str, timeout: float = 25.0):
            deadline = time.monotonic() + timeout
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/status",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            while time.monotonic() < deadline:
                try:
                    with _urlopen(req, timeout=2) as r:
                        if r.status == 200:
                            data = json.loads(r.read().decode("utf-8"))
                            matched = [w for w in data.get("workers", []) if w.get("region") == region]
                            if len(matched) >= min_count:
                                return
                except Exception:
                    pass
                time.sleep(0.25)
            self.fail(f"Expected >= {min_count} workers in region '{region}' on port {port}")

        def _run_sdk_task(port: int, region: str, value: int) -> dict:
            code = (
                "import os, openmodal\n"
                "app = openmodal.App('mp-failover-e2e')\n"
                f"@app.function(image='{smoke_image}', region='{region}', timeout=45)\n"
                "def square(v):\n"
                "    return {'answer': v * v, 'docker': os.path.exists('/.dockerenv')}\n"
                f"res = square.remote({value})\n"
                f"assert res == {{'answer': {value * value}, 'docker': True}}, res\n"
                "print(res['answer'])\n"
            )
            env = {**base_env, "OPENMODAL_CONTROL_PLANE_URL": f"http://127.0.0.1:{port}"}
            out = subprocess.run(
                [runtime_python, "-c", code],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(out.returncode, 0, f"SDK task failed:\nSTDOUT:\n{out.stdout}\nSTDERR:\n{out.stderr}")
            return {"answer": int(out.stdout.strip().splitlines()[-1])}

        try:
            cp1 = subprocess.Popen(
                [runtime_python, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(p1)],
                cwd=repo_root,
                env={**base_env, "OPENMODAL_PORT": str(p1)},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            procs.append(cp1)
            _wait_ready(cp1, p1)

            for _ in range(2):
                w = subprocess.Popen(
                    [runtime_python, "-u", "agent/worker.py", "--server", f"http://127.0.0.1:{p1}", "--region", "mp-e2e-1", "--max-containers", "1"],
                    cwd=repo_root,
                    env=base_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                procs.append(w)
            _wait_workers(p1, 2, "mp-e2e-1")

            res1 = _run_sdk_task(p1, "mp-e2e-1", 9)
            self.assertEqual(res1["answer"], 81)

            # Simulate control-plane 1 failure & failover to control-plane 2 sharing the same PostgreSQL DB
            cp1.terminate()
            cp1.wait(timeout=10)

            cp2 = subprocess.Popen(
                [runtime_python, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(p2)],
                cwd=repo_root,
                env={**base_env, "OPENMODAL_PORT": str(p2)},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            procs.append(cp2)
            _wait_ready(cp2, p2)

            w3 = subprocess.Popen(
                [runtime_python, "-u", "agent/worker.py", "--server", f"http://127.0.0.1:{p2}", "--region", "mp-e2e-2", "--max-containers", "1"],
                cwd=repo_root,
                env=base_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            procs.append(w3)
            _wait_workers(p2, 1, "mp-e2e-2")

            res2 = _run_sdk_task(p2, "mp-e2e-2", 12)
            self.assertEqual(res2["answer"], 144)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.terminate()
            for p in procs:
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                if p.stdout:
                    p.stdout.close()

    def test_live_fastapi_rbac_tenant_isolation_and_audit_chain(self):
        import json
        import socket
        import subprocess
        import sys
        import tempfile
        import urllib.error
        import urllib.request
        import uuid
        from control_plane.database import Database

        repo_root = str(Path(__file__).resolve().parent.parent)
        runtime_python = sys.executable
        if subprocess.run([runtime_python, "-c", "import uvicorn, fastapi"], capture_output=True).returncode != 0:
            venv_py = os.path.join(repo_root, ".venv", "bin", "python")
            if os.path.exists(venv_py) and subprocess.run([venv_py, "-c", "import uvicorn, fastapi"], capture_output=True).returncode == 0:
                runtime_python = venv_py
            else:
                self.skipTest("uvicorn/fastapi unavailable")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "rbac_e2e.db")
            with patch.object(config, "DB_PATH", Path(db_path)), patch.object(config, "DATABASE_URL", ""):
                from control_plane.database import init_db
                init_db()
                org_a = Database.create_organization("rbac-org-a")["org_id"]
                org_b = Database.create_organization("rbac-org-b")["org_id"]
                viewer_tok = Database.create_api_key("viewer-a", org_a, role="viewer")["token"]
                member_tok = Database.create_api_key("member-a", org_a, role="member")["token"]
                admin_a_tok = Database.create_api_key("admin-a", org_a, role="admin")["token"]
                admin_b_tok = Database.create_api_key("admin-b", org_b, role="admin")["token"]

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = int(s.getsockname()[1])

            env = {
                **os.environ,
                "PYTHONPATH": f"{repo_root}{os.pathsep}{os.path.join(repo_root, 'sdk')}",
                "OPENMODAL_DB_PATH": db_path,
                "OPENMODAL_DATABASE_URL": "",
                "OPENMODAL_API_KEY": f"om_root_{uuid.uuid4().hex}",
                "OPENMODAL_CLUSTER_TOKEN": f"om_cluster_{uuid.uuid4().hex}",
                "OPENMODAL_HOST": "127.0.0.1",
                "OPENMODAL_PORT": str(port),
                "no_proxy": "127.0.0.1,localhost",
                "NO_PROXY": "127.0.0.1,localhost",
            }
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            proc = subprocess.Popen(
                [runtime_python, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(port)],
                cwd=repo_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

            def _req(method: str, path: str, token: str, body=None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Authorization": f"Bearer {token}"}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
                try:
                    with opener.open(req, timeout=5) as r:
                        raw = r.read().decode("utf-8")
                        return r.status, (json.loads(raw) if raw else {})
                except urllib.error.HTTPError as exc:
                    raw = exc.read().decode("utf-8")
                    return exc.code, (json.loads(raw) if raw else {})

            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        self.fail(f"Control plane exited early:\n{proc.stdout.read()}")
                    try:
                        with opener.open(f"http://127.0.0.1:{port}/health/ready", timeout=2) as r:
                            if r.status == 200:
                                break
                    except Exception:
                        time.sleep(0.2)
                else:
                    self.fail("Control plane never became ready for RBAC E2E")

                # 1. Viewer cannot mutate hosting, workspaces, browser sessions, or enroll tokens
                self.assertEqual(_req("GET", "/v1/hosting/templates", viewer_tok)[0], 200)
                self.assertEqual(_req("GET", "/v1/gpus", viewer_tok)[0], 200)
                self.assertEqual(_req("POST", "/v1/hosting/projects", viewer_tok, {"name": "p1"})[0], 403)
                self.assertEqual(_req("POST", "/v1/agents/workspaces", viewer_tok, {"name": "ws1"})[0], 403)
                self.assertEqual(_req("POST", "/v1/security/workers/enroll-token", viewer_tok, {})[0], 403)
                self.assertEqual(_req("POST", "/v1/agents/browser/session", viewer_tok, {"target_url": "https://example.com"})[0], 403)

                # 2. Member can create workspaces & DAG workflows, but cannot call admin security endpoints
                self.assertEqual(_req("POST", "/v1/security/workers/enroll-token", member_tok, {})[0], 403)
                self.assertEqual(_req("GET", "/v1/security/audit-logs/verify", member_tok)[0], 403)
                self.assertEqual(_req("GET", "/v1/security/audit-logs", viewer_tok)[0], 200)
                self.assertEqual(_req("POST", "/v1/agents/workspaces", member_tok, {"name": "ws-mem"})[0], 200)

                st_dag, dag_body = _req(
                    "POST",
                    "/v1/workflows/dag",
                    member_tok,
                    {"workflow_name": "tenant-dag", "steps": [{"step_id": "s1", "action": "echo ok"}]},
                )
                self.assertEqual(st_dag, 200)
                run_id = dag_body["run_id"]

                # 3. Cross-tenant isolation: org_b admin cannot read org_a workflow run
                self.assertEqual(_req("GET", f"/v1/workflows/dag/{run_id}", admin_a_tok)[0], 200)
                self.assertEqual(_req("GET", f"/v1/workflows/dag/{run_id}", admin_b_tok)[0], 404)

                # 4. Only root can mint tokens for shared workers.
                endpoint = "/v1/security/workers/enroll-token"
                self.assertEqual(_req("POST", endpoint, admin_a_tok, {"max_uses": 1})[0], 403)
                self.assertEqual(_req("POST", endpoint, env["OPENMODAL_API_KEY"], {"max_uses": 1})[0], 200)
                st_ver, ver_body = _req("GET", "/v1/security/audit-logs/verify", admin_a_tok)
                self.assertEqual(st_ver, 200)
                self.assertTrue(ver_body["valid"])
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                if proc.stdout:
                    proc.stdout.close()

    def test_live_postgres_backup_and_disaster_recovery(self):
        import shutil
        import subprocess
        import tempfile
        import uuid
        from urllib.parse import urlparse, urlunparse

        pg_url = (
            os.getenv("OPENMODAL_TEST_POSTGRES_URL")
            or os.getenv("OPENMODAL_POSTGRES_TEST_URL")
            or os.getenv("OPENMODAL_TEST_DATABASE_URL")
            or ""
        ).strip()
        if not pg_url.startswith("postgres"):
            if os.getenv("OPENMODAL_REQUIRE_POSTGRES") == "1":
                self.fail("PostgreSQL URL missing while OPENMODAL_REQUIRE_POSTGRES=1")
            self.skipTest("PostgreSQL URL not configured")
        if not shutil.which("pg_dump") or not shutil.which("psql"):
            self.skipTest("pg_dump / psql CLI not installed")

        import psycopg
        parsed = urlparse(pg_url)
        admin_url = urlunparse(parsed._replace(path="/postgres"))
        dr_db = f"openmodal_dr_{uuid.uuid4().hex[:10]}"
        dr_url = urlunparse(parsed._replace(path=f"/{dr_db}"))

        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {dr_db}")
        try:
            with patch.object(config, "DATABASE_URL", dr_url):
                from control_plane.database import Database, init_db
                init_db()
                org_id = Database.create_organization("dr-org")["org_id"]
                key_tok = Database.create_api_key("dr-key", org_id=org_id, role="member")["token"]
                Database.topup_wallet(org_id, 25.0)

            with tempfile.TemporaryDirectory() as tmpdir:
                dump_file = os.path.join(tmpdir, "dr_backup.sql")
                subprocess.run(
                    ["pg_dump", "--no-owner", "--no-privileges", "-f", dump_file, dr_url],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                with psycopg.connect(admin_url, autocommit=True) as conn:
                    conn.execute(f"DROP DATABASE {dr_db} WITH (FORCE)")
                    conn.execute(f"CREATE DATABASE {dr_db}")
                subprocess.run(
                    ["psql", "-v", "ON_ERROR_STOP=1", "-f", dump_file, dr_url],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            with patch.object(config, "DATABASE_URL", dr_url):
                from control_plane.database import Database
                self.assertEqual(Database.validate_token(key_tok)["org_id"], org_id)
                self.assertEqual(Database.get_wallet(org_id)["balance_usd"], 25.0)
        finally:
            with psycopg.connect(admin_url, autocommit=True) as conn:
                conn.execute(f"DROP DATABASE IF EXISTS {dr_db} WITH (FORCE)")

    def test_temporal_and_inference_engine_adapters_fail_closed(self):
        import asyncio
        from control_plane.agent_platform import InferenceEngineAdapter, TemporalWorkflowAdapter

        # 1. InferenceEngineAdapter fails closed unless endpoint URL is configured
        probes = InferenceEngineAdapter.probe_engines()
        self.assertIn("vllm", probes)
        self.assertIn("sglang", probes)
        self.assertIn("llama_cpp", probes)
        with self.assertRaises(ValueError):
            InferenceEngineAdapter.resolve_endpoint("unknown-engine")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENMODAL_VLLM_URL", None)
            with self.assertRaises(RuntimeError):
                InferenceEngineAdapter.resolve_endpoint("vllm")
        with patch.dict(os.environ, {"OPENMODAL_VLLM_URL": "http://127.0.0.1:8001/v1"}):
            self.assertEqual(InferenceEngineAdapter.resolve_endpoint("vllm"), "http://127.0.0.1:8001/v1")

        with patch.dict(os.environ, {"OPENMODAL_TEMPORAL_ADDRESS": ""}):
            with self.assertRaisesRegex(RuntimeError, "Temporal service address"):
                asyncio.run(TemporalWorkflowAdapter.execute_workflow(
                    org_id="org-tmp", workflow_name="wf-fail-closed", steps=[{"action": "sleep", "seconds": 1}],
                ))
            with self.assertRaises(RuntimeError):
                asyncio.run(TemporalWorkflowAdapter.create_temporal_worker())
        invalid_steps = ([], [{"action": "missing", "seconds": 1}], [{"action": "sleep", "seconds": 0}])
        for steps in invalid_steps:
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                asyncio.run(TemporalWorkflowAdapter.execute_workflow(
                    org_id="org-tmp", workflow_name="wf-invalid", steps=steps,
                ))
        with self.assertRaises(ValueError):
            asyncio.run(TemporalWorkflowAdapter.execute_workflow(
                org_id="org-tmp", workflow_name="", steps=[{"action": "sleep", "seconds": 1}],
            ))
        Database.kv_set("temporal_workflows", "tenant-dict", {"namespace": "default"}, "org-tmp")
        with self.assertRaises(PermissionError):
            asyncio.run(TemporalWorkflowAdapter.get_workflow_status("tenant-dict", org_id="org-tmp"))

    def test_live_temporal_timer_worker_status_cancellation_and_ownership(self):
        import asyncio
        from temporalio.testing import WorkflowEnvironment

        async def qualify():
            async with await WorkflowEnvironment.start_local() as environment:
                settings = {
                    "OPENMODAL_TEMPORAL_ADDRESS": environment.client.service_client.config.target_host,
                    "OPENMODAL_TEMPORAL_NAMESPACE": environment.client.namespace,
                    "OPENMODAL_TEMPORAL_TASK_QUEUE": "openmodal-qualification-timers",
                }
                with patch.dict(os.environ, settings):
                    async with await TemporalWorkflowAdapter.create_temporal_worker():
                        completed = await TemporalWorkflowAdapter.execute_workflow(
                            org_id="org-timer", workflow_name="complete", steps=[{"action": "sleep", "seconds": 1}],
                        )
                        workflow_id = completed["workflow_id"]
                        self.assertEqual(completed["status"], "STARTED")
                        handle = environment.client.get_workflow_handle(workflow_id)
                        self.assertEqual(await asyncio.wait_for(handle.result(), 20), [1])
                        status = await TemporalWorkflowAdapter.get_workflow_status(workflow_id, org_id="org-timer")
                        self.assertEqual(status["status"], "COMPLETED")

                        started = await TemporalWorkflowAdapter.execute_workflow(
                            org_id="org-timer", workflow_name="cancel", steps=[{"action": "sleep", "seconds": 300}],
                        )
                        workflow_id = started["workflow_id"]
                        with self.assertRaises(PermissionError):
                            await TemporalWorkflowAdapter.cancel_workflow(workflow_id, org_id="org-other")
                        result = await TemporalWorkflowAdapter.cancel_workflow(workflow_id, org_id="org-timer")
                        self.assertEqual(result["status"], "CANCEL_REQUESTED")
                        deadline = asyncio.get_running_loop().time() + 15
                        while asyncio.get_running_loop().time() < deadline:
                            status = await TemporalWorkflowAdapter.get_workflow_status(workflow_id, org_id="org-timer")
                            if status["status"] == "CANCELED":
                                break
                            await asyncio.sleep(0.05)
                        self.assertEqual(status["status"], "CANCELED")

                        Database.save_provider_resource(
                            "temporal", "missing-run", "org-timer", {"namespace": environment.client.namespace},
                        )
                        with self.assertRaisesRegex(RuntimeError, "status failed"):
                            await TemporalWorkflowAdapter.get_workflow_status("missing-run", org_id="org-timer")
                        with self.assertRaisesRegex(RuntimeError, "cancellation failed"):
                            await TemporalWorkflowAdapter.cancel_workflow("missing-run", org_id="org-timer")

        asyncio.run(asyncio.wait_for(qualify(), 90))

    def test_live_caddy_https_tls_termination_and_traefik_config(self):
        import shutil
        import socket
        import ssl
        import subprocess
        import tempfile
        import threading
        import urllib.request
        import uuid
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
        from control_plane.networking import generate_traefik_dynamic_config

        # 1. Traefik dynamic config validation
        traefik_cfg = generate_traefik_dynamic_config([{"domain": "tls-e2e.openmodal.local", "upstream": "127.0.0.1:8080"}])
        self.assertEqual(traefik_cfg["http"]["routers"]["app-0"]["entryPoints"], ["websecure"])
        self.assertEqual(traefik_cfg["http"]["services"]["app-0"]["loadBalancer"]["servers"][0]["url"], "http://127.0.0.1:8080")

        require_live = os.getenv("OPENMODAL_REQUIRE_LIVE_DOCKER") == "1"
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            if require_live:
                self.fail("Docker unavailable while OPENMODAL_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker unavailable")
        if subprocess.run(["docker", "image", "inspect", "caddy:2-alpine"], capture_output=True).returncode != 0:
            if require_live:
                self.fail("caddy:2-alpine missing while OPENMODAL_REQUIRE_LIVE_DOCKER=1")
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
        caddy_name = f"openmodal-tls-e2e-{uuid.uuid4().hex[:8]}"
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
                        "/CN=tls-e2e.openmodal.local",
                        "-addext",
                        "subjectAltName=DNS:tls-e2e.openmodal.local,IP:127.0.0.1",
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
                            headers={"Host": "tls-e2e.openmodal.local"},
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

    def test_postgres_connection_pool_reconnect_recovery_and_gitlab_webhook(self):
        import asyncio
        import json
        from starlette.requests import Request
        from control_plane.routes.hosting import gitlab_webhook
        from fastapi import HTTPException

        # 1. GitLab webhook validation + replay deduplication + Merge Request normalization
        async def _call_gitlab(tok: str, body: dict, *, event: str = "Push Hook", uuid_hdr: str = "gl-1"):
            raw = json.dumps(body).encode("utf-8")

            async def _recv():
                return {"type": "http.request", "body": raw, "more_body": False}

            req = Request({"type": "http", "method": "POST", "path": "/v1/hosting/webhooks/gitlab", "headers": []}, _recv)
            return await gitlab_webhook(req, x_gitlab_token=tok, x_gitlab_event=event, x_gitlab_event_uuid=uuid_hdr)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENMODAL_GITLAB_WEBHOOK_SECRET", None)
            with self.assertRaises(HTTPException) as ctx503:
                asyncio.run(_call_gitlab("tok", {}))
            self.assertEqual(ctx503.exception.status_code, 503)

        with patch.dict(os.environ, {"OPENMODAL_GITLAB_WEBHOOK_SECRET": "gl-secret"}):
            with self.assertRaises(HTTPException) as ctx401:
                asyncio.run(_call_gitlab("wrong", {}))
            self.assertEqual(ctx401.exception.status_code, 401)
            # Missing delivery UUID rejected
            with self.assertRaises(HTTPException) as ctx_empty:
                asyncio.run(_call_gitlab("gl-secret", {}, uuid_hdr=""))
            self.assertEqual(ctx_empty.exception.status_code, 401)
            # First delivery accepted
            res = asyncio.run(
                _call_gitlab(
                    "gl-secret",
                    {"project": {"git_http_url": "https://gitlab.example.com/a/b.git"}, "ref": "refs/heads/main", "checkout_sha": "abc123"},
                    uuid_hdr="gl-uuid-1",
                )
            )
            self.assertEqual(res["status"], "ACCEPTED")
            self.assertEqual(res["delivery_id"], "gl-uuid-1")
            # Replay of same UUID rejected with 401
            with self.assertRaises(HTTPException) as ctx_replay:
                asyncio.run(
                    _call_gitlab(
                        "gl-secret",
                        {"project": {"git_http_url": "https://gitlab.example.com/a/b.git"}, "ref": "refs/heads/main", "checkout_sha": "abc123"},
                        uuid_hdr="gl-uuid-1",
                    )
                )
            self.assertEqual(ctx_replay.exception.status_code, 401)
            # Closed MR ignored cleanly
            res_mr_close = asyncio.run(
                _call_gitlab(
                    "gl-secret",
                    {"object_attributes": {"iid": 42, "action": "close", "target_branch": "main"}},
                    event="Merge Request Hook",
                    uuid_hdr="gl-uuid-mr-close",
                )
            )
            self.assertEqual(res_mr_close["status"], "IGNORED")
            # Open MR normalized with pr_number & head sha
            with patch("control_plane.hosting.HostingPlatform.trigger_webhook_deployments", return_value=[{"task_id": "t-mr"}]) as m_trig:
                res_mr_open = asyncio.run(
                    _call_gitlab(
                        "gl-secret",
                        {
                            "project": {"git_http_url": "https://gitlab.example.com/a/b.git"},
                            "object_attributes": {
                                "iid": 42,
                                "action": "open",
                                "target_branch": "main",
                                "source_branch": "feat-x",
                                "last_commit": {"id": "deadbeef"},
                            },
                        },
                        event="Merge Request Hook",
                        uuid_hdr="gl-uuid-mr-open",
                    )
                )
                self.assertEqual(res_mr_open["status"], "ACCEPTED")
                ev, norm_payload = m_trig.call_args[0]
                self.assertEqual(ev, "pull_request")
                self.assertEqual(norm_payload["pull_request"]["number"], 42)
                self.assertEqual(norm_payload["pull_request"]["head"]["sha"], "deadbeef")

        # 2. Live PostgreSQL connection pool recovery after connection close/drop
        pg_url = (
            os.getenv("OPENMODAL_TEST_POSTGRES_URL")
            or os.getenv("OPENMODAL_POSTGRES_TEST_URL")
            or os.getenv("OPENMODAL_TEST_DATABASE_URL")
            or ""
        ).strip()
        if not pg_url.startswith("postgres"):
            if os.getenv("OPENMODAL_REQUIRE_POSTGRES") == "1":
                self.fail("PostgreSQL URL missing while OPENMODAL_REQUIRE_POSTGRES=1")
            self.skipTest("PostgreSQL URL not configured")

        with patch.object(config, "DATABASE_URL", pg_url):
            from control_plane.db_backend import get_db

            c1 = get_db()
            c1.close()
            # Next connection from pool must succeed transparently
            c2 = get_db()
            try:
                row = c2.execute("SELECT 1 AS ok").fetchone()
                self.assertEqual(row["ok"], 1)
            finally:
                c2.close()

    def test_live_observability_prometheus_metrics_and_jaeger_otlp(self):
        import asyncio
        import json
        import shutil
        import subprocess
        import urllib.request
        import uuid
        from control_plane.observability import export_otlp_span
        from control_plane.routes.metrics import get_prometheus_metrics

        # 1. Verify Prometheus exposition format from /metrics route
        resp = asyncio.run(get_prometheus_metrics())
        body = resp.body.decode("utf-8")
        self.assertIn("# TYPE ", body)

        # 2. Verify live OTLP trace ingestion into Jaeger v2 (jaegertracing/jaeger:2.23.0)
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            self.skipTest("Docker unavailable")
        if subprocess.run(["docker", "image", "inspect", "jaegertracing/jaeger:2.23.0"], capture_output=True).returncode != 0:
            self.skipTest("jaegertracing/jaeger:2.23.0 image not cached locally")

        jname = f"openmodal-jaeger-e2e-{uuid.uuid4().hex[:8]}"
        prev_np = os.environ.get("no_proxy")
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        try:
            subprocess.run(
                [
                    "docker",
                    "run",
                    "-d",
                    "--name",
                    jname,
                    "-p",
                    "127.0.0.1::4318",
                    "-p",
                    "127.0.0.1::16686",
                    "jaegertracing/jaeger:2.23.0",
                ],
                check=True,
                capture_output=True,
                timeout=20,
            )
            p_otlp = int(
                subprocess.run(["docker", "port", jname, "4318/tcp"], check=True, capture_output=True, text=True)
                .stdout.strip()
                .splitlines()[0]
                .rsplit(":", 1)[1]
            )
            p_query = int(
                subprocess.run(["docker", "port", jname, "16686/tcp"], check=True, capture_output=True, text=True)
                .stdout.strip()
                .splitlines()[0]
                .rsplit(":", 1)[1]
            )

            trace_id = uuid.uuid4().hex
            for _ in range(25):
                try:
                    res = export_otlp_span(
                        f"http://127.0.0.1:{p_otlp}/v1/traces",
                        trace_id=trace_id,
                        span_name="openmodal.e2e.dispatch",
                        attributes={"org_id": "org-obs", "api_key": "om-secret-should-redact"},
                    )
                    if res.get("exported"):
                        break
                except Exception:
                    time.sleep(0.25)
            else:
                self.fail("Jaeger OTLP collector never accepted span")

            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            for _ in range(15):
                try:
                    with opener.open(f"http://127.0.0.1:{p_query}/api/traces/{trace_id}", timeout=3) as r:
                        if r.status == 200:
                            data = json.loads(r.read().decode("utf-8"))
                            spans = (data.get("data") or [{}])[0].get("spans", [])
                            if spans and spans[0].get("operationName") == "openmodal.e2e.dispatch":
                                attrs = {t["key"]: t["value"] for t in spans[0].get("tags", [])}
                                self.assertNotEqual(attrs.get("api_key"), "om-secret-should-redact")
                                return
                except Exception:
                    time.sleep(0.25)
            self.fail(f"Trace {trace_id} not visible in Jaeger Query API")
        finally:
            if prev_np is None:
                os.environ.pop("no_proxy", None)
            else:
                os.environ["no_proxy"] = prev_np
            subprocess.run(["docker", "rm", "-f", jname], capture_output=True)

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
            with patch.dict(os.environ, {"OPENMODAL_HOSTING_RUNTIME": "docker"}):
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
                ["docker", "port", f"openmodal-svc-{sid}", "5432/tcp"],
                capture_output=True,
                text=True,
                check=True,
                timeout=10,
            ).stdout.strip()
            host_port = int(port_out.splitlines()[0].rsplit(":", 1)[1])

            dsn = f"postgresql://openmodal:{password}@127.0.0.1:{host_port}/appdb"
            for _ in range(25):
                try:
                    with psycopg.connect(dsn, autocommit=True) as pg_conn:
                        pg_conn.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
                        pg_conn.execute("INSERT INTO kv (k, v) VALUES ('hello', 'openmodal-pg') ON CONFLICT (k) DO NOTHING")
                        res = pg_conn.execute("SELECT v FROM kv WHERE k = 'hello'").fetchone()
                        self.assertEqual(res[0], "openmodal-pg")
                        return
                except Exception:
                    time.sleep(0.3)
            self.fail("Managed Postgres container did not accept authenticated psycopg connection")
        finally:
            if sid:
                subprocess.run(["docker", "rm", "-f", f"openmodal-svc-{sid}"], capture_output=True)
                subprocess.run(["docker", "volume", "rm", "-f", f"openmodal-svc-{sid}-data"], capture_output=True)

    def test_db_connection_context_manager_propagates_commit_failure(self):
        from unittest.mock import MagicMock
        from control_plane.db_backend import UnifiedConnection

        raw = MagicMock()
        raw.commit.side_effect = RuntimeError("disk full / serialization failure")
        conn = UnifiedConnection(raw, pg=False, pool=None)
        with self.assertRaisesRegex(RuntimeError, "serialization failure"):
            with conn:
                pass
        raw.rollback.assert_called_once()
        raw.close.assert_called_once()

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
                    self.send_header("X-OpenModal-Deployment", "dep-stale")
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
                        "OPENMODAL_GATEWAY_CONFIG_PATH": cfg_path,
                        "OPENMODAL_GATEWAY_PROBE_URL": f"http://127.0.0.1:{gw_port}",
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

    def test_ai_templates_and_mcp_server_approval_gate(self):
        import asyncio
        import json as _json
        from fastapi import HTTPException
        from control_plane.database import Database
        from control_plane.hosting import HostingPlatform
        from control_plane.routes.hosting import DeployReq, deploy_app, list_service_templates
        from control_plane.routes.platform import ApprovalCreateReq, ApprovalResolveReq, request_approval, resolve_approval
        from control_plane.routes.security import require_role
        from sdk.openmodal import mcp_server

        init_resp = mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "openmodal-mcp")

        tools_resp = mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("openmodal_plan_deploy", tool_names)
        self.assertIn("openmodal_execute_deploy", tool_names)

        org_id = Database.create_organization("mcp-org")["org_id"]
        member_key = Database.create_api_key("mcp-member", org_id=org_id, role="member")["token"]
        member_auth = {"org_id": org_id, "role": "member", "key_id": "mcp-member"}
        admin_auth = {"org_id": org_id, "role": "admin", "key_id": "mcp-admin"}
        proj = HostingPlatform.create_project(org_id, "mcp-proj")
        env = HostingPlatform.create_environment(org_id, proj["project_id"], "prod")
        app_rec = HostingPlatform.create_app(org_id, proj["project_id"], env["env_id"], "mcp-app")

        def _fake_api_request(method: str, path: str, body=None, auth=member_auth):
            try:
                if method == "GET" and path == "/v1/hosting/templates":
                    return asyncio.run(list_service_templates(auth=auth))
                if method == "GET" and path == "/status":
                    return {"total_workers": 2}
                if method == "GET" and path == f"/v1/hosting/apps/{app_rec['app_id']}/deployments":
                    from control_plane.routes.hosting import list_app_deployments
                    return asyncio.run(list_app_deployments(app_rec["app_id"], auth=auth))
                if method == "POST" and path == "/v1/agents/approvals":
                    return asyncio.run(request_approval(ApprovalCreateReq(**body), auth=auth))
                if method == "POST" and path == f"/v1/hosting/apps/{app_rec['app_id']}/deploy":
                    return asyncio.run(deploy_app(app_rec["app_id"], DeployReq(**body), auth=auth))
                if method == "POST" and path == f"/v1/hosting/apps/{app_rec['app_id']}/rollback":
                    from control_plane.routes.hosting import RollbackReq, rollback_app
                    return asyncio.run(rollback_app(app_rec["app_id"], RollbackReq(**body), auth=auth))
                raise AssertionError(f"Unexpected MCP call: {method} {path}")
            except HTTPException as exc:
                raise RuntimeError(f"OpenModal API HTTP {exc.status_code}: {exc.detail}") from exc

        with patch.object(mcp_server, "_api_request", side_effect=_fake_api_request):
            # 1. Live API-backed templates (zero control_plane import in mcp_server)
            tpl_resp = mcp_server.handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "openmodal_list_templates", "arguments": {}}}
            )
            tpls = _json.loads(tpl_resp["result"]["content"][0]["text"])["templates"]
            for expected in ("ollama", "open-webui", "vllm", "sglang", "pgvector", "valkey", "mariadb", "fastapi", "nextjs", "qdrant", "postgres", "langfuse"):
                self.assertIn(expected, tpls)

            # 2. Dry-run plan creates server-side action-bound gate_id
            plan_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "openmodal_plan_deploy",
                        "arguments": {"app_id": app_rec["app_id"], "commit_sha": "abc123", "image_tag": "app:v1"},
                    },
                }
            )
            plan = _json.loads(plan_resp["result"]["content"][0]["text"])
            self.assertTrue(plan["dry_run"])
            gate_id = plan["approval_gate_id"]

            # 3. Caller cannot bypass with missing/forged token
            denied_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "openmodal_execute_deploy",
                        "arguments": {
                            "app_id": app_rec["app_id"],
                            "commit_sha": "abc123",
                            "image_tag": "app:v1",
                            "approval_gate_id": gate_id,
                            "approval_token": "forged",
                        },
                    },
                }
            )
            self.assertIn("403", denied_resp["error"]["message"])

        # 4. Member cannot approve; admin approves and gets single-use token
        with self.assertRaises(HTTPException) as ctx_mem:
            asyncio.run(require_role("admin")(f"Bearer {member_key}"))
        self.assertEqual(ctx_mem.exception.status_code, 403)
        adm_res = asyncio.run(resolve_approval(gate_id, ApprovalResolveReq(approved=True), auth=admin_auth))
        approval_token = adm_res["approval_token"]

        # 5. Tampering with image_tag fails action_hash verification, exact match consumes once, replay fails
        with patch.object(mcp_server, "_api_request", side_effect=_fake_api_request):
            tamper_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "openmodal_execute_deploy",
                        "arguments": {
                            "app_id": app_rec["app_id"],
                            "commit_sha": "abc123",
                            "image_tag": "evil:latest",
                            "approval_gate_id": gate_id,
                            "approval_token": approval_token,
                        },
                    },
                }
            )
            self.assertIn("hash mismatch", tamper_resp["error"]["message"])

            with patch.object(
                HostingPlatform,
                "deploy_app",
                return_value={"deployment_id": "dep_ok", "status": "ACTIVE"},
            ):
                ok_resp = mcp_server.handle_jsonrpc_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "openmodal_execute_deploy",
                            "arguments": {
                                "app_id": app_rec["app_id"],
                                "commit_sha": "abc123",
                                "image_tag": "app:v1",
                                "approval_gate_id": gate_id,
                                "approval_token": approval_token,
                            },
                        },
                    }
                )
                self.assertEqual(_json.loads(ok_resp["result"]["content"][0]["text"])["status"], "ACTIVE")

            replay_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "openmodal_execute_deploy",
                        "arguments": {
                            "app_id": app_rec["app_id"],
                            "commit_sha": "abc123",
                            "image_tag": "app:v1",
                            "approval_gate_id": gate_id,
                            "approval_token": approval_token,
                        },
                    },
                }
            )
            self.assertIn("CONSUMED", replay_resp["error"]["message"])

            # 6. Rollback plan + server-side action-bound approval
            rb_plan_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "openmodal_plan_rollback",
                        "arguments": {"app_id": app_rec["app_id"], "target_deployment_id": "dep_prev"},
                    },
                }
            )
            rb_gate_id = _json.loads(rb_plan_resp["result"]["content"][0]["text"])["approval_gate_id"]
            rb_tok = asyncio.run(resolve_approval(rb_gate_id, ApprovalResolveReq(approved=True), auth=admin_auth))["approval_token"]
            with patch.object(
                HostingPlatform,
                "rollback_app",
                return_value={"deployment_id": "dep_rb", "status": "ACTIVE"},
            ):
                rb_ok = mcp_server.handle_jsonrpc_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "openmodal_execute_rollback",
                            "arguments": {
                                "app_id": app_rec["app_id"],
                                "target_deployment_id": "dep_prev",
                                "approval_gate_id": rb_gate_id,
                                "approval_token": rb_tok,
                            },
                        },
                    }
                )
                self.assertEqual(_json.loads(rb_ok["result"]["content"][0]["text"])["deployment_id"], "dep_rb")

            diag_resp = mcp_server.handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "openmodal_diagnose_app", "arguments": {"app_id": app_rec["app_id"]}}}
            )
            diag_data = _json.loads(diag_resp["result"]["content"][0]["text"])
            self.assertEqual(diag_data["active_workers"], 2)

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
            env_path = Path(tmp) / ".env.openmodal"
            out = generate_env_file(env_path, host="0.0.0.0", database_url="postgresql://user:pw@db:5432/om")
            self.assertEqual(stat.S_IMODE(out.stat().st_mode), 0o600)
            text = out.read_text(encoding="utf-8")
            self.assertIn("OPENMODAL_API_KEY=om_live_", text)
            self.assertIn("OPENMODAL_CLUSTER_TOKEN=om_cluster_", text)
            self.assertIn("OPENMODAL_SECRET_KEY=", text)
            self.assertIn("OPENMODAL_DATABASE_URL=postgresql://user:pw@db:5432/om", text)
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

    def test_agent_default_approval_expiry_concurrent_replay_and_cross_tenant(self):
        import asyncio
        import threading
        import time
        from fastapi import HTTPException
        from control_plane.agent_platform import AgentPlatform
        from control_plane.auth import verify_token
        from control_plane.database import Database
        from control_plane.hosting import HostingPlatform
        from control_plane.routes.hosting import DeployReq, RollbackReq, deploy_app, rollback_app

        org_a = Database.create_organization("agent-org-a")["org_id"]
        org_b = Database.create_organization("agent-org-b")["org_id"]
        agent_tok = Database.create_api_key("agent-ci-bot", org_id=org_a, role="agent")["token"]
        agent_auth = verify_token(f"Bearer {agent_tok}", "member")
        self.assertTrue(agent_auth["is_agent"])

        proj = HostingPlatform.create_project(org_a, "ag-proj")
        env = HostingPlatform.create_environment(org_a, proj["project_id"], "prod")
        app_rec = HostingPlatform.create_app(org_a, proj["project_id"], env["env_id"], "ag-app")

        # 1. Agent identity cannot bypass approval on deploy or rollback REST endpoints
        with self.assertRaises(HTTPException) as ctx_dep:
            asyncio.run(deploy_app(app_rec["app_id"], DeployReq(commit_sha="c1", image_tag="img:1"), auth=agent_auth))
        self.assertEqual(ctx_dep.exception.status_code, 403)
        with self.assertRaises(HTTPException) as ctx_rb:
            asyncio.run(rollback_app(app_rec["app_id"], RollbackReq(target_deployment_id="dep_1"), auth=agent_auth))
        self.assertEqual(ctx_rb.exception.status_code, 403)

        # 2. Full deployment argument binding (tampering branch/is_preview/pr_number/image_digest fails)
        payload = {
            "app_id": app_rec["app_id"],
            "commit_sha": "c1",
            "image_tag": "img:1",
            "image_digest": None,
            "branch": "main",
            "is_preview": False,
            "pr_number": None,
        }
        gate = AgentPlatform.request_approval(org_a, "hosting.deploy", payload)
        tok = AgentPlatform.resolve_approval(gate["gate_id"], org_a, True, actor_id="admin")["approval_token"]
        with self.assertRaises(HTTPException) as ctx_tamper:
            asyncio.run(
                deploy_app(
                    app_rec["app_id"],
                    DeployReq(
                        commit_sha="c1",
                        image_tag="img:1",
                        branch="rogue-branch",
                        approval_gate_id=gate["gate_id"],
                        approval_token=tok,
                    ),
                    auth=agent_auth,
                )
            )
        self.assertEqual(ctx_tamper.exception.status_code, 403)

        # 3. Cross-tenant consume blocked
        with self.assertRaises(PermissionError):
            AgentPlatform.consume_approval(gate["gate_id"], org_b, "hosting.deploy", payload, tok)

        # 4. Concurrent replay: 2 threads race to consume the same token; exactly 1 succeeds
        results = []
        lock = threading.Lock()

        def _try_consume():
            try:
                AgentPlatform.consume_approval(gate["gate_id"], org_a, "hosting.deploy", payload, tok)
                with lock:
                    results.append("ok")
            except PermissionError:
                with lock:
                    results.append("err")

        t1 = threading.Thread(target=_try_consume)
        t2 = threading.Thread(target=_try_consume)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(sorted(results), ["err", "ok"])

        # 5. Expired approval gate fails closed
        g_exp = AgentPlatform.request_approval(org_a, "hosting.deploy", payload, ttl_seconds=0.01)
        tok_exp = AgentPlatform.resolve_approval(g_exp["gate_id"], org_a, True, actor_id="admin", ttl_seconds=0.01)["approval_token"]
        # Force expires_at into the past cleanly
        from control_plane.db_backend import db_transaction
        import json as _json
        with db_transaction(immediate=True) as (_c, cur):
            cur.execute("SELECT payload_json FROM approval_gates WHERE gate_id = ?", (g_exp["gate_id"],))
            pj = _json.loads(cur.fetchone()["payload_json"])
            pj["_meta"]["expires_at"] = time.time() - 5.0
            cur.execute("UPDATE approval_gates SET payload_json = ? WHERE gate_id = ?", (_json.dumps(pj), g_exp["gate_id"]))
        with self.assertRaisesRegex(PermissionError, "expired"):
            AgentPlatform.consume_approval(g_exp["gate_id"], org_a, "hosting.deploy", payload, tok_exp)

    def test_inference_children_require_valid_configuration_and_persistence(self):
        import socket
        from control_plane.agent_platform import InferenceEngineAdapter

        def start(engine="llama_cpp", **kwargs):
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            return InferenceEngineAdapter.start_local_server(engine, port=port, log_dir=self._tmp.name, **kwargs)

        with patch("shutil.which", return_value=None):
            for engine in ("ollama", "llama_cpp"):
                with self.subTest(engine=engine), self.assertRaisesRegex(RuntimeError, "binary not found"):
                    start(engine)
        with self.assertRaises(ValueError):
            InferenceEngineAdapter.start_local_server("ollama", port=0)
        with self.assertRaises(ValueError):
            start("unknown")
        with patch("shutil.which", return_value="/operator/bin/llama-server"):
            with self.assertRaisesRegex(ValueError, "model_path"):
                start()
            proc = MagicMock(pid=123)
            proc.poll.return_value = None
            with (
                patch("subprocess.Popen", return_value=proc) as launch,
                patch.object(InferenceEngineAdapter, "check_server_health", return_value=True),
            ):
                with patch.object(Database, "save_provider_resource", side_effect=RuntimeError("database unavailable")):
                    with self.assertRaisesRegex(RuntimeError, "database unavailable"):
                        start(model_path="/models/test.gguf")
                proc.terminate.assert_called_once()
                self.assertEqual(InferenceEngineAdapter.recover_local_servers(), [])
                record = start(model_path="/models/test.gguf")
                self.assertIn("/models/test.gguf", launch.call_args.args[0])
                proc.poll.return_value = 0
                self.assertEqual(InferenceEngineAdapter.recover_local_servers(), [])
                ended = Database.get_provider_resource("inference", record["process_id"], "default-org")
                self.assertEqual(ended["status"], "STOPPED")

    def test_skypilot_and_local_inference_lifecycle(self):
        import subprocess
        from unittest.mock import MagicMock
        from control_plane.agent_platform import InferenceEngineAdapter
        from control_plane.gpu_manager import (
            get_skypilot_cluster_status,
            launch_skypilot_cluster,
            terminate_skypilot_cluster,
        )

        # 1. SkyPilot fails closed without OPENMODAL_ALLOW_CLOUD_PROVISION=1
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENMODAL_ALLOW_CLOUD_PROVISION", None)
            with self.assertRaises(PermissionError):
                launch_skypilot_cluster(provider="aws", gpu_type="A100")

        # 2. Authorized mocked SkyPilot launch/status/terminate + tenant isolation
        with patch.dict(os.environ, {"OPENMODAL_ALLOW_CLOUD_PROVISION": "1"}), patch(
            "shutil.which", return_value="/usr/local/bin/sky"
        ), patch("subprocess.run", return_value=subprocess.CompletedProcess(["sky"], 0, stdout="UP", stderr="")):
            launched = launch_skypilot_cluster(org_id="org-sky-a", provider="aws", gpu_type="L4")
            self.assertEqual(launched["status"], "LAUNCHED")
            with self.assertRaises(PermissionError):
                get_skypilot_cluster_status(launched["cluster_name"], org_id="org-sky-b")
            with self.assertRaises(PermissionError):
                terminate_skypilot_cluster(launched["cluster_name"], org_id="org-sky-b")
            st = get_skypilot_cluster_status(launched["cluster_name"], org_id="org-sky-a")
            self.assertEqual(st["raw_status"], "UP")
            term = terminate_skypilot_cluster(launched["cluster_name"], org_id="org-sky-a")
            self.assertEqual(term["status"], "TERMINATED")
            Database.save_provider_resource("skypilot", "c1", "default-org", {"status": "LAUNCHED"})
            Database.kv_set("skypilot_clusters", "tenant-dict", {"status": "LAUNCHED"}, "default-org")
            with self.assertRaises(PermissionError):
                get_skypilot_cluster_status("tenant-dict")

        # 3. Local inference server start / health / stop lifecycle
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        class _HealthyServer(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        srv = ThreadingHTTPServer(("127.0.0.1", 0), _HealthyServer)
        hp = srv.server_address[1]
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            self.assertTrue(InferenceEngineAdapter.check_server_health(f"http://127.0.0.1:{hp}"))
            self.assertFalse(InferenceEngineAdapter.check_server_health("http://127.0.0.1:9", timeout=0.2))

            with patch("shutil.which", return_value="/operator/bin/ollama"), patch("subprocess.Popen") as launch:
                with self.assertRaisesRegex(RuntimeError, "unavailable"):
                    InferenceEngineAdapter.start_local_server("ollama", port=hp, log_dir=self._tmp.name)
                launch.assert_not_called()

            import socket
            with socket.socket() as listener:
                listener.bind(("127.0.0.1", 0))
                port = listener.getsockname()[1]
            fake_proc = MagicMock(pid=os.getpid())
            fake_proc.poll.return_value = None
            with (
                patch("shutil.which", return_value="/operator/bin/ollama"),
                patch("subprocess.Popen", return_value=fake_proc) as launch,
                patch.object(InferenceEngineAdapter, "check_server_health", return_value=True),
            ):
                started = InferenceEngineAdapter.start_local_server("ollama", port=port, log_dir=self._tmp.name)
                self.assertEqual(launch.call_args.kwargs["env"]["OLLAMA_HOST"], f"127.0.0.1:{port}")
                self.assertEqual(InferenceEngineAdapter.resolve_endpoint("ollama"), f"http://127.0.0.1:{port}/v1")
                with self.assertRaisesRegex(RuntimeError, "already"):
                    InferenceEngineAdapter.start_local_server("ollama", port=port, log_dir=self._tmp.name)
                self.assertEqual(InferenceEngineAdapter.recover_local_servers(), [started])
                self.assertTrue(InferenceEngineAdapter.stop_local_server(started["process_id"]))
                fake_proc.terminate.assert_called_once()
                record = Database.get_provider_resource("inference", started["process_id"], "default-org")
                self.assertEqual(record["status"], "STOPPED")

            # Recycled/unrelated OS PID must NOT be signaled
            Database.kv_set("inference_servers", "ollama:11888", {"process_id": "ollama:11888", "pid": 12345, "engine": "ollama", "endpoint": "http://127.0.0.1:11888/v1", "status": "RUNNING"}, "default-org")
            self.assertFalse(InferenceEngineAdapter._is_expected_inference_pid(1, "ollama"))
            with patch("subprocess.run", return_value=subprocess.CompletedProcess(["ps"], 1, stdout="", stderr="")):
                self.assertFalse(InferenceEngineAdapter._is_expected_inference_pid(12345, "ollama"))
            with patch("subprocess.run", side_effect=OSError("ps missing")):
                self.assertFalse(InferenceEngineAdapter._is_expected_inference_pid(12345, "ollama"))
            with patch("subprocess.run", return_value=subprocess.CompletedProcess(["ps"], 0, stdout="/usr/bin/python3 unrelated.py\n", stderr="")), patch("os.kill") as m_kill:
                self.assertFalse(InferenceEngineAdapter.stop_local_server("ollama:11888"))
                m_kill.assert_not_called()
            Database.kv_set("inference_servers", "ollama:11889", {"process_id": "ollama:11889", "pid": 12346, "engine": "ollama", "endpoint": "http://127.0.0.1:11889/v1", "status": "RUNNING"}, "default-org")
            with patch.object(InferenceEngineAdapter, "_is_expected_inference_pid", return_value=False):
                InferenceEngineAdapter.recover_local_servers()
                self.assertEqual(Database.kv_get("inference_servers", "ollama:11889", "default-org")["status"], "STOPPED")

            stalled_proc = MagicMock()
            stalled_proc.poll.return_value = None
            stalled_proc.wait.side_effect = [subprocess.TimeoutExpired("llama-server", 5), 0]
            with (
                patch("shutil.which", return_value="/operator/bin/llama-server"),
                patch("subprocess.Popen", return_value=stalled_proc),
                patch.object(InferenceEngineAdapter, "check_server_health", return_value=False),
            ):
                with self.assertRaisesRegex(RuntimeError, "failed readiness"):
                    InferenceEngineAdapter.start_local_server(
                        "llama_cpp", model_path="/tmp/m.gguf", port=port, ready_timeout=0.1, log_dir=self._tmp.name,
                    )
                stalled_proc.terminate.assert_called_once()
                stalled_proc.kill.assert_called_once()

            Database.kv_set("inference_servers", "tenant-dict", {"pid": os.getpid(), "status": "RUNNING"}, "default-org")
            self.assertFalse(InferenceEngineAdapter.stop_local_server("tenant-dict"))
            self.assertEqual(InferenceEngineAdapter.recover_local_servers(), [])
        finally:
            srv.shutdown()
            srv.server_close()
        self.assertFalse(InferenceEngineAdapter.stop_local_server("nonexistent"))

        # 4. SkyPilot provider-backed spend cap & failure paths
        with self.assertRaisesRegex(ValueError, "Spend cap exceeded"):
            launch_skypilot_cluster(provider="aws", gpu_type="H100", max_hourly_usd=1.0, estimated_hourly_usd=0.01)

        with patch.dict(os.environ, {"OPENMODAL_ALLOW_CLOUD_PROVISION": "1"}), patch(
            "shutil.which", return_value="/usr/local/bin/sky"
        ), patch("subprocess.run", return_value=subprocess.CompletedProcess(["sky"], 1, stdout="", stderr="boom")):
            with self.assertRaises(RuntimeError):
                launch_skypilot_cluster(provider="aws", gpu_type="L4")
            with self.assertRaises(RuntimeError):
                get_skypilot_cluster_status("c1")
            with self.assertRaises(RuntimeError):
                terminate_skypilot_cluster("c1")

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

    def test_enterprise_auth_gpu_and_build_runner_negative_branches(self):
        import base64
        import hashlib
        import hmac
        import time as _t
        from control_plane.build_runner import _terminate_process_group
        from control_plane.enterprise_auth import verify_oidc_jwt
        from control_plane.gpu_manager import GPUInventoryManager, build_skypilot_task_yaml

        def _make_jwt(hdr: dict, claims: dict, secret: str = "s") -> str:
            b64 = lambda d: base64.urlsafe_b64encode(json.dumps(d).encode()).rstrip(b"=").decode()
            signing = f"{b64(hdr)}.{b64(claims)}"
            sig = base64.urlsafe_b64encode(hmac.new(secret.encode(), signing.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
            return f"{signing}.{sig}"

        with self.assertRaises(ValueError):
            verify_oidc_jwt("bad", expected_issuer="iss", expected_audience="aud")
        with self.assertRaises(ValueError):
            verify_oidc_jwt(_make_jwt({"alg": "RS256"}, {"iss": "iss", "aud": "aud", "exp": _t.time() + 60}), expected_issuer="iss", expected_audience="aud", hs256_secret="s")
        with self.assertRaises(ValueError):
            verify_oidc_jwt(_make_jwt({"alg": "HS256"}, {"iss": "other", "aud": "aud", "exp": _t.time() + 60}), expected_issuer="iss", expected_audience="aud", hs256_secret="s")
        with self.assertRaises(ValueError):
            verify_oidc_jwt(_make_jwt({"alg": "HS256"}, {"iss": "iss", "aud": ["x"], "exp": _t.time() + 60}), expected_issuer="iss", expected_audience="aud", hs256_secret="s")
        with self.assertRaises(ValueError):
            verify_oidc_jwt(_make_jwt({"alg": "HS256"}, {"iss": "iss", "aud": "x", "exp": _t.time() + 60}), expected_issuer="iss", expected_audience="aud", hs256_secret="s")

        GPUInventoryManager.register_worker_gpus("gpu-cov-w1", [{"uuid": "GPU-COV-1", "name": "Tesla T4", "vram_total_mb": 15360, "vram_free_mb": 15360}])
        self.assertGreaterEqual(len(GPUInventoryManager.list_devices("gpu-cov-w1")), 1)
        self.assertGreaterEqual(len(GPUInventoryManager.list_devices()), 1)
        with self.assertRaises(ValueError):
            GPUInventoryManager.allocate_gpu("t1", count=0)
        with self.assertRaises(ValueError):
            GPUInventoryManager.allocate_gpu("t1", required_vram_mb=-1)
        for kw in (
            {"provider": "unknown", "gpu_type": "T4"},
            {"provider": "aws", "gpu_type": "BADGPU"},
            {"provider": "aws", "gpu_type": "T4", "count": 0},
            {"provider": "aws", "gpu_type": "T4", "max_hourly_usd": float("nan")},
        ):
            with self.assertRaises(ValueError):
                build_skypilot_task_yaml(**kw)

        fake_p = MagicMock(pid=999999)
        fake_p.wait.side_effect = [subprocess.TimeoutExpired("cmd", 2), 0]
        with patch("os.killpg", side_effect=OSError("no pg")):
            _terminate_process_group(fake_p)
        fake_p.terminate.assert_called_once()
        fake_p.kill.assert_called_once()


if __name__ == "__main__":
    unittest.main()
