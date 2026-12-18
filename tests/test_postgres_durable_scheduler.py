import os
import tempfile
import time
import threading
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from control_plane import config
from control_plane.database import Database, init_db
from control_plane.db_backend import close_all_pools, get_db, get_pool_stats
from control_plane.durable_scheduler import DurableScheduler
from control_plane.migrations import get_schema_status, rollback_migration, run_migrations


def _pg_dsn_available() -> str:
    dsn = os.getenv("FERELD_TEST_POSTGRES_URL", "postgresql://sasivardhini@localhost:5432/fereld_test")
    try:
        import psycopg
        with psycopg.connect(dsn, connect_timeout=2) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
        return dsn
    except Exception:
        return ""


class _DurableSchedulerTestMixin:
    """Shared test suite executed against both SQLite and PostgreSQL backends."""

    def test_migrations_status_and_rollback(self):
        status = get_schema_status()
        self.assertEqual(status["current_version"], status["latest_version"])
        self.assertTrue(status["compatible"])
        self.assertEqual(status["pending"], [])

        # Rollback latest migration and re-apply cleanly
        latest = status["latest_version"]
        self.assertTrue(rollback_migration(latest))
        self.assertEqual(get_schema_status()["current_version"], latest - 1)
        res = run_migrations()
        self.assertEqual(res["current_version"], latest)
        self.assertEqual(len(res["applied"]), 1)

    def test_exact_cent_billing_and_concurrency(self):
        org = f"org-bill-{uuid.uuid4().hex[:6]}"
        w = Database.topup_wallet(org, 10.00, description="Initial", idempotency_key="topup-1")
        self.assertEqual(int(w["balance_cents"]), 1000)

        # Idempotent replay must not double-credit
        w2 = Database.topup_wallet(org, 10.00, description="Initial", idempotency_key="topup-1")
        self.assertEqual(int(w2["balance_cents"]), 1000)

        # 5 concurrent $3.00 deductions against $10.00 balance: at most 3 can succeed
        def _deduct(_):
            return Database.deduct_wallet(org, 3.00, description="Compute")

        with ThreadPoolExecutor(max_workers=5) as ex:
            results = list(ex.map(_deduct, range(5)))

        self.assertEqual(sum(1 for r in results if r), 3)
        final_w = Database.get_wallet(org)
        self.assertEqual(int(final_w["balance_cents"]), 100)

    def test_concurrent_idempotent_adjustments_apply_once_without_errors(self):
        # Regression: on PostgreSQL a duplicate idempotency key racing another request raised a
        # unique-index violation (HTTP 500) instead of returning the already-applied wallet.
        org = f"org-idem-{uuid.uuid4().hex[:6]}"
        Database.topup_wallet(org, 5.00)
        kinds = ("TOPUP", "REFUND", "CHARGEBACK")
        width = 8

        def _adjust(kind, key, barrier):
            barrier.wait()
            if kind == "TOPUP":
                return Database.topup_wallet(org, 1.00, idempotency_key=key)
            return Database.reconcile_refund_or_chargeback(org, 0.50, kind=kind, idempotency_key=key)

        with ThreadPoolExecutor(max_workers=width) as ex:
            for round_no in range(4):
                for kind in kinds:
                    barrier = threading.Barrier(width)
                    futures = [ex.submit(_adjust, kind, f"{kind}-{round_no}", barrier) for _ in range(width)]
                    for fut in futures:
                        fut.result()

        conn = get_db()
        try:
            cur = conn.cursor()
            cur.execute("SELECT type, amount_cents FROM billing_transactions WHERE org_id = ?", (org,))
            rows = [dict(r) for r in cur.fetchall()]
        finally:
            conn.close()
        signed = {"TOPUP": 1, "REFUND": 1, "CHARGEBACK": -1}
        ledger = sum(signed[r["type"]] * int(r["amount_cents"]) for r in rows)
        self.assertEqual(len(rows), 1 + 4 * len(kinds))
        self.assertEqual(int(Database.get_wallet(org)["balance_cents"]), ledger)
        self.assertEqual(ledger, 500 + 400 + 200 - 200)

    def test_atomic_claim_and_fencing_rejects_stale_worker(self):
        tid = f"task-fence-{uuid.uuid4().hex[:8]}"
        DurableScheduler.enqueue_task({
            "task_id": tid,
            "org_id": "default-org",
            "app_name": "app",
            "function_name": "fn",
            "image": "python:3.10-slim",
            "payload_b64": "cGF5bG9hZA==",
            "max_worker_recoveries": 2,
        })

        # Worker 1 claims attempt 1 -> fencing_token=1
        c1 = DurableScheduler.claim_next_task_for_worker("w-1", lease_ttl=0.05)
        self.assertIsNotNone(c1)
        self.assertEqual(c1["fencing_token"], 1)
        att1 = c1["attempt_id"]

        # Unauthorized worker cannot renew or complete
        self.assertFalse(DurableScheduler.renew_task_lease(tid, "w-rogue", att1, 1))
        unauth = DurableScheduler.complete_task_attempt(tid, "w-rogue", "cmVz", attempt_id=att1, fencing_token=1)
        self.assertFalse(unauth["accepted"])
        self.assertEqual(unauth["reason"], "unauthorized_worker")

        # Wait for lease to expire and reclaim
        time.sleep(0.08)
        reclaimed = DurableScheduler.reclaim_expired_leases()
        self.assertEqual(len(reclaimed["requeued"]), 1)

        # Worker 2 claims attempt 2 -> fencing_token=2
        c2 = DurableScheduler.claim_next_task_for_worker("w-2", lease_ttl=60.0)
        self.assertIsNotNone(c2)
        self.assertEqual(c2["fencing_token"], 2)
        att2 = c2["attempt_id"]
        self.assertNotEqual(att1, att2)

        # Stale Worker 1 tries to complete with old fencing_token=1 -> REJECTED!
        stale = DurableScheduler.complete_task_attempt(tid, "w-1", "c3RhbGU=", attempt_id=att1, fencing_token=1)
        self.assertFalse(stale["accepted"])

        # Worker 2 completes with fencing_token=2 -> ACCEPTED!
        ok = DurableScheduler.complete_task_attempt(tid, "w-2", "b2s=", attempt_id=att2, fencing_token=2)
        self.assertTrue(ok["accepted"])
        self.assertEqual(ok["task"]["status"], "COMPLETED")

    def test_concurrent_workers_cannot_double_claim_same_task(self):
        tids = [f"task-race-{i}-{uuid.uuid4().hex[:6]}" for i in range(6)]
        for tid in tids:
            DurableScheduler.enqueue_task({
                "task_id": tid,
                "org_id": "default-org",
                "app_name": "app",
                "function_name": "fn",
                "image": "python:3.10-slim",
                "payload_b64": "cGF5bG9hZA==",
            })

        def _claim(idx: int):
            claimed = []
            while True:
                c = DurableScheduler.claim_next_task_for_worker(f"race-worker-{idx}", max_containers=10)
                if not c:
                    break
                claimed.append(c["task_id"])
            return claimed

        with ThreadPoolExecutor(max_workers=4) as ex:
            batches = list(ex.map(_claim, range(4)))

        all_claimed = [t for b in batches for t in b]
        self.assertEqual(len(all_claimed), 6)
        self.assertEqual(len(set(all_claimed)), 6)

    def test_priority_fair_scheduling_and_resource_reservations(self):
        # Org A already has 1 running task; Org B has 0. Both enqueue priority=0 tasks.
        # Also enqueue a high-priority task (priority=10).
        t_a_run = f"t-a-run-{uuid.uuid4().hex[:6]}"
        t_a_q = f"t-a-q-{uuid.uuid4().hex[:6]}"
        t_b_q = f"t-b-q-{uuid.uuid4().hex[:6]}"
        t_hi = f"t-hi-{uuid.uuid4().hex[:6]}"

        DurableScheduler.enqueue_task({"task_id": t_a_run, "org_id": "org-a", "app_name": "a", "function_name": "f", "image": "py", "payload_b64": "eA==", "cpu": 1.0, "memory": "1GiB"})
        DurableScheduler.claim_next_task_for_worker("w-cap", cpu_count=4, ram_gb=8.0, max_containers=10, target_task_id=t_a_run)

        DurableScheduler.enqueue_task({"task_id": t_a_q, "org_id": "org-a", "app_name": "a", "function_name": "f", "image": "py", "payload_b64": "eA==", "priority": 0})
        DurableScheduler.enqueue_task({"task_id": t_b_q, "org_id": "org-b", "app_name": "a", "function_name": "f", "image": "py", "payload_b64": "eA==", "priority": 0})
        DurableScheduler.enqueue_task({"task_id": t_hi, "org_id": "org-a", "app_name": "a", "function_name": "f", "image": "py", "payload_b64": "eA==", "priority": 10})

        # 1st claim: highest priority (t_hi)
        c1 = DurableScheduler.claim_next_task_for_worker("w-sched", cpu_count=8, ram_gb=16.0, max_containers=10)
        self.assertEqual(c1["task_id"], t_hi)

        # 2nd claim: fair tenant scheduling picks org-b (0 running) ahead of org-a (2 running)
        c2 = DurableScheduler.claim_next_task_for_worker("w-sched", cpu_count=8, ram_gb=16.0, max_containers=10)
        self.assertEqual(c2["task_id"], t_b_q)

        # Drain remaining t_a_q before testing resource oversubscription on w-small
        c3 = DurableScheduler.claim_next_task_for_worker("w-sched", cpu_count=8, ram_gb=16.0, max_containers=10)
        self.assertEqual(c3["task_id"], t_a_q)

        # Resource oversubscription guard: worker with 2 CPU / 2 GiB RAM can fit only 1 task needing 1.5 CPU / 1.5 GiB
        t_r1 = f"t-r1-{uuid.uuid4().hex[:6]}"
        t_r2 = f"t-r2-{uuid.uuid4().hex[:6]}"
        DurableScheduler.enqueue_task({"task_id": t_r1, "org_id": "org-res", "app_name": "a", "function_name": "f", "image": "py", "payload_b64": "eA==", "cpu": 1.5, "memory": "1.5GiB", "priority": 100})
        DurableScheduler.enqueue_task({"task_id": t_r2, "org_id": "org-res", "app_name": "a", "function_name": "f", "image": "py", "payload_b64": "eA==", "cpu": 1.5, "memory": "1.5GiB", "priority": 100})

        cr1 = DurableScheduler.claim_next_task_for_worker("w-small", cpu_count=2, ram_gb=2.0, max_containers=4)
        self.assertEqual(cr1["task_id"], t_r1)
        cr2 = DurableScheduler.claim_next_task_for_worker("w-small", cpu_count=2, ram_gb=2.0, max_containers=4)
        self.assertIsNone(cr2)  # Must NOT oversubscribe w-small

    def test_cancel_racing_completion_commit_has_exactly_one_winner(self):
        from concurrent.futures import ThreadPoolExecutor
        import threading

        for i in range(25):
            tid = f"t-race-{i}-{uuid.uuid4().hex[:6]}"
            DurableScheduler.enqueue_task({
                "task_id": tid, "org_id": "default-org", "app_name": "app", "function_name": "fn",
                "image": "py", "payload_b64": "eA==",
            })
            c = DurableScheduler.claim_next_task_for_worker("w-race", target_task_id=tid)
            barrier = threading.Barrier(2)

            def _complete():
                barrier.wait()
                return DurableScheduler.complete_task_attempt(
                    tid, "w-race", "cmVz", attempt_id=c["attempt_id"], fencing_token=c["fencing_token"])

            def _cancel():
                barrier.wait()
                return DurableScheduler.cancel_task_durable(tid)

            with ThreadPoolExecutor(max_workers=2) as pool:
                done_f, cancel_f = pool.submit(_complete), pool.submit(_cancel)
                done, cancel = done_f.result(), cancel_f.result()
            self.assertNotEqual(done["accepted"], cancel["cancelled"], (done, cancel))
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute("SELECT status FROM tasks WHERE task_id = ?", (tid,))
                status = cur.fetchone()["status"]
                cur.execute("SELECT event_type FROM task_outbox WHERE task_id = ?", (tid,))
                events = {r["event_type"] for r in cur.fetchall()}
                cur.execute("SELECT status FROM task_attempts WHERE attempt_id = ?", (c["attempt_id"],))
                attempt = cur.fetchone()["status"]
            if done["accepted"]:
                self.assertEqual((status, attempt), ("COMPLETED", "COMPLETED"))
                self.assertNotIn("TASK_CANCELED", events)
                self.assertEqual(cancel["status"], "COMPLETED")
            else:
                self.assertEqual((status, attempt), ("CANCELED", "CANCELED"))
                self.assertNotIn("TASK_COMPLETED", events)
                self.assertEqual(cancel["worker_id"], "w-race")

    def test_reregistering_worker_releases_tasks_it_no_longer_holds(self):
        ids = [f"t-rereg-{i}-{uuid.uuid4().hex[:6]}" for i in range(2)]
        claims = {}
        for tid in ids:
            DurableScheduler.enqueue_task({
                "task_id": tid, "org_id": "default-org", "app_name": "app", "function_name": "fn",
                "image": "py", "payload_b64": "eA==", "retries": 2,
            })
            claims[tid] = DurableScheduler.claim_next_task_for_worker("w-rereg", target_task_id=tid)
        kept, lost = ids
        # Heartbeats from the new process would renew both leases forever without this.
        DurableScheduler.renew_worker_leases("w-rereg")
        res = DurableScheduler.release_unreported_worker_tasks("w-rereg", [kept])
        self.assertEqual([t["task_id"] for t in res["requeued"]], [lost])
        self.assertEqual(res["kept"], 1)
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT status, retries_remaining, worker_recovery_count FROM tasks WHERE task_id = ?", (lost,))
            r = dict(cur.fetchone())
            self.assertEqual((r["status"], r["retries_remaining"], r["worker_recovery_count"]), ("QUEUED", 2, 1))
            cur.execute("SELECT status FROM tasks WHERE task_id = ?", (kept,))
            self.assertEqual(cur.fetchone()["status"], "RUNNING")
            cur.execute("SELECT status FROM task_attempts WHERE attempt_id = ?", (claims[lost]["attempt_id"],))
            self.assertEqual(cur.fetchone()["status"], "LEASE_EXPIRED")
        # The kept task still completes with its original fence.
        done = DurableScheduler.complete_task_attempt(
            kept, "w-rereg", "cmVz", attempt_id=claims[kept]["attempt_id"], fencing_token=claims[kept]["fencing_token"])
        self.assertTrue(done["accepted"])

    def test_startup_recovery_counts_each_attempt_once(self):
        tid = f"t-start-{uuid.uuid4().hex[:6]}"
        DurableScheduler.enqueue_task({
            "task_id": tid, "org_id": "default-org", "app_name": "app", "function_name": "fn",
            "image": "py", "payload_b64": "eA==",
        })
        c1 = DurableScheduler.claim_next_task_for_worker("w-start", target_task_id=tid)
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE tasks SET lease_expires_at = ? WHERE task_id = ?", (time.time() - 1.0, tid))
            conn.commit()
        Database.prepare_startup_recovery()
        c2 = DurableScheduler.claim_next_task_for_worker("w-start", target_task_id=tid)
        self.assertEqual(c2["attempt_count"], 2)
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT status FROM task_attempts WHERE attempt_id = ?", (c1["attempt_id"],))
            self.assertEqual(cur.fetchone()["status"], "LEASE_EXPIRED")

    def test_retries_dlq_deadlines_outbox_and_backup(self):
        tid = f"t-dlq-{uuid.uuid4().hex[:6]}"
        DurableScheduler.enqueue_task({
            "task_id": tid,
            "org_id": "default-org",
            "app_name": "app",
            "function_name": "fn",
            "image": "py",
            "payload_b64": "eA==",
            "retries": 1,
            "retry_backoff": 1.0,
        })
        c1 = DurableScheduler.claim_next_task_for_worker("w-dlq", target_task_id=tid)
        f1 = DurableScheduler.fail_task_attempt(tid, "w-dlq", "boom 1", attempt_id=c1["attempt_id"], fencing_token=c1["fencing_token"])
        self.assertEqual(f1["action"], "requeued")

        # Make next_retry_at immediately eligible and claim again
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE tasks SET next_retry_at = ? WHERE task_id = ?", (time.time() - 1.0, tid))
            conn.commit()

        c2 = DurableScheduler.claim_next_task_for_worker("w-dlq", target_task_id=tid)
        self.assertIsNotNone(c2)
        f2 = DurableScheduler.fail_task_attempt(tid, "w-dlq", "boom 2", attempt_id=c2["attempt_id"], fencing_token=c2["fencing_token"])
        self.assertEqual(f2["action"], "failed")

        dlq_items = DurableScheduler.list_dead_letter_tasks("default-org")
        self.assertTrue(any(d["task_id"] == tid for d in dlq_items))
        self.assertTrue(DurableScheduler.requeue_dead_letter_task(tid, "default-org"))

        # Deadline enforcement
        t_exp = f"t-exp-{uuid.uuid4().hex[:6]}"
        DurableScheduler.enqueue_task({
            "task_id": t_exp,
            "org_id": "default-org",
            "app_name": "app",
            "function_name": "fn",
            "image": "py",
            "payload_b64": "eA==",
            "deadline_at": time.time() - 5.0,
        })
        expired = DurableScheduler.enforce_task_deadlines()
        self.assertTrue(any(x["task_id"] == t_exp for x in expired))

        # A RUNNING task past its deadline gives back its GPU and closes its attempt, and the caller
        # learns which worker still runs it so the container can be stopped.
        t_run = f"t-exp-run-{uuid.uuid4().hex[:6]}"
        DurableScheduler.enqueue_task({
            "task_id": t_run, "org_id": "default-org", "app_name": "app", "function_name": "fn",
            "image": "py", "payload_b64": "eA==", "deadline_at": time.time() + 60.0,
        })
        claim = DurableScheduler.claim_next_task_for_worker("w-deadline", target_task_id=t_run)
        dev = f"GPU-{uuid.uuid4().hex[:8]}"
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO gpu_devices (device_uuid, worker_id, name, allocated_task_id, updated_at) VALUES (?, ?, ?, ?, ?)",
                (dev, "w-deadline", "test-gpu", t_run, time.time()),
            )
            cur.execute("UPDATE tasks SET deadline_at = ? WHERE task_id = ?", (time.time() - 1.0, t_run))
            conn.commit()
        expired = {x["task_id"]: x for x in DurableScheduler.enforce_task_deadlines()}
        self.assertEqual(expired[t_run]["previous_status"], "RUNNING")
        self.assertEqual(expired[t_run]["previous_worker_id"], "w-deadline")
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT allocated_task_id FROM gpu_devices WHERE device_uuid = ?", (dev,))
            self.assertIsNone(cur.fetchone()["allocated_task_id"])
            cur.execute("SELECT status FROM task_attempts WHERE attempt_id = ?", (claim["attempt_id"],))
            self.assertEqual(cur.fetchone()["status"], "FAILED")

        # Transactional outbox check
        pending_outbox = DurableScheduler.fetch_pending_outbox(limit=50)
        self.assertGreater(len(pending_outbox), 0)
        DurableScheduler.mark_outbox_delivered(pending_outbox[0]["id"])


