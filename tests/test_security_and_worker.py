import asyncio
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch


async def _asgi_request(app, method: str, path: str, headers=None, body: bytes = b""):
    """Executes an HTTP request directly against the ASGI app without requiring httpx."""
    raw_headers = [(b"host", b"localhost")]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin1"), v.encode("latin1")))
    path_only, _, query_str = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path_only,
        "raw_path": path_only.encode("latin1"),
        "query_string": query_str.encode("latin1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    sent = []
    received = False

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    resp_body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], resp_body


class TestWorkerErrorHandling(unittest.TestCase):
    def test_execute_task_reports_failed_when_container_creation_raises(self):
        from agent.worker import FereldWorker

        worker = object.__new__(FereldWorker)
        worker.server_url = "http://localhost:8080"
        worker.worker_id = "test-worker"
        worker.specs = {"gpus": []}
        worker.active_tasks = {}
        worker.warm_pool = {}
        worker.docker_client = MagicMock()
        worker.docker_client.containers.run.side_effect = RuntimeError("Docker daemon socket dropped")

        ws = MagicMock()
        ws.send = AsyncMock()

        task_data = {
            "task_id": "task-err-12345678",
            "app_name": "test-app",
            "function_name": "test_fn",
            "image": "python:3.10-slim",
            "payload_b64": "gAWVFwAAAAAAAAB9lIwEZnVuY5ROjARhcmdzlCljBH0u",
        }

        asyncio.run(worker._execute_task(ws, task_data))

        self.assertNotIn("task-err-12345678", worker.active_tasks)
        sent_messages = [json.loads(call.args[0]) for call in ws.send.await_args_list]
        failed_msgs = [m for m in sent_messages if m.get("type") == "TASK_FAILED"]
        self.assertEqual(len(failed_msgs), 1)
        self.assertIn("Docker daemon socket dropped", failed_msgs[0]["error"])

    def test_execute_task_kills_container_and_reports_failure_on_timeout(self):
        import threading
        from agent.worker import FereldWorker

        killed = threading.Event()

        class _HangingContainer:
            id = "c-timeout"

            def logs(self, stream=True, follow=True):
                yield b"started\n"
                killed.wait(30)  # blocks like a task that never finishes, until the container dies

            def kill(self):
                killed.set()

            def remove(self, force=False):
                pass

        worker = object.__new__(FereldWorker)
        worker.server_url = "http://localhost:8080"
        worker.worker_id = "test-worker"
        worker.specs = {"gpus": []}
        worker.active_tasks = {}
        worker.warm_pool = {}
        worker._canceled_tasks = set()
        worker.docker_client = MagicMock()
        worker.docker_client.containers.run.return_value = _HangingContainer()

        ws = MagicMock()
        ws.send = AsyncMock()
        task_data = {
            "task_id": "task-timeout-1234",
            "app_name": "test-app",
            "function_name": "test_fn",
            "image": "python:3.10-slim",
            "payload_b64": "gAWVFwAAAAAAAAB9lIwEZnVuY5ROjARhcmdzlCljBH0u",
            "timeout": 1,
            "attempt_id": "att-1",
            "fencing_token": 3,
        }
        started = time.monotonic()
        asyncio.run(worker._execute_task(ws, task_data))

        self.assertTrue(killed.is_set(), "the timed-out container was not killed")
        self.assertLess(time.monotonic() - started, 15)
        self.assertNotIn("task-timeout-1234", worker.active_tasks)
        sent = [json.loads(call.args[0]) for call in ws.send.await_args_list]
        failed = [m for m in sent if m.get("type") == "TASK_FAILED"]
        self.assertEqual(len(failed), 1)
        self.assertIn("timed out after 1s", failed[0]["error"])
        self.assertEqual((failed[0]["attempt_id"], failed[0]["fencing_token"]), ("att-1", 3))
        self.assertFalse(any(m.get("type") == "TASK_COMPLETE" for m in sent))

    def test_final_report_is_held_while_control_plane_is_down_and_sent_after_reconnect(self):
        from agent.worker import FereldWorker

        worker = object.__new__(FereldWorker)
        dead = MagicMock()
        dead.send = AsyncMock(side_effect=ConnectionError("no close frame received or sent"))
        live = MagicMock()
        live.send = AsyncMock()

        async def _scenario():
            await worker._send_report(dead, {"type": "LOG", "task_id": "t1", "data": "x"})
            await worker._send_report(dead, {"type": "TASK_FAILED", "task_id": "t1", "fencing_token": 2}, terminal=True)
            worker._current_ws = live
            await worker._flush_pending_reports(live)

        asyncio.run(_scenario())
        sent = [json.loads(c.args[0]) for c in live.send.await_args_list]
        self.assertEqual(sent, [{"type": "TASK_FAILED", "task_id": "t1", "fencing_token": 2}])
        self.assertEqual(worker._pending_reports, [])

    def test_create_sandbox_applies_cpu_and_memory_limits(self):
        from agent.worker import FereldWorker

        worker = object.__new__(FereldWorker)
        worker.active_sandboxes = {}
        worker.docker_client = MagicMock()
        fake_container = MagicMock()
        worker.docker_client.containers.run.return_value = fake_container

        ws = MagicMock()
        ws.send = AsyncMock()

        msg = {
            "request_id": "req-1",
            "sandbox_id": "sb-123456789012",
            "image": "python:3.10-slim",
            "cpu": 1.5,
            "memory": "512Mi",
        }

        asyncio.run(worker._create_sandbox(ws, msg))

        run_kwargs = worker.docker_client.containers.run.call_args.kwargs
        self.assertEqual(run_kwargs["nano_cpus"], 1_500_000_000)
        self.assertEqual(run_kwargs["mem_limit"], "512m")
        self.assertIn("sb-123456789012", worker.active_sandboxes)


