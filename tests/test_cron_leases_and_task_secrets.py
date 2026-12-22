"""Regression tests: cron GPU type, synchronous request recovery across control planes, task secrets at rest."""
import time

from tests._isolated_db import IsolatedDatabaseTestCase

from control_plane.gpu_manager import GPUInventoryManager


def _load(task_id):
    from control_plane.database import Database
    from control_plane.db_backend import get_db

    conn = get_db()
    try:
        return Database._hydrate_task_row(conn.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,)).fetchone())
    finally:
        conn.close()


def _task(task_id, mode=None, status="RUNNING", **extra):
    from control_plane.state import TaskRecord

    fields = dict(
        task_id=task_id, app_name="app", function_name="fn", image="python:3.10-slim",
        payload_b64="opaque", status=status, worker_id="w1", lease_owner="w1",
        fencing_token=1, invocation={"mode": mode} if mode else None, gpu="A100",
    )
    fields.update(extra)
    return TaskRecord(**fields)


class CronGpuTypeTests(IsolatedDatabaseTestCase):
    def _job(self, gpu):
        return {
            "job_key": "app/fn", "org_id": "org-a", "app_name": "app", "function_name": "fn",
            "schedule_type": "PERIOD", "schedule_expr": "60", "image": "python:3.10-slim",
            "volumes": {}, "gpu": gpu, "timeout": 30, "payload_b64": "x", "next_run_at": time.time() + 60,
        }

    def test_gpu_model_string_round_trips(self):
        from control_plane.database import Database

        Database.save_cron_job(self._job("A100:2"))
        self.assertEqual(Database.load_cron_jobs(org_id="org-a")[0]["gpu"], "A100:2")

    def test_boolean_gpu_still_round_trips(self):
        from control_plane.database import Database

        for value in (True, False):
            Database.save_cron_job(self._job(value))
            self.assertIs(Database.load_cron_jobs(org_id="org-a")[0]["gpu"], value)

    def test_register_route_accepts_gpu_string(self):
        from control_plane.routes.cron import CronRegisterRequest

        req = CronRegisterRequest(app_name="a", function_name="f", schedule_type="PERIOD", schedule_expr="5",
                                  image="python:3.10-slim", gpu="any", payload_b64="x")
        self.assertEqual(req.gpu, "any")

    def test_migration_18_adds_and_removes_column(self):
        from control_plane.db_backend import get_db
        from control_plane.migrations import rollback_migration, run_migrations

        def cols():
            conn = get_db()
            try:
                return {r["name"] for r in conn.execute("PRAGMA table_info(cron_jobs)").fetchall()}
            finally:
                conn.close()

        self.assertIn("gpu_spec", cols())
        self.assertTrue(rollback_migration(18))
        self.assertNotIn("gpu_spec", cols())
        self.assertEqual(run_migrations()["applied"], ["0018_cron_job_gpu_spec"])