class TestSQLiteDurableScheduler(unittest.TestCase, _DurableSchedulerTestMixin):
    def setUp(self):
        self._orig_db_url = config.DATABASE_URL
        self._orig_db_path = config.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.DATABASE_URL = ""
        config.DB_PATH = Path(self._tmp.name) / "test_durable.db"
        init_db()

    def tearDown(self):
        config.DATABASE_URL = self._orig_db_url
        config.DB_PATH = self._orig_db_path
        self._tmp.cleanup()

    def test_sqlite_backup_and_restore(self):
        tid = "t-backup-sqlite"
        DurableScheduler.enqueue_task({
            "task_id": tid,
            "org_id": "default-org",
            "app_name": "app",
            "function_name": "fn",
            "image": "py",
            "payload_b64": "eA==",
        })
        bkp_path = Path(self._tmp.name) / "backup.db"
        res = DurableScheduler.backup_database(str(bkp_path))
        self.assertEqual(res["backend"], "sqlite")
        self.assertGreater(res["size_bytes"], 0)

        restore_target = Path(self._tmp.name) / "restored.db"
        r_res = DurableScheduler.restore_database(str(bkp_path), target_db_url=str(restore_target))
        self.assertEqual(r_res["backend"], "sqlite")
        self.assertTrue(restore_target.exists())


class TestPostgresDurableScheduler(unittest.TestCase, _DurableSchedulerTestMixin):
    _pg_dsn = _pg_dsn_available()

    @classmethod
    def setUpClass(cls):
        if not cls._pg_dsn:
            raise unittest.SkipTest("PostgreSQL test instance not available")

    def setUp(self):
        self._orig_db_url = config.DATABASE_URL
        config.DATABASE_URL = self._pg_dsn
        # Reset public schema cleanly for each test
        import psycopg
        with psycopg.connect(self._pg_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
            conn.commit()
        init_db()

    def tearDown(self):
        close_all_pools()
        config.DATABASE_URL = self._orig_db_url

    def test_postgres_pool_stats_and_backup_restore(self):
        stats = get_pool_stats()
        self.assertEqual(stats["backend"], "postgres")

        with tempfile.TemporaryDirectory() as tmp:
            bkp_path = Path(tmp) / "pg_backup.dump"
            res = DurableScheduler.backup_database(str(bkp_path))
            self.assertEqual(res["backend"], "postgres")
            self.assertGreater(res["size_bytes"], 0)

            r_res = DurableScheduler.restore_database(str(bkp_path))
            self.assertEqual(r_res["backend"], "postgres")
