import asyncio
import base64
import hashlib
import hmac
import http.server
import json
import os
import tempfile
import threading
import time
import unittest
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from control_plane import config
from control_plane.build_runner import build_image_plan, run_build_if_available
from control_plane.database import Database, init_db
from control_plane.db_backend import close_all_pools
from control_plane.durable_scheduler import DurableScheduler
from control_plane.enterprise_auth import OpenBaoClient, verify_oidc_jwt
from tests.test_security_and_worker import _asgi_request


def _make_hs256_jwt(claims: dict, secret: str) -> str:
    def _b64(obj: dict) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

    h = _b64({"alg": "HS256", "typ": "JWT"})
    p = _b64(claims)
    sig = hmac.new(secret.encode("utf-8"), f"{h}.{p}".encode("ascii"), hashlib.sha256).digest()
    s = base64.urlsafe_b64encode(sig).decode("ascii").rstrip("=")
    return f"{h}.{p}.{s}"


class TestPhase10To14Complete(unittest.TestCase):
    def setUp(self):
        self._orig_db_url = config.DATABASE_URL
        self._orig_db_path = config.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.DATABASE_URL = ""
        config.DB_PATH = Path(self._tmp.name) / "test_complete.db"
        init_db()

    def tearDown(self):
        config.DATABASE_URL = self._orig_db_url
        config.DB_PATH = self._orig_db_path
        self._tmp.cleanup()

    def test_oidc_jwt_verification_and_claims_mapping(self):
        secret = "oidc-test-secret"
        now = time.time()
        tok = _make_hs256_jwt(
            {
                "iss": "https://idp.example.com",
                "aud": "openmodal-api",
                "sub": "usr-123",
                "email": "eng@example.com",
                "openmodal_org": "org-sso",
                "groups": ["admin"],
                "exp": now + 300,
            },
            secret,
        )
        res = verify_oidc_jwt(tok, expected_issuer="https://idp.example.com", expected_audience="openmodal-api", hs256_secret=secret, now=now)
        self.assertEqual(res["org_id"], "org-sso")
        self.assertEqual(res["role"], "admin")

        # Expired token rejected
        expired_tok = _make_hs256_jwt(
            {"iss": "https://idp.example.com", "aud": "openmodal-api", "exp": now - 10},
            secret,
        )
        with self.assertRaises(ValueError):
            verify_oidc_jwt(expired_tok, expected_issuer="https://idp.example.com", expected_audience="openmodal-api", hs256_secret=secret, now=now)

        # Bad signature rejected
        with self.assertRaises(ValueError):
            verify_oidc_jwt(tok, expected_issuer="https://idp.example.com", expected_audience="openmodal-api", hs256_secret="wrong", now=now)

    def test_openbao_kv_v2_client(self):
        store = {}

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                store[self.path] = body["data"]
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"data": {"version": 1}}).encode("utf-8"))

            def do_GET(self):
                self.send_response(200)
                self.end_headers()
                self.wfile.write(json.dumps({"data": {"data": store.get(self.path, {})}}).encode("utf-8"))

        srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            client = OpenBaoClient(f"http://127.0.0.1:{srv.server_address[1]}", token="bao-tok")
            client.put_secret("prod/db", {"PG_PASS": "s3cr3t"})
            got = client.get_secret("prod/db")
            self.assertEqual(got["PG_PASS"], "s3cr3t")
        finally:
            srv.shutdown()
            srv.server_close()

    def test_build_runner_and_billing_reconciliation_export(self):
        cmd = build_image_plan(repo_dir="/tmp/app", image_tag="app:v1", build_type="dockerfile")
        self.assertEqual(cmd[:3], ["docker", "buildx", "build"])
        res = run_build_if_available(repo_dir="/tmp/app", image_tag="app:v1", dry_run=True)
        self.assertEqual(res["status"], "PLANNED")

        from control_plane.main import app
        headers = {"Authorization": f"Bearer {config.ADMIN_API_KEY}"}

        w1 = Database.reconcile_refund_or_chargeback("default-org", 12.50, kind="REFUND", idempotency_key="ref-1")
        self.assertEqual(int(w1["balance_cents"]), 6250)
        # Idempotent replay
        w2 = Database.reconcile_refund_or_chargeback("default-org", 12.50, kind="REFUND", idempotency_key="ref-1")
        self.assertEqual(int(w2["balance_cents"]), 6250)
        # Chargeback debits
        w3 = Database.reconcile_refund_or_chargeback("default-org", 2.50, kind="CHARGEBACK", idempotency_key="cb-1")
        self.assertEqual(int(w3["balance_cents"]), 6000)

        async def _export():
            st_csv, body_csv = await _asgi_request(app, "GET", "/v1/billing/export?format=csv", headers=headers)
            st_json, body_json = await _asgi_request(app, "GET", "/v1/billing/export?format=json", headers=headers)
            self.assertEqual(st_csv, 200)
            self.assertIn("transaction_id,org_id,type", body_csv.decode("utf-8"))
            self.assertEqual(st_json, 200)
            parsed = json.loads(body_json.decode("utf-8"))
            self.assertGreaterEqual(len(parsed["transactions"]), 2)

        asyncio.run(_export())

    def test_postgres_concurrent_250_task_scale_claim(self):
        dsn = os.getenv("OPENMODAL_TEST_POSTGRES_URL", "postgresql://sasivardhini@localhost:5432/openmodal_test")
        try:
            import psycopg
            with psycopg.connect(dsn, connect_timeout=2) as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
        except Exception:
            self.skipTest("PostgreSQL test instance not available")

        orig_url = config.DATABASE_URL
        config.DATABASE_URL = dsn
        try:
            import psycopg
            with psycopg.connect(dsn) as conn:
                with conn.cursor() as cur:
                    cur.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
                conn.commit()
            init_db()

            total_tasks = 1000
            for i in range(total_tasks):
                DurableScheduler.enqueue_task({
                    "task_id": f"scale-{i}-{uuid.uuid4().hex[:6]}",
                    "org_id": f"org-{i % 5}",
                    "app_name": "bench",
                    "function_name": "fn",
                    "image": "py",
                    "payload_b64": "eA==",
                })

            def _worker(wid: int):
                claimed = []
                while True:
                    c = DurableScheduler.claim_next_task_for_worker(f"scale-w-{wid}", max_containers=500, cpu_count=64, ram_gb=256.0)
                    if not c:
                        break
                    claimed.append(c["task_id"])
                return claimed

            with ThreadPoolExecutor(max_workers=12) as ex:
                batches = list(ex.map(_worker, range(12)))

            all_ids = [tid for b in batches for tid in b]
            self.assertEqual(len(all_ids), total_tasks)
            self.assertEqual(len(set(all_ids)), total_tasks)
        finally:
            close_all_pools()
            config.DATABASE_URL = orig_url

    def test_org_budgets_and_project_cost_allocation(self):
        Database.set_org_budget("org-bud", 10.0, alert_threshold_pct=50)
        self.assertTrue(Database.check_budget_allowed("org-bud")["allowed"])
        Database.topup_wallet("org-bud", 20.0)
        Database.deduct_wallet("org-bud", 6.0, task_id="t-b1")
        st = Database.check_budget_allowed("org-bud")
        self.assertTrue(st["allowed"])
        self.assertTrue(st["alert_triggered"])

        Database.deduct_wallet("org-bud", 5.0, task_id="t-b2")
        st2 = Database.check_budget_allowed("org-bud")
        self.assertFalse(st2["allowed"])

        Database.record_project_cost("org-bud", "prj-1", "api", 6.0)
        Database.record_project_cost("org-bud", "prj-1", "api", 5.0)
        alloc = Database.get_project_cost_allocation("org-bud")
        self.assertEqual(len(alloc), 1)
        self.assertEqual(int(alloc[0]["total_cost_cents"]), 1100)

    def test_postgres_1000_workers_and_100k_queued_tasks_scale(self):
        pg_url = (
            os.environ.get("OPENMODAL_TEST_POSTGRES_URL")
            or os.environ.get("OPENMODAL_POSTGRES_TEST_URL")
            or os.environ.get("OPENMODAL_TEST_DATABASE_URL")
            or ""
        ).strip()
        if not pg_url:
            if os.environ.get("OPENMODAL_REQUIRE_POSTGRES") == "1":
                self.fail("OPENMODAL_TEST_POSTGRES_URL missing while OPENMODAL_REQUIRE_POSTGRES=1")
            self.skipTest("PostgreSQL scale test requires OPENMODAL_TEST_POSTGRES_URL")

        from control_plane.db_backend import get_db
        from control_plane.durable_scheduler import DurableScheduler
        import concurrent.futures
        import uuid

        orig_url = config.DATABASE_URL
        config.DATABASE_URL = pg_url
        try:
            init_db()
            prefix = f"s100k_{uuid.uuid4().hex[:8]}"
            now = time.time()
            conn = get_db()
            cur = conn.cursor()
            try:
                worker_rows = [
                    (f"{prefix}_w_{i}", f"host-{i}", "local", 4, 8.0, "ONLINE", now, now)
                    for i in range(1000)
                ]
                cur.executemany(
                    """
                    INSERT INTO workers_state
                        (worker_id, hostname, region, cpu_count, ram_gb, status, connected_at, last_heartbeat)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (worker_id) DO NOTHING
                    """,
                    worker_rows,
                )
                task_rows = [
                    (f"{prefix}_t_{i}", "org-scale", "scale-app", "fn", "py", "eA==", "QUEUED", now, 0)
                    for i in range(100_000)
                ]
                cur.executemany(
                    """
                    INSERT INTO tasks
                        (task_id, org_id, app_name, function_name, image, payload_b64, status, created_at, priority)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (task_id) DO NOTHING
                    """,
                    task_rows,
                )
                conn.commit()
            finally:
                cur.close()
                conn.close()

            # Concurrently claim 120 tasks across 30 worker threads (max_containers=4 each) from the 100k-row queue
            claimed_ids: list[str] = []

            def _claim_batch(worker_idx: int) -> list[str]:
                wid = f"{prefix}_w_{worker_idx}"
                out: list[str] = []
                for _ in range(4):
                    t = DurableScheduler.claim_next_task_for_worker(wid, lease_ttl=60.0)
                    if t:
                        out.append(t["task_id"])
                return out

            with concurrent.futures.ThreadPoolExecutor(max_workers=12) as ex:
                for res in ex.map(_claim_batch, range(30)):
                    claimed_ids.extend(res)

            self.assertEqual(len(claimed_ids), 120)
            self.assertEqual(len(set(claimed_ids)), 120)

            # Cleanup synthetic scale rows so openmodal_test remains fast for other tests
            conn = get_db()
            cur = conn.cursor()
            try:
                cur.execute("DELETE FROM task_attempts WHERE task_id LIKE ?", (f"{prefix}_t_%",))
                cur.execute("DELETE FROM tasks WHERE task_id LIKE ?", (f"{prefix}_t_%",))
                cur.execute("DELETE FROM workers_state WHERE worker_id LIKE ?", (f"{prefix}_w_%",))
                conn.commit()
            finally:
                cur.close()
                conn.close()
        finally:
            config.DATABASE_URL = orig_url
