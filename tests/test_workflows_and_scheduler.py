import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.agent_platform import TemporalWorkflowAdapter
from control_plane.database import Database
from control_plane.durable_scheduler import DurableScheduler, PersistentWorkflowEngine
from control_plane.migrations import get_schema_status, rollback_migration, run_migrations


from tests._isolated_db import IsolatedDatabaseTestCase


class WorkflowAndSchedulerTests(IsolatedDatabaseTestCase):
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

        # Migration status: an older migration cannot be rolled back under newer ones
        status = get_schema_status()
        self.assertTrue(status["compatible"])
        with self.assertRaises(ValueError):
            rollback_migration(9)
        self.assertEqual(run_migrations()["applied"], [])
        self.assertEqual(get_schema_status()["current_version"], status["latest_version"])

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
                patch.dict(os.environ, {"FERELD_HOSTING_RUNTIME": "docker", "FERELD_BACKUP_DIR": ""}),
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
            os.environ.pop("FERELD_VLLM_URL", None)
            with self.assertRaises(RuntimeError):
                InferenceEngineAdapter.resolve_endpoint("vllm")
        with patch.dict(os.environ, {"FERELD_VLLM_URL": "http://127.0.0.1:8001/v1"}):
            self.assertEqual(InferenceEngineAdapter.resolve_endpoint("vllm"), "http://127.0.0.1:8001/v1")

        with patch.dict(os.environ, {"FERELD_TEMPORAL_ADDRESS": ""}):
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
                    "FERELD_TEMPORAL_ADDRESS": environment.client.service_client.config.target_host,
                    "FERELD_TEMPORAL_NAMESPACE": environment.client.namespace,
                    "FERELD_TEMPORAL_TASK_QUEUE": "fereld-qualification-timers",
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

    def test_temporal_workload_activity_executes_http_and_fereld_tasks(self):
        import asyncio
        import threading
        import uuid
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from control_plane.temporal_workflows import execute_fereld_step_activity

        class _Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                code = 200 if self.path == "/ok" else 500
                self.send_response(code)
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *args):
                return

        srv = HTTPServer(("127.0.0.1", 0), _Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            port = srv.server_address[1]
            ok_res = asyncio.run(execute_fereld_step_activity({"action": "http_check", "url": f"http://127.0.0.1:{port}/ok"}))
            self.assertEqual(ok_res["status"], "COMPLETED")
            self.assertEqual(ok_res["status_code"], 200)
            with self.assertRaises(Exception):
                asyncio.run(execute_fereld_step_activity({"action": "http_check", "url": f"http://127.0.0.1:{port}/fail"}))
        finally:
            srv.shutdown()
            srv.server_close()

        # Verify run_task creates a real TaskRecord and propagates completion vs failure
        org = Database.create_organization("temporal-task-org")["org_id"]
        task_id = f"tf-{uuid.uuid4().hex[:8]}"

        def _complete_task():
            import time
            from control_plane.db_backend import db_transaction, get_db

            for _ in range(80):
                conn = get_db()
                cur = conn.cursor()
                try:
                    cur.execute("SELECT task_id FROM tasks WHERE task_id = ? AND org_id = ?", (task_id, org))
                    found = cur.fetchone()
                finally:
                    cur.close()
                    conn.close()
                if found:
                    with db_transaction(immediate=True) as (tx_conn, tx_cur):
                        tx_cur.execute(
                            "UPDATE tasks SET status = 'COMPLETED', result_json = ? WHERE task_id = ? AND org_id = ?",
                            ('{"ok": true, "value": 42}', task_id, org),
                        )
                    return
                time.sleep(0.02)

        completer = threading.Thread(target=_complete_task, daemon=True)
        completer.start()
        res = asyncio.run(execute_fereld_step_activity({
            "action": "run_task",
            "org_id": org,
            "task_id": task_id,
            "payload_b64": "ZHVtbXk=",
            "timeout": 10,
        }))
        self.assertEqual(res["status"], "COMPLETED")
        self.assertEqual(res["task_id"], task_id)

        # Verify failed Fereld task propagates failure
        fail_id = f"tf-fail-{uuid.uuid4().hex[:8]}"

        def _fail_task():
            import time
            from control_plane.db_backend import db_transaction, get_db

            for _ in range(80):
                conn = get_db()
                cur = conn.cursor()
                try:
                    cur.execute("SELECT task_id FROM tasks WHERE task_id = ? AND org_id = ?", (fail_id, org))
                    found = cur.fetchone()
                finally:
                    cur.close()
                    conn.close()
                if found:
                    with db_transaction(immediate=True) as (tx_conn, tx_cur):
                        tx_cur.execute(
                            "UPDATE tasks SET status = 'FAILED', error = ? WHERE task_id = ? AND org_id = ?",
                            ("boom", fail_id, org),
                        )
                    return
                time.sleep(0.02)

        threading.Thread(target=_fail_task, daemon=True).start()
        with self.assertRaisesRegex(RuntimeError, "boom"):
            asyncio.run(execute_fereld_step_activity({
                "action": "run_task",
                "org_id": org,
                "task_id": fail_id,
                "payload_b64": "ZHVtbXk=",
                "timeout": 10,
            }))


    def test_sdk_workflow_waits_out_control_plane_restart_without_rerunning_steps(self):
        # Startup recovery marks a live run INTERRUPTED; its orchestrator's next step update resumes it.
        Database.save_workflow({"workflow_id": "wf-resume", "org_id": "org-wf", "name": "w", "status": "RUNNING"})
        Database.update_workflow_step("wf-resume", "a", None, "COMPLETED")
        Database.prepare_startup_recovery()
        self.assertEqual(Database.get_workflow("wf-resume")["status"], "INTERRUPTED")
        Database.update_workflow_step("wf-resume", "b", None, "COMPLETED")
        Database.finish_workflow("wf-resume", "org-wf", "COMPLETED", time.time())
        self.assertEqual(Database.get_workflow("wf-resume")["status"], "COMPLETED")

        sys.path.insert(0, str(ROOT / "sdk"))
        import urllib.error
        from fereld.function import ControlPlaneUnavailable
        from fereld.workflow import StepNode, Workflow

        class _App:
            name = "app"

        calls = {"a": 0, "b": 0}

        class _Fn:
            def __init__(self, key, outage_calls):
                self.key, self.outage_calls, self.__name__ = key, outage_calls, key

            def remote(self, *args):
                calls[self.key] += 1
                if calls[self.key] <= self.outage_calls:
                    raise ControlPlaneUnavailable("[Fereld] Could not connect to Control Plane")
                return (args[0] if args else 0) + 1

        notify_attempts = []

        def _urlopen(req, timeout=5):
            notify_attempts.append(req.full_url)
            if len(notify_attempts) in (3, 4):  # the control plane is down for two notifications
                raise urllib.error.URLError(ConnectionRefusedError(61, "Connection refused"))

            class _Resp:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return b"{}"
            return _Resp()

        a = StepNode(_Fn("a", 0), name="a", retries=0)
        b = StepNode(_Fn("b", 3), args=(a,), name="b", retries=0)
        with patch("fereld.workflow.urllib.request.urlopen", side_effect=_urlopen), \
                patch("fereld.workflow.time.sleep"), patch.dict(os.environ, {"FERELD_WORKFLOW_RECOVERY_SECONDS": "60"}):
            result = Workflow(_App(), name="w").run_dag(b)
        self.assertEqual(result, 2)
        # Step a ran once; step b was not submitted during the outage and ran once after it, with
        # retries=0, so the outage did not consume a step attempt.
        self.assertEqual(calls, {"a": 1, "b": 4})


if __name__ == "__main__":
    unittest.main()
