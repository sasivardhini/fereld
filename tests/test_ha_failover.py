import os
import tempfile
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from control_plane import config
from control_plane.database import Database, init_db
from control_plane.db_backend import close_all_pools, get_db
from control_plane.durable_scheduler import DurableScheduler
from control_plane.ha_coordinator import HACoordinator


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


class _HATestMixin:
    def test_split_brain_prevention_and_automatic_leader_failover(self):
        # 4 concurrent replicas race for leadership -> strictly 1 wins
        def _acquire(idx: int):
            return HACoordinator.try_acquire_or_renew_lease(
                lease_name="scheduler_leader",
                holder_id=f"replica-{idx}",
                ttl_seconds=10.0,
                now=start,
            )

        # A fixed clock keeps the lease from expiring midway through the race on a slow machine.
        start = 1000.0
        with ThreadPoolExecutor(max_workers=4) as ex:
            results = list(ex.map(_acquire, range(4)))

        winners = [r for r in results if r["is_leader"]]
        losers = [r for r in results if not r["is_leader"]]
        self.assertEqual(len(winners), 1)
        self.assertEqual(len(losers), 3)
        first_leader = winners[0]["holder_id"]
        self.assertEqual(winners[0]["fencing_token"], 1)

        # Leader renews while valid -> fencing_token stays 1
        renew = HACoordinator.try_acquire_or_renew_lease("scheduler_leader", holder_id=first_leader, ttl_seconds=10.0, now=start + 5)
        self.assertTrue(renew["is_leader"])
        self.assertEqual(renew["fencing_token"], 1)

        # Simulate leader crash: lease expires
        standby = "replica-standby"
        takeover = HACoordinator.try_acquire_or_renew_lease("scheduler_leader", holder_id=standby, ttl_seconds=10.0, now=start + 16)
        self.assertTrue(takeover["is_leader"])
        self.assertEqual(takeover["holder_id"], standby)
        self.assertEqual(takeover["fencing_token"], 2)

        # Graceful release -> immediate failover to another node
        self.assertTrue(HACoordinator.release_lease("scheduler_leader", holder_id=standby))
        next_up = HACoordinator.try_acquire_or_renew_lease("scheduler_leader", holder_id="replica-new", ttl_seconds=10.0, now=start + 17)
        self.assertTrue(next_up["is_leader"])
        self.assertEqual(next_up["holder_id"], "replica-new")

    def test_cross_replica_worker_message_routing(self):
        DurableScheduler.upsert_worker_state("w-rep-b", "host-b", region="us-east")
        HACoordinator.set_worker_owner_node("w-rep-b", node_id="node-b")
        self.assertEqual(HACoordinator.get_worker_owner_node("w-rep-b"), "node-b")

        msg_id = HACoordinator.enqueue_replica_message("node-b", "w-rep-b", {"type": "CANCEL_TASK", "task_id": "t-123"})
        self.assertGreater(msg_id, 0)

        # node-a sees nothing; node-b drains the message
        self.assertEqual(HACoordinator.drain_replica_messages("node-a"), [])
        drained = HACoordinator.drain_replica_messages("node-b")
        self.assertEqual(len(drained), 1)
        self.assertEqual(drained[0]["worker_id"], "w-rep-b")
        self.assertEqual(drained[0]["payload"]["type"], "CANCEL_TASK")
        # Second drain is empty (delivered)
        self.assertEqual(HACoordinator.drain_replica_messages("node-b"), [])

    def test_cross_tenant_namespace_isolation(self):
        # Endpoints in different orgs with same app/fn must not overwrite
        Database.save_endpoint({
            "org_id": "org-1",
            "app_name": "shared-app",
            "function_name": "predict",
            "method": "POST",
            "image": "img-1",
            "payload_b64": "MQ==",
        })
        Database.save_endpoint({
            "org_id": "org-2",
            "app_name": "shared-app",
            "function_name": "predict",
            "method": "POST",
            "image": "img-2",
            "payload_b64": "Mg==",
        })
        self.assertEqual(len(Database.load_endpoints(org_id="org-1")), 1)
        self.assertEqual(len(Database.load_endpoints(org_id="org-2")), 1)
        self.assertEqual(Database.load_endpoints(org_id="org-1")[0]["image"], "img-1")
        self.assertEqual(Database.load_endpoints(org_id="org-2")[0]["image"], "img-2")

        # Artifacts in different orgs with same name/version must not overwrite
        Database.save_artifact("llm-weights", "v1", {"org": 1}, 100, org_id="org-1")
        Database.save_artifact("llm-weights", "v1", {"org": 2}, 200, org_id="org-2")
        self.assertEqual(Database.get_artifact("llm-weights", "v1", org_id="org-1")["total_bytes"], 100)
        self.assertEqual(Database.get_artifact("llm-weights", "v1", org_id="org-2")["total_bytes"], 200)

    def test_control_plane_restart_recovery_with_expired_lease(self):
        t1 = f"t-cp-q-{uuid.uuid4().hex[:6]}"
        t2 = f"t-cp-run-{uuid.uuid4().hex[:6]}"
        DurableScheduler.enqueue_task({"task_id": t1, "org_id": "default-org", "app_name": "a", "function_name": "f", "image": "py", "payload_b64": "eA=="})
        DurableScheduler.enqueue_task({"task_id": t2, "org_id": "default-org", "app_name": "a", "function_name": "f", "image": "py", "payload_b64": "eA=="})
        c2 = DurableScheduler.claim_next_task_for_worker("w-dead", lease_ttl=0.04, target_task_id=t2)
        self.assertIsNotNone(c2)

        # Simulate control-plane crash + restart after lease expires
        time.sleep(0.06)
        reclaimed = DurableScheduler.reclaim_expired_leases()
        self.assertEqual(len(reclaimed["requeued"]), 1)

        from control_plane.state import state
        state._load_from_db()
        self.assertIn(t1, state.pending_queue)
        self.assertIn(t2, state.pending_queue)


class TestSQLiteHA(unittest.TestCase, _HATestMixin):
    def setUp(self):
        self._orig_db_url = config.DATABASE_URL
        self._orig_db_path = config.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.DATABASE_URL = ""
        config.DB_PATH = Path(self._tmp.name) / "test_ha.db"
        init_db()

    def tearDown(self):
        config.DATABASE_URL = self._orig_db_url
        config.DB_PATH = self._orig_db_path
        self._tmp.cleanup()


class TestPostgresHA(unittest.TestCase, _HATestMixin):
    _pg_dsn = _pg_dsn_available()

    @classmethod
    def setUpClass(cls):
        if not cls._pg_dsn:
            raise unittest.SkipTest("PostgreSQL test instance not available")

    def setUp(self):
        self._orig_db_url = config.DATABASE_URL
        config.DATABASE_URL = self._pg_dsn
        import psycopg
        with psycopg.connect(self._pg_dsn) as conn:
            with conn.cursor() as cur:
                cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
            conn.commit()
        init_db()

    def tearDown(self):
        close_all_pools()
        config.DATABASE_URL = self._orig_db_url

    def test_postgres_pool_recovers_after_connection_drop(self):
        with self.assertRaises(Exception):
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute("SELECT 1 AS ok")
                self.assertEqual(cur.fetchone()["ok"], 1)
                # Simulate dropped socket on checked-out connection
                conn._conn.close()

        # Next pool checkout must automatically recover via check_connection
        with get_db() as conn2:
            cur2 = conn2.cursor()
            cur2.execute("SELECT 2 AS ok")
            self.assertEqual(cur2.fetchone()["ok"], 2)
