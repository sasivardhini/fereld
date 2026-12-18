import asyncio
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

from control_plane import config
from control_plane.database import Database, init_db
from control_plane.db_backend import get_db
from control_plane.security import (
    AuditLog,
    SlidingWindowRateLimiter,
    WorkerIdentityManager,
    decrypt_secret_payload,
    safe_join_path,
    validate_outbound_url,
)
from tests.test_security_and_worker import _asgi_request


class TestSecurityAndIsolation(unittest.TestCase):
    def setUp(self):
        self._orig_db_url = config.DATABASE_URL
        self._orig_db_path = config.DB_PATH
        self._tmp = tempfile.TemporaryDirectory()
        config.DATABASE_URL = ""
        config.DB_PATH = Path(self._tmp.name) / "test_sec.db"
        init_db()

    def tearDown(self):
        config.DATABASE_URL = self._orig_db_url
        config.DB_PATH = self._orig_db_path
        self._tmp.cleanup()

    def test_secret_encryption_at_rest_and_tamper_detection(self):
        Database.save_secret("stripe-prod", {"STRIPE_KEY": "sk_live_supersecret"}, org_id="org-sec")
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT env_vars_json FROM secrets WHERE org_id = ? AND secret_name = ?", ("org-sec", "stripe-prod"))
            raw = cur.fetchone()["env_vars_json"]

        self.assertTrue(raw.startswith("enc_v1:"))
        self.assertNotIn("sk_live_supersecret", raw)
        self.assertEqual(Database.get_secret("stripe-prod", org_id="org-sec"), {"STRIPE_KEY": "sk_live_supersecret"})

        # Tampering with ciphertext must fail MAC check
        tampered = raw[:-4] + ("AAAA" if not raw.endswith("AAAA") else "BBBB")
        with self.assertRaises(ValueError):
            decrypt_secret_payload(tampered)

    def test_tamper_resistant_hash_chained_audit_logs(self):
        AuditLog.record(org_id="org-1", actor_id="user-1", actor_role="admin", action="CREATE_KEY", resource_type="api_key", resource_id="k1")
        AuditLog.record(org_id="org-1", actor_id="user-1", actor_role="admin", action="CREATE_SECRET", resource_type="secret", resource_id="s1")
        self.assertTrue(AuditLog.verify_chain()["valid"])

        # Tamper with first row's action -> chain verification must fail
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("UPDATE audit_logs SET action = 'DELETE_EVERYTHING' WHERE id = 1")
            conn.commit()
        res = AuditLog.verify_chain()
        self.assertFalse(res["valid"])
        self.assertEqual(res["broken_id"], 1)

    def test_worker_enrollment_identity_and_revocation(self):
        tok_info = WorkerIdentityManager.mint_enrollment_token(org_id="org-1", ttl_seconds=60.0, max_uses=1)
        enroll_tok = tok_info["enrollment_token"]

        enrolled = WorkerIdentityManager.enroll_worker(enroll_tok, worker_id="w-sec-1")
        self.assertIsNotNone(enrolled)
        cred = enrolled["worker_credential"]
        self.assertTrue(cred.startswith("fereld_wrk_"))

        # Single-use enrollment token cannot be reused
        self.assertIsNone(WorkerIdentityManager.enroll_worker(enroll_tok, worker_id="w-sec-2"))

        # Valid credential authenticates
        self.assertIsNotNone(WorkerIdentityManager.verify_worker_credential("w-sec-1", cred))
        self.assertFalse(WorkerIdentityManager.is_worker_revoked("w-sec-1"))

        # Revoke worker -> credential immediately rejected
        self.assertTrue(WorkerIdentityManager.revoke_worker("w-sec-1"))
        self.assertIsNone(WorkerIdentityManager.verify_worker_credential("w-sec-1", cred))
        self.assertTrue(WorkerIdentityManager.is_worker_revoked("w-sec-1"))

    def test_ssrf_and_path_traversal_guards(self):
        for bad_url in (
            "http://169.254.169.254/latest/meta-data/",
            "http://127.0.0.1:8080/admin",
            "http://10.0.0.5/internal",
            "file:///etc/passwd",
        ):
            with self.assertRaises(ValueError):
                validate_outbound_url(bad_url)

        self.assertEqual(validate_outbound_url("https://api.github.com/repos"), "https://api.github.com/repos")

        with tempfile.TemporaryDirectory() as tmp:
            p = safe_join_path(tmp, "subdir/file.txt")
            self.assertTrue(str(p).startswith(str(Path(tmp).resolve())))
            with self.assertRaises(ValueError):
                safe_join_path(tmp, "../../etc/passwd")

    def test_fail_closed_unsupported_isolation_and_rate_limiter(self):
        from agent.worker import FereldWorker

        agent = FereldWorker.__new__(FereldWorker)
        agent.server_url = "http://127.0.0.1:8080"
        agent.docker_client = MagicMock()
        agent.docker_client.info.return_value = {"Runtimes": {"runc": {"path": "runc"}}}
        agent.active_tasks = {}
        agent.warm_pool = {}
        agent.held_debug_sessions = {}
        agent._canceled_tasks = set()
        agent.active_ws_inputs = {}
        agent.specs = {"gpus": []}

        ws = AsyncMock()
        # Requesting gvisor or microvm when neither runsc nor kata/firecracker exists MUST fail closed
        for iso_mode in ("gvisor", "microvm", "kata"):
            asyncio.run(
                agent._execute_task(
                    ws,
                    {
                        "task_id": f"task-fail-{iso_mode}",
                        "app_name": "app",
                        "function_name": "fn",
                        "image": "python:3.10-slim",
                        "payload_b64": "eA==",
                        "sandbox": iso_mode,
                    },
                )
            )
            sent_payloads = [call.args[0] for call in ws.send.call_args_list]
            self.assertTrue(any("TASK_FAILED" in p and "fail-closed" in p for p in sent_payloads))
            ws.send.reset_mock()

        limiter = SlidingWindowRateLimiter(max_requests=2, window_seconds=60.0)
        self.assertTrue(limiter.allow("ip-1")[0])
        self.assertTrue(limiter.allow("ip-1")[0])
        self.assertFalse(limiter.allow("ip-1")[0])

    def test_read_only_role_consistent_enforcement(self):
        import json
        from control_plane.main import app

        ro = Database.create_api_key("ro-user", org_id="default-org", role="read_only")["token"]
        headers = {"Authorization": f"Bearer {ro}"}

        async def _run():
            st1, _ = await _asgi_request(app, "GET", "/v1/sandboxes", headers=headers)
            st2, _ = await _asgi_request(app, "GET", "/v1/billing/wallet", headers=headers)
            st3, _ = await _asgi_request(app, "GET", "/v1/security/audit-logs", headers=headers)
            st4, _ = await _asgi_request(app, "POST", "/v1/billing/topup", headers=headers, body=json.dumps({"amount_usd": 10.0}).encode("utf-8"))
            st5, _ = await _asgi_request(app, "POST", "/v1/sandboxes", headers=headers, body=json.dumps({"image": "python:3.10-slim"}).encode("utf-8"))
            self.assertEqual(st1, 200)
            self.assertEqual(st2, 200)
            self.assertEqual(st3, 200)
            self.assertEqual(st4, 403)
            self.assertEqual(st5, 403)

        asyncio.run(_run())