class SynchronousRequestRecoveryTests(IsolatedDatabaseTestCase):
    def _save(self, task):
        from control_plane.database import Database

        Database.save_task(task.model_dump())
        GPUInventoryManager.reserve_worker_gpus("w1", task.task_id, "A100")

    def setUp(self):
        super().setUp()
        GPUInventoryManager.register_worker_gpus("w1", [
            {"uuid": f"GPU-{i}", "name": "NVIDIA A100", "vram_total_mb": 40000} for i in range(4)
        ])

    def _owners(self):
        return {d["allocated_task_id"] for d in GPUInventoryManager.list_devices("w1")}

    def test_gateway_requests_are_failed_not_rerun_on_restart(self):
        from control_plane.database import Database
        from control_plane.state import SystemState

        self._save(_task("llm-1", "llm"))
        Database.prepare_startup_recovery()
        restored = SystemState()
        self.assertEqual(restored.tasks["llm-1"].status, "FAILED")
        self.assertNotIn("llm-1", restored.pending_queue)
        self.assertNotIn("llm-1", self._owners())

    def test_request_owned_by_live_control_plane_elsewhere_is_left_alone(self):
        from control_plane.database import Database

        task = _task("web-remote", "web", lease_expires_at=time.time() + 300)
        task.invocation["control_plane"] = {"host": "another-host.invalid", "pid": 1}
        self._save(task)
        result = Database.prepare_startup_recovery()
        self.assertEqual(_load("web-remote")["status"], "RUNNING")
        self.assertIn("web-remote", self._owners())
        self.assertGreaterEqual(result["skipped_active_leases"], 1)

    def test_request_owned_by_dead_local_control_plane_is_failed(self):
        import socket

        from control_plane.database import Database

        task = _task("web-dead", "web", lease_expires_at=time.time() + 300)
        task.invocation["control_plane"] = {"host": socket.gethostname(), "pid": 999999999}
        self._save(task)
        Database.prepare_startup_recovery()
        self.assertEqual(_load("web-dead")["status"], "FAILED")
        self.assertNotIn("web-dead", self._owners())

    def test_stamp_sets_owner_and_lease_past_timeout(self):
        import os
        import socket

        from control_plane.database import SYNC_REQUEST_LEASE_GRACE_S, stamp_sync_request, sync_request_owner_alive

        task = _task("web-new", "web", timeout=30)
        stamp_sync_request(task, now=1000.0)
        self.assertEqual(task.invocation["control_plane"], {"host": socket.gethostname(), "pid": os.getpid()})
        self.assertEqual(task.lease_expires_at, 1000.0 + 30 + SYNC_REQUEST_LEASE_GRACE_S)
        # Our own process is not "another live control plane".
        self.assertFalse(sync_request_owner_alive(task.model_dump(), now=1001.0))

    def test_expired_lease_on_sync_request_is_failed_not_requeued(self):
        from control_plane.database import Database
        from control_plane.durable_scheduler import DurableScheduler

        self._save(_task("web-expired", "asgi_http", lease_expires_at=time.time() - 5))
        self._save(_task("batch-expired", None, lease_expires_at=time.time() - 5))
        DurableScheduler.reclaim_expired_leases()
        self.assertEqual(_load("web-expired")["status"], "FAILED")
        self.assertEqual(_load("batch-expired")["status"], "QUEUED")
        self.assertNotIn("web-expired", self._owners())


class TaskSecretsAtRestTests(IsolatedDatabaseTestCase):
    def _raw(self, task_id):
        from control_plane.db_backend import get_db

        conn = get_db()
        try:
            row = conn.execute("SELECT env_json, secrets_json FROM tasks WHERE task_id = ?", (task_id,)).fetchone()
            return row["env_json"], row["secrets_json"]
        finally:
            conn.close()

    def test_env_and_inline_secrets_are_encrypted_and_readable(self):
        from control_plane.database import Database

        task = _task("t-sec", env={"DB_PASSWORD": "hunter2"}, secrets=[{"name": "inline", "values": {"TOKEN": "s3cr3t"}}])
        Database.save_task(task.model_dump())
        env_raw, secrets_raw = self._raw("t-sec")
        self.assertTrue(env_raw.startswith("enc_v1:"))
        self.assertTrue(secrets_raw.startswith("enc_v1:"))
        self.assertNotIn("hunter2", env_raw)
        self.assertNotIn("s3cr3t", secrets_raw)
        loaded = _load("t-sec")
        self.assertEqual(loaded["env"], {"DB_PASSWORD": "hunter2"})
        self.assertEqual(loaded["secrets"], [{"name": "inline", "values": {"TOKEN": "s3cr3t"}}])

    def test_durable_scheduler_insert_path_also_encrypts(self):
        from control_plane.durable_scheduler import DurableScheduler

        DurableScheduler.enqueue_task({
            "task_id": "t-durable", "app_name": "app", "function_name": "fn", "image": "python:3.10-slim",
            "payload_b64": "x", "env": {"API_KEY": "plain-value"}, "org_id": "default-org",
        })
        env_raw, _ = self._raw("t-durable")
        self.assertTrue(env_raw.startswith("enc_v1:"))
        self.assertNotIn("plain-value", env_raw)

    def test_legacy_plaintext_rows_still_load(self):
        from control_plane.database import Database
        from control_plane.db_backend import get_db

        Database.save_task(_task("t-legacy").model_dump())
        conn = get_db()
        try:
            conn.execute("UPDATE tasks SET env_json = ?, secrets_json = ? WHERE task_id = ?",
                         ('{"A": "1"}', '[{"name": "n"}]', "t-legacy"))
            conn.commit()
        finally:
            conn.close()
        loaded = _load("t-legacy")
        self.assertEqual(loaded["env"], {"A": "1"})
        self.assertEqual(loaded["secrets"], [{"name": "n"}])

    def test_empty_values_stay_plain(self):
        from control_plane.database import Database

        Database.save_task(_task("t-empty").model_dump())
        self.assertEqual(self._raw("t-empty"), ("{}", "[]"))


