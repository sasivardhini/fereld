"""Real PostgreSQL integration tests. Run only against a disposable test DB."""
import os
import time
import uuid
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from unittest.mock import patch

from control_plane import config
from control_plane.database import Database, get_db, init_db
from control_plane.state import TaskRecord, SystemState


def _resolve_pg_url() -> str:
    return (
        os.environ.get("FERELD_POSTGRES_TEST_URL")
        or os.environ.get("FERELD_TEST_POSTGRES_URL")
        or os.environ.get("FERELD_TEST_DATABASE_URL")
        or ""
    ).strip()


class PostgreSQLTests(unittest.TestCase):
    def setUp(self):
        pg_url = _resolve_pg_url()
        if not pg_url:
            if os.environ.get("FERELD_REQUIRE_POSTGRES") == "1":
                self.fail("FERELD_POSTGRES_TEST_URL/FERELD_TEST_POSTGRES_URL missing while FERELD_REQUIRE_POSTGRES=1")
            self.skipTest("requires disposable PostgreSQL test database")
        self.db = patch.object(config, "DATABASE_URL", pg_url)
        self.db.start()
        self.addCleanup(self.db.stop)
        init_db()
        self.tag = uuid.uuid4().hex
        self.org = Database.create_organization("pg-" + self.tag)["org_id"]

    def test_schema_reinitialization_and_credentials(self):
        key = Database.create_api_key("automation", self.org)
        init_db()
        self.assertEqual(Database.validate_token(key["token"])["org_id"], self.org)
        with closing(get_db()) as conn:
            self.assertIn("PostgreSQL", conn.execute("SELECT version() AS version").fetchone()["version"])
            row = conn.execute("SELECT token FROM api_keys WHERE key_id = ?", (key["key_id"],)).fetchone()
            self.assertNotEqual(row["token"], key["token"])
        self.assertTrue(Database.revoke_api_key(key["key_id"]))
        self.assertIsNone(Database.validate_token(key["token"]))

    def test_task_roundtrip_and_recovery(self):
        job = TaskRecord(task_id=self.tag, app_name="pg", function_name="fn", image="python:3.10-slim", org_id=self.org, region="east", sandbox="microvm", idempotency_key=self.tag, payload_b64="opaque", status="RUNNING", worker_id="lost", created_at=time.time())
        Database.save_task(job.model_dump())
        Database.prepare_startup_recovery()
        saved = Database.get_task_by_idempotency_key(self.org, self.tag)
        self.assertEqual(saved["status"], "QUEUED")
        self.assertEqual(saved["region"], "east")
        self.assertEqual(saved["sandbox"], "microvm")
        self.assertIn(self.tag, SystemState().pending_queue)

    def test_concurrent_queue_consumers_get_distinct_items(self):
        for i in range(20):
            Database.queue_put("work", i, self.org)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: Database.queue_pop("work", self.org), range(24)))
        self.assertEqual(sorted(i for i in results if i is not None), list(range(20)))
        self.assertEqual(Database.queue_size("work", self.org), 0)

    def test_concurrent_wallet_replays_and_overspend(self):
        Database.topup_wallet(self.org, 10)
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: Database.deduct_wallet(self.org, 2, "same"), range(12)))
            self.assertTrue(all(results))
            results = list(pool.map(lambda i: Database.deduct_wallet(self.org, 2, "different-" + str(i)), range(12)))
        self.assertEqual(sum(results), 4)
        self.assertEqual(Database.get_wallet(self.org)["balance_usd"], 0)
        self.assertEqual(len(Database.list_transactions(self.org)), 6)

    def test_tenant_kv_and_secrets(self):
        Database.kv_set("dict", "key", {"v": 1}, self.org)
        Database.kv_set("dict", "key", {"v": 2}, self.org)
        self.assertEqual(Database.kv_get("dict", "key", self.org), {"v": 2})
        self.assertIsNone(Database.kv_get("dict", "key", "default-org"))
        Database.save_secret("api", {"KEY": "one"}, self.org)
        Database.save_secret("api", {"KEY": "two"}, self.org)
        self.assertEqual(Database.get_secret("api", self.org), {"KEY": "two"})

    def test_volume_claim_returns_actual_owner(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda org: Database.claim_volume(self.tag, org), [self.org, "default-org"]))
        self.assertEqual(result[0], result[1])
        self.assertEqual(Database.get_volume_owner(self.tag), result[0])

    def test_workflow_artifact_and_sandbox_roundtrip(self):
        Database.save_workflow({"workflow_id": self.tag, "name": "flow", "org_id": self.org})
        Database.update_workflow_step(self.tag, "step", None, "COMPLETED", 1, "{}")
        self.assertEqual(Database.get_workflow(self.tag)["steps"][0]["status"], "COMPLETED")
        Database.save_artifact(self.tag, "v1", {"files": []}, 5_000_000_000, self.org)
        self.assertEqual(Database.get_artifact(self.tag, "v1", self.org)["total_bytes"], 5_000_000_000)
        Database.save_sandbox(self.tag, "app", "worker", "python:3.10-slim", org_id=self.org, runtime="gvisor")
        self.assertEqual(Database.get_sandbox(self.tag)["runtime"], "gvisor")

    def test_artifact_version_compare_and_set(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            outcomes = list(pool.map(lambda i: Database.save_artifact(self.tag, "v1", {"writer": i}, i, self.org), range(8)))
        self.assertEqual(outcomes.count("created"), 1)
        self.assertEqual(outcomes.count("conflict"), 7)
        winner = outcomes.index("created")
        self.assertEqual(Database.save_artifact(self.tag, "v1", {"writer": winner}, winner, self.org), "unchanged")
        self.assertEqual(Database.get_artifact(self.tag, "v1", self.org)["manifest"], {"writer": winner})

    def test_other_registry_upserts(self):
        ep = dict(app_name=self.tag, function_name="fn", method="POST", image="python:3.10-slim", payload_b64="opaque", org_id=self.org)
        Database.save_endpoint(ep)
        Database.save_endpoint(ep)
        self.assertEqual(len(Database.load_endpoints(self.org)), 1)
        job = dict(ep, schedule_type="PERIOD", schedule_expr="60")
        Database.save_cron_job(job)
        Database.save_cron_job(job)
        self.assertEqual(len(Database.load_cron_jobs(self.org)), 1)
        domain = self.tag + ".example.invalid"
        Database.add_custom_domain(domain, self.tag, "fn", org_id=self.org)
        Database.save_acme_challenge(self.tag, domain, "value")
        self.assertEqual(Database.get_acme_challenge(self.tag)["key_authorization"], "value")
        Database.save_lora_adapter(self.tag, "model", "app", org_id=self.org)
        self.assertEqual(Database.get_lora_adapter(self.tag)["org_id"], self.org)


if __name__ == "__main__":
    unittest.main()