class TestOrgAdminCannotRunPlatformOperations(unittest.TestCase):
    setUp = TestSecurityAndIsolation.setUp
    tearDown = TestSecurityAndIsolation.tearDown

    def test_org_admin_cannot_drain_replica_or_credit_wallet_via_reconcile(self):
        import json
        from control_plane.ha_coordinator import HACoordinator
        from control_plane.main import app

        admin = Database.create_api_key("org-admin", org_id="default-org", role="admin")["token"]
        headers = {"Authorization": f"Bearer {admin}", "content-type": "application/json"}
        before = Database.get_wallet("default-org")["balance_cents"]

        async def _run():
            drain, _ = await _asgi_request(app, "POST", "/v1/cluster/ha/drain", headers=headers)
            refund, _ = await _asgi_request(app, "POST", "/v1/billing/reconcile", headers=headers,
                                            body=json.dumps({"amount_usd": 1000.0, "kind": "REFUND"}).encode("utf-8"))
            return drain, refund

        drain, refund = asyncio.run(_run())
        self.assertEqual(drain, 403)
        self.assertEqual(refund, 403)
        self.assertFalse(HACoordinator.is_draining())
        self.assertEqual(Database.get_wallet("default-org")["balance_cents"], before)


class TestRequestBodyLimit(unittest.TestCase):
    def _call(self, chunks, content_length=None, limit=10):
        from control_plane.security import RequestBodyLimitMiddleware

        seen = {}

        async def app(scope, receive, send):
            body = b""
            while True:
                msg = await receive()
                if msg["type"] == "http.disconnect":
                    seen["disconnected"] = True
                    break
                body += msg.get("body", b"")
                if not msg.get("more_body"):
                    break
            seen["body"] = body
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"ok"})

        headers = [(b"content-length", str(content_length).encode())] if content_length is not None else []
        msgs = [{"type": "http.request", "body": c, "more_body": i < len(chunks) - 1} for i, c in enumerate(chunks)]
        sent = []

        async def receive():
            return msgs.pop(0) if msgs else {"type": "http.disconnect"}

        async def send(m):
            sent.append(m)

        asyncio.run(RequestBodyLimitMiddleware(app, max_bytes=limit)({"type": "http", "headers": headers}, receive, send))
        starts = [m["status"] for m in sent if m["type"] == "http.response.start"]
        return starts, seen

    def test_declared_length_boundaries(self):
        self.assertEqual(self._call([b"x" * 10], content_length=10)[0], [200])
        self.assertEqual(self._call([b"x" * 11], content_length=11)[0], [413])

    def test_chunked_body_without_content_length_is_capped(self):
        self.assertEqual(self._call([b"x" * 5, b"x" * 5])[0], [200])
        starts, seen = self._call([b"x" * 6, b"x" * 5, b"x" * 100])
        self.assertEqual(starts, [413])  # only the 413: the app's own response is suppressed
        self.assertTrue(seen.get("disconnected"))


class TestTaskApiRedactsSecretValues(unittest.TestCase):
    def test_public_task_view_hides_env_and_inline_secret_values(self):
        from control_plane.state import TaskRecord, public_task_view

        task = TaskRecord(task_id="t1", app_name="a", function_name="f", image="i",
                          env={"DB_PASSWORD": "pw", "FERELD_STORE_TOKEN": "tok"},
                          secrets=[{"name": "db"}, {"env_vars": {"INLINE": "v"}}])
        view = public_task_view(task)
        self.assertEqual(view["env"], {"DB_PASSWORD": "[REDACTED]", "FERELD_STORE_TOKEN": "[REDACTED]"})
        self.assertEqual(view["secrets"], [{"name": "db"}, {"env_vars": {"INLINE": "[REDACTED]"}}])
        self.assertEqual(task.env["DB_PASSWORD"], "pw")  # the worker still gets the real values