class CronRunClaimTests(IsolatedDatabaseTestCase):
    def test_only_one_scheduler_claims_a_due_run(self):
        from control_plane.database import Database

        due = time.time() - 1
        Database.save_cron_job({
            "job_key": "app/fn", "org_id": "org-a", "app_name": "app", "function_name": "fn",
            "schedule_type": "PERIOD", "schedule_expr": "60", "image": "python:3.10-slim",
            "volumes": {}, "gpu": False, "timeout": 30, "payload_b64": "x", "next_run_at": due,
        })
        job = Database.load_cron_jobs(org_id="org-a")[0]
        now = time.time()
        first = Database.update_cron_run(job["job_key"], now, now + 60, expected_next_run=job["next_run_at"])
        second = Database.update_cron_run(job["job_key"], now, now + 60, expected_next_run=job["next_run_at"])
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(Database.load_cron_jobs(org_id="org-a")[0]["total_runs"], 1)

    def test_stale_scheduler_does_not_dispatch(self):
        import asyncio
        from unittest.mock import patch

        from control_plane.database import Database
        from control_plane.scheduler import CronScheduler

        Database.save_cron_job({
            "job_key": "app/fn", "org_id": "org-a", "app_name": "app", "function_name": "fn",
            "schedule_type": "PERIOD", "schedule_expr": "60", "image": "python:3.10-slim",
            "volumes": {}, "gpu": False, "timeout": 30, "payload_b64": "x", "next_run_at": time.time() - 1,
        })
        stale = Database.load_cron_jobs(org_id="org-a")[0]
        Database.update_cron_run(stale["job_key"], time.time(), time.time() + 60, expected_next_run=stale["next_run_at"])
        with patch("control_plane.scheduler.state.find_worker_and_reserve_gpus") as find:
            asyncio.run(CronScheduler()._trigger_job(stale))
        find.assert_not_called()


class LeaderFenceTests(IsolatedDatabaseTestCase):
    def test_still_leader_tracks_holder_token_and_expiry(self):
        from control_plane.ha_coordinator import HACoordinator

        now = time.time()
        a = HACoordinator.try_acquire_or_renew_lease("scheduler_leader", holder_id="cp-a", ttl_seconds=15, now=now)
        self.assertTrue(a["is_leader"])
        self.assertTrue(HACoordinator.still_leader(a["fencing_token"], holder_id="cp-a", now=now + 1))
        # cp-a stalls past its TTL and cp-b takes over with a higher token.
        b = HACoordinator.try_acquire_or_renew_lease("scheduler_leader", holder_id="cp-b", ttl_seconds=15, now=now + 20)
        self.assertTrue(b["is_leader"])
        self.assertGreater(b["fencing_token"], a["fencing_token"])
        self.assertFalse(HACoordinator.still_leader(a["fencing_token"], holder_id="cp-a", now=now + 21))
        self.assertFalse(HACoordinator.still_leader(b["fencing_token"], holder_id="cp-a", now=now + 21))
        self.assertTrue(HACoordinator.still_leader(b["fencing_token"], holder_id="cp-b", now=now + 21))
        self.assertFalse(HACoordinator.still_leader(b["fencing_token"], holder_id="cp-b", now=now + 40))

    def test_scheduler_stops_leader_work_when_lease_is_lost_mid_iteration(self):
        import asyncio
        from unittest.mock import AsyncMock, patch

        from control_plane.database import Database
        from control_plane.scheduler import CronScheduler

        Database.save_cron_job({
            "job_key": "app/fn", "org_id": "org-a", "app_name": "app", "function_name": "fn",
            "schedule_type": "PERIOD", "schedule_expr": "60", "image": "python:3.10-slim",
            "volumes": {}, "gpu": False, "timeout": 30, "payload_b64": "x", "next_run_at": time.time() - 1,
        })
        sched = CronScheduler()
        sched.is_running = True

        async def stop_after_one(*_a, **_k):
            sched.is_running = False

        with patch("control_plane.scheduler.HACoordinator.still_leader", return_value=False), \
             patch("control_plane.scheduler.state.dispatch_next_pending", new=AsyncMock()) as dispatch, \
             patch.object(CronScheduler, "_trigger_job", new=AsyncMock()) as trigger, \
             patch("control_plane.scheduler.asyncio.sleep", new=AsyncMock(side_effect=stop_after_one)):
            asyncio.run(sched._loop())
        dispatch.assert_not_called()
        trigger.assert_not_called()