class TestSDKDefaultTimeout(unittest.TestCase):
    def test_function_call_default_timeout_prevents_infinite_hang(self):
        from fereld.function import FunctionCall

        call = FunctionCall("task-timeout-1234")

        class NeverEndingWS:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc, tb):
                return False

            async def recv(self):
                await asyncio.sleep(5)
                return "{}"

        with patch.dict(os.environ, {"FERELD_TASK_TIMEOUT": "0.1"}):
            with patch("websockets.connect", return_value=NeverEndingWS()):
                with self.assertRaises(TimeoutError):
                    asyncio.run(call.get_async())


class TestControlPlaneSecurityAndConfig(unittest.TestCase):
    def test_db_path_uses_dynamic_repo_relative_path(self):
        import control_plane.config as cp_config

        expected_root = Path(__file__).resolve().parent.parent
        self.assertEqual(cp_config.BASE_DIR, expected_root)
        self.assertEqual(cp_config.DB_PATH, expected_root / "fereld.db")
        db_source = (expected_root / "control_plane" / "database.py").read_text(encoding="utf-8")
        self.assertNotIn("/Users/", db_source)

    def test_auth_required_on_openai_status_and_cancel(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            temp_db = os.path.join(tmpdir, "test_fereld.db")
            with patch("control_plane.config.DB_PATH", Path(temp_db)):
                import control_plane.config as cp_config
                from control_plane.main import app
                from control_plane.database import init_db

                init_db()

                async def _check():
                    chat_payload = json.dumps({
                        "model": "test/nonexistent-model",
                        "messages": [{"role": "user", "content": "hi"}],
                    }).encode("utf-8")

                    # Unauthenticated requests must fail with 401
                    st, _ = await _asgi_request(app, "GET", "/v1/models")
                    self.assertEqual(st, 401)

                    st, _ = await _asgi_request(
                        app,
                        "POST",
                        "/v1/chat/completions",
                        headers={"Content-Type": "application/json"},
                        body=chat_payload,
                    )
                    self.assertEqual(st, 401)

                    st, _ = await _asgi_request(app, "GET", "/api/status")
                    self.assertEqual(st, 401)

                    st, _ = await _asgi_request(app, "POST", "/v1/tasks/nonexistent/cancel")
                    self.assertEqual(st, 401)

                    # Placeholder dev key must NOT be accepted
                    bad_headers = {"Authorization": "Bearer dev-secret-key"}
                    st, _ = await _asgi_request(app, "GET", "/v1/models", headers=bad_headers)
                    self.assertEqual(st, 401)

                    # Configured admin key passes auth check
                    headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}"}
                    st, _ = await _asgi_request(app, "GET", "/v1/models", headers=headers)
                    self.assertEqual(st, 200)

                    st, _ = await _asgi_request(app, "GET", "/api/status", headers=headers)
                    self.assertEqual(st, 200)

                    st, _ = await _asgi_request(app, "POST", "/v1/tasks/nonexistent/cancel", headers=headers)
                    self.assertEqual(st, 404)

                asyncio.run(_check())

    def test_stripe_webhook_hmac_verification_when_secret_configured(self):
        from fastapi import HTTPException
        from control_plane.routes.billing import _verify_stripe_signature

        secret = "whsec_test_secret"
        payload = b'{"type":"checkout.session.completed","data":{"object":{"amount":500}}}'
        ts = str(int(time.time()))
        sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload, hashlib.sha256).hexdigest()

        # Valid signature passes
        _verify_stripe_signature(payload, f"t={ts},v1={sig}", secret)

        # Missing or invalid signature fails with 401
        with self.assertRaises(HTTPException) as ctx:
            _verify_stripe_signature(payload, "", secret)
        self.assertEqual(ctx.exception.status_code, 401)

        with self.assertRaises(HTTPException) as ctx2:
            _verify_stripe_signature(payload, f"t={ts},v1=deadbeef", secret)
        self.assertEqual(ctx2.exception.status_code, 401)

    def test_volume_path_traversal_protection(self):
        from fastapi import HTTPException
        from control_plane.routes.volumes import _get_vol_path

        # Normal valid volume and subpath
        path = _get_vol_path("myvol", "sub/file.txt")
        self.assertTrue(path.endswith("myvol/sub/file.txt"))

        # Traversal in volume name
        with self.assertRaises(HTTPException) as ctx:
            _get_vol_path("../../etc", "passwd")
        self.assertEqual(ctx.exception.status_code, 400)

        # Traversal in subpath
        with self.assertRaises(HTTPException) as ctx2:
            _get_vol_path("myvol", "../../etc/passwd")
        self.assertEqual(ctx2.exception.status_code, 400)

    def test_snapshot_path_traversal_protection(self):
        from sdk.fereld.snapshot import Snapshot

        # Valid snapshot id
        self.assertEqual(Snapshot._validate_snapshot_id("my-model-weights_v1"), "my-model-weights_v1")

        # Traversal attempts
        with self.assertRaises(ValueError):
            Snapshot._validate_snapshot_id("../../../etc/shadow")
        with self.assertRaises(ValueError):
            Snapshot._validate_snapshot_id("foo/bar")

    def test_timing_safe_auth_verification(self):
        import control_plane.config as cp_config
        from control_plane.auth import verify_cluster_token, _resolve_token
        from fastapi import HTTPException

        self.assertTrue(verify_cluster_token(cp_config.CLUSTER_TOKEN))
        self.assertFalse(verify_cluster_token("cluster-secret-token"))
        self.assertFalse(verify_cluster_token("invalid-token"))

        res = _resolve_token(cp_config.ADMIN_API_KEY)
        self.assertEqual(res["role"], "admin")

        with self.assertRaises(HTTPException) as ctx:
            _resolve_token("dev-secret-key")
        self.assertEqual(ctx.exception.status_code, 401)

        with self.assertRaises(HTTPException) as ctx2:
            _resolve_token("wrong-secret-token")
        self.assertEqual(ctx2.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
