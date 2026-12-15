import asyncio
import base64
import cloudpickle
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from tests.test_security_and_worker import _asgi_request


async def _asgi_websocket_exchange(app, path: str, query_string: str, incoming_frames=None):
    """Drives a WebSocket ASGI scope directly against FastAPI without needing a live TCP server."""
    incoming = list(incoming_frames or [])
    events_sent = []
    client_accepted = asyncio.Event()
    client_closed = asyncio.Event()

    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": path,
        "raw_path": path.encode("latin1"),
        "query_string": query_string.encode("latin1"),
        "headers": [(b"host", b"localhost")],
        "client": ("127.0.0.1", 51000),
        "server": ("127.0.0.1", 8080),
        "subprotocols": [],
    }

    idx = 0
    connect_sent = False

    async def receive():
        nonlocal connect_sent, idx
        if not connect_sent:
            connect_sent = True
            return {"type": "websocket.connect"}
        await client_accepted.wait()
        if idx < len(incoming):
            frame = incoming[idx]
            idx += 1
            return frame
        await client_closed.wait()
        return {"type": "websocket.disconnect", "code": 1000}

    async def send(msg):
        events_sent.append(msg)
        if msg["type"] == "websocket.accept":
            client_accepted.set()
        elif msg["type"] == "websocket.close":
            client_accepted.set()
            client_closed.set()

    await asyncio.wait_for(app(scope, receive, send), timeout=5.0)
    return events_sent


class TestRecoveryAndTrustBoundary(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp(prefix="om_m1_test_")
        self._db_file = Path(self._tmp_dir) / "test_fereld.db"
        import control_plane.config as cp_config
        import control_plane.database as cp_db
        from control_plane.state import state

        self._orig_cfg_db = cp_config.DB_PATH
        cp_config.DB_PATH = self._db_file
        state.workers.clear()
        state.worker_sockets.clear()
        state.tasks.clear()
        state.pending_queue.clear()
        state.web_endpoints.clear()
        state.task_wait_events.clear()
        state.task_yield_queues.clear()
        state.asgi_ws_out_queues.clear()
        cp_db.init_db()

    def tearDown(self):
        import control_plane.config as cp_config
        from control_plane.state import state

        state.workers.clear()
        state.worker_sockets.clear()
        state.tasks.clear()
        state.pending_queue.clear()
        state.web_endpoints.clear()
        state.task_wait_events.clear()
        state.task_yield_queues.clear()
        state.asgi_ws_out_queues.clear()
        cp_config.DB_PATH = self._orig_cfg_db
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def test_zero_cloudpickle_on_control_plane_and_pure_json_dispatch(self):
        from control_plane.main import app
        from control_plane.state import state, WorkerInfo
        import control_plane.config as cp_config

        repo_root = Path(__file__).resolve().parent.parent
        cp_dir = repo_root / "control_plane"
        for py_file in cp_dir.rglob("*.py"):
            content = py_file.read_text(encoding="utf-8")
            self.assertNotIn("cloudpickle", content, f"Unexpected cloudpickle reference in {py_file}")
        reqs = (cp_dir / "requirements.txt").read_text(encoding="utf-8")
        self.assertNotIn("cloudpickle", reqs)

        headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}", "Content-Type": "application/json"}
        opaque_payload = base64.b64encode(b"NOT_EVEN_UNPACKED_BY_CONTROL_PLANE").decode("ascii")

        # Register both a web endpoint and an ASGI HTTP/WS endpoint
        st, _ = asyncio.run(_asgi_request(
            app,
            "POST",
            "/v1/web/register",
            headers=headers,
            body=json.dumps({
                "app_name": "pure-json-app",
                "function_name": "echo_web",
                "method": "POST",
                "image": "python:3.10-slim",
                "payload_b64": opaque_payload,
            }).encode("utf-8"),
        ))
        self.assertEqual(st, 200)

        st, _ = asyncio.run(_asgi_request(
            app,
            "POST",
            "/v1/web/register",
            headers=headers,
            body=json.dumps({
                "app_name": "pure-json-app",
                "function_name": "asgi_endpoint",
                "image": "python:3.10-slim",
                "is_asgi": True,
                "payload_b64": opaque_payload,
            }).encode("utf-8"),
        ))
        self.assertEqual(st, 200)

        seen_invocations = []
        fake_ws = MagicMock()

        async def _fake_worker_send(msg):
            if msg.get("type") != "RUN_TASK":
                return
            tid = msg["task_id"]
            self.assertEqual(msg["payload_b64"], opaque_payload)
            inv = msg.get("invocation") or {}
            seen_invocations.append(inv)
            mode = inv.get("mode")
            if mode == "web":
                res = {"echo": inv["kwargs"]["msg"]}
                await state.notify_task_complete(tid, "", result_json=json.dumps({"value": res}))
            elif mode == "asgi_http":
                body_b64 = base64.b64encode(b'{"asgi":"ok"}').decode("ascii")
                res = {"status_code": 200, "headers": [["content-type", "application/json"]], "body_b64": body_b64}
                await state.notify_task_complete(tid, "", result_json=json.dumps({"value": res}))
            elif mode == "asgi_ws":
                q = state.asgi_ws_out_queues.get(tid)
                self.assertIsNotNone(q)
                q.put_nowait({"type": "websocket.accept"})
                q.put_nowait({"type": "websocket.send", "text": "pong-from-worker"})
                q.put_nowait({"type": "websocket.close", "code": 1000})

        fake_ws.send_json = AsyncMock(side_effect=_fake_worker_send)
        state.workers["w-json"] = WorkerInfo(worker_id="w-json", hostname="json-host", gpus=[], max_containers=4)
        state.worker_sockets["w-json"] = fake_ws

        # 1) Web endpoint via pure JSON invocation + result_json
        st, raw = asyncio.run(_asgi_request(
            app,
            "POST",
            "/web/pure-json-app/echo_web",
            headers={"Content-Type": "application/json"},
            body=json.dumps({"msg": "hello-json"}).encode("utf-8"),
        ))
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw.decode("utf-8")), {"echo": "hello-json"})

        # 2) ASGI HTTP endpoint via pure JSON invocation + result_json
        st, raw = asyncio.run(_asgi_request(app, "GET", "/web/pure-json-app/asgi_endpoint/ping?x=1"))
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw.decode("utf-8")), {"asgi": "ok"})

        # 3) ASGI WebSocket bridged via pure JSON RUN_TASK / ASGI_WS_EVENT
        ws_events = asyncio.run(_asgi_websocket_exchange(
            app,
            "/web/pure-json-app/asgi_endpoint/ws",
            "",
            incoming_frames=[{"type": "websocket.receive", "text": "ping"}],
        ))
        self.assertEqual([e["type"] for e in ws_events], ["websocket.accept", "websocket.send", "websocket.close"])
        self.assertEqual(ws_events[1]["text"], "pong-from-worker")
        self.assertEqual([inv["mode"] for inv in seen_invocations], ["web", "asgi_http", "asgi_ws"])

    def test_cluster_token_strictly_worker_only(self):
        from control_plane.main import app
        from control_plane.auth import verify_cluster_token
        import control_plane.config as cp_config

        cluster_tok = cp_config.CLUSTER_TOKEN
        self.assertTrue(verify_cluster_token(cluster_tok))

        async def _check():
            headers = {"Authorization": f"Bearer {cluster_tok}", "Content-Type": "application/json"}
            for method, path in (
                ("GET", "/api/status"),
                ("GET", "/v1/secrets"),
                ("GET", "/v1/apps"),
                ("POST", "/v1/tasks"),
            ):
                st, _ = await _asgi_request(app, method, path, headers=headers, body=b"{}")
                self.assertEqual(st, 401, f"CLUSTER_TOKEN must not authenticate {method} {path}")

            ws_events = await _asgi_websocket_exchange(app, "/ws/shell", f"token={cluster_tok}")
            self.assertEqual(len(ws_events), 1)
            self.assertEqual(ws_events[0]["type"], "websocket.close")
            self.assertEqual(ws_events[0]["code"], 4001)

        asyncio.run(_check())

    def test_cross_org_isolation_and_scoped_store_token(self):
        from control_plane.main import app
        from control_plane.database import Database
        from control_plane.state import state, WorkerInfo
        from control_plane.auth import mint_task_store_token
        import control_plane.config as cp_config

        org_a = Database.create_organization("Org Alpha")["org_id"]
        org_b = Database.create_organization("Org Beta")["org_id"]
        tok_a = Database.create_api_key("key-a", org_id=org_a, role="member")["token"]
        tok_b = Database.create_api_key("key-b", org_id=org_b, role="member")["token"]
        h_a = {"Authorization": f"Bearer {tok_a}", "Content-Type": "application/json"}
        h_b = {"Authorization": f"Bearer {tok_b}", "Content-Type": "application/json"}

        fake_ws = MagicMock()
        fake_ws.send_json = AsyncMock()
        state.workers["w-iso"] = WorkerInfo(worker_id="w-iso", hostname="iso-host", max_containers=4)
        state.worker_sockets["w-iso"] = fake_ws

        async def _check():
            # Secrets isolation
            st, _ = await _asgi_request(
                app, "POST", "/v1/secrets", headers=h_a,
                body=json.dumps({"name": "sec-a", "env_vars": {"K": "V"}}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            st, _ = await _asgi_request(app, "GET", "/v1/secrets/sec-a", headers=h_b)
            self.assertEqual(st, 404)
            st, raw = await _asgi_request(app, "GET", "/v1/secrets", headers=h_b)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw.decode("utf-8"))["secrets"], [])

            # Task submission + cross-org read/cancel isolation
            task_req = json.dumps({
                "app_name": "app-a",
                "function_name": "fn_a",
                "image": "python:3.10-slim",
                "payload_b64": "dummy-payload",
            }).encode("utf-8")
            st, raw = await _asgi_request(app, "POST", "/v1/tasks", headers=h_a, body=task_req)
            self.assertEqual(st, 200)
            tid = json.loads(raw.decode("utf-8"))["task_id"]

            for path, method in (
                (f"/v1/tasks/{tid}", "GET"),
                (f"/v1/tasks/{tid}/logs", "GET"),
                (f"/v1/tasks/{tid}/cancel", "POST"),
                (f"/v1/tasks/{tid}/debug", "GET"),
            ):
                st, _ = await _asgi_request(app, method, path, headers=h_b)
                self.assertEqual(st, 403, f"Expected 403 on cross-org {method} {path}")

            st, raw = await _asgi_request(app, "GET", "/api/ps", headers=h_b)
            self.assertEqual(st, 200)
            self.assertFalse(any(t["task_id"] == tid for t in json.loads(raw.decode("utf-8"))["active_tasks"]))

            # KV Stores / Queue org isolation + narrow task store token
            st, _ = await _asgi_request(app, "PUT", "/v1/stores/dict/shared/k", headers=h_a, body=b'{"value": 123}')
            self.assertEqual(st, 200)
            st, _ = await _asgi_request(app, "GET", "/v1/stores/dict/shared/k", headers=h_b)
            self.assertEqual(st, 404)

            store_tok = mint_task_store_token(tid, org_a)
            h_store = {"Authorization": f"Bearer {store_tok}", "Content-Type": "application/json"}
            st, raw = await _asgi_request(app, "GET", "/v1/stores/dict/shared/k", headers=h_store)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw.decode("utf-8"))["value"], 123)
            # Store token must NOT grant access to non-store routes
            for forbidden_path in ("/v1/secrets", "/api/status", "/api/ps"):
                st, _ = await _asgi_request(app, "GET", forbidden_path, headers=h_store)
                self.assertEqual(st, 401)

            # Apps / Web / Cron / Models / LoRA / Artifacts / Workflows / Billing / Domains / Sandboxes / Status
            st, _ = await _asgi_request(
                app, "POST", "/v1/web/register", headers=h_a,
                body=json.dumps({"app_name": "app-a", "function_name": "w", "image": "python:3.10-slim", "payload_b64": "x"}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            st, _ = await _asgi_request(
                app, "POST", "/v1/web/register", headers=h_b,
                body=json.dumps({"app_name": "app-a", "function_name": "w", "image": "python:3.10-slim", "payload_b64": "x"}).encode("utf-8"),
            )
            self.assertEqual(st, 403)

            st, _ = await _asgi_request(
                app, "POST", "/v1/cron/register", headers=h_a,
                body=json.dumps({"app_name": "app-a", "function_name": "c", "schedule_type": "PERIOD", "schedule_expr": "60", "image": "python:3.10-slim", "payload_b64": ""}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            st, _ = await _asgi_request(app, "DELETE", "/v1/cron/app-a/c", headers=h_b)
            self.assertEqual(st, 403)

            st, _ = await _asgi_request(
                app, "POST", "/v1/llm/register", headers=h_a,
                body=json.dumps({"model_id": "org-a/m", "app_name": "app-a", "function_name": "f", "payload_b64": "x"}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            st, _ = await _asgi_request(app, "GET", "/v1/models/org-a/m", headers=h_b)
            self.assertEqual(st, 403)

            st, _ = await _asgi_request(
                app, "POST", "/v1/lora/register", headers=h_a,
                body=json.dumps({"adapter_id": "lora-a", "base_model": "org-a/m", "app_name": "app-a"}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            st, _ = await _asgi_request(app, "GET", "/v1/lora/lora-a", headers=h_b)
            self.assertEqual(st, 403)

            st, _ = await _asgi_request(
                app, "POST", "/v1/artifacts/register", headers=h_a,
                body=json.dumps({"name": "art-a", "version": "v1", "manifest": {}}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            st, raw = await _asgi_request(app, "GET", "/v1/artifacts", headers=h_b)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(raw.decode("utf-8"))["artifacts"], [])

            st, _ = await _asgi_request(
                app, "POST", "/v1/workflows", headers=h_a,
                body=json.dumps({"workflow_id": "wf-a", "name": "wf", "app_name": "app-a"}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            st, _ = await _asgi_request(app, "GET", "/v1/workflows/wf-a", headers=h_b)
            self.assertEqual(st, 403)

            st, _ = await _asgi_request(app, "GET", f"/v1/billing/wallet?org_id={org_a}", headers=h_b)
            self.assertEqual(st, 403)

            Database.save_sandbox("sb-a1", "app-a", "w-1", "python:3.10-slim", org_id=org_a)
            st, _ = await _asgi_request(app, "GET", "/v1/sandboxes/sb-a1", headers=h_b)
            self.assertEqual(st, 403)

            vol_name = f"vol-a-{os.getpid()}-{int(time.time() * 1000)}"
            shutil.rmtree(f"/tmp/fereld_volumes/{vol_name}", ignore_errors=True)
            try:
                st, _ = await _asgi_request(
                    app, "POST", f"/v1/volumes/{vol_name}/upload?path=test.txt",
                    headers={"Authorization": f"Bearer {tok_a}"},
                    body=b"secret-data",
                )
                self.assertEqual(st, 200)
                st, _ = await _asgi_request(app, "GET", f"/v1/volumes/{vol_name}/ls", headers=h_b)
                self.assertEqual(st, 403)

                st, raw = await _asgi_request(app, "GET", "/api/status", headers=h_b)
                self.assertEqual(st, 200)
                status_b = json.loads(raw.decode("utf-8"))
                self.assertEqual(status_b["total_secrets"], 0)
                self.assertEqual(status_b["total_tasks"], 0)
                self.assertEqual(status_b["total_apps"], 0)
                self.assertEqual(status_b["total_artifacts"], 0)
                self.assertEqual(status_b["total_workflows"], 0)
                self.assertEqual(status_b["total_llms"], 0)
                self.assertEqual(status_b["total_sandboxes"], 0)
                self.assertEqual(status_b["total_loras"], 0)
                self.assertEqual(status_b["total_volumes"], 0)
                self.assertEqual(status_b["apps"], [])
            finally:
                shutil.rmtree(f"/tmp/fereld_volumes/{vol_name}", ignore_errors=True)

        asyncio.run(_check())

    def test_fail_closed_startup_loopback_secrets_and_explicit_errors(self):
        import control_plane.config as cp_config
        from control_plane.main import app

        dev_file = Path(self._tmp_dir) / "dev-secrets.json"
        with patch.object(cp_config, "DEV_SECRETS_FILE", dev_file):
            api_k, cls_t = cp_config._load_or_create_loopback_dev_secrets()
            self.assertTrue(api_k.startswith("om_dev_"))
            self.assertTrue(cls_t.startswith("om_cluster_"))
            self.assertTrue(dev_file.exists())

        with patch.object(cp_config, "ADMIN_API_KEY", "om-test-api"), patch.object(cp_config, "CLUSTER_TOKEN", "om-test-cls"):
            cp_config.validate_startup_credentials("127.0.0.1")

        # Non-loopback without explicit non-placeholder keys must fail closed
        for bad_api, bad_cls in (
            ("", "strong-cls-token"),
            ("dev-secret-key", "strong-cls-token"),
            ("strong-api-key", "cluster-secret-token"),
        ):
            with patch.dict(os.environ, {"FERELD_API_KEY": bad_api, "FERELD_CLUSTER_TOKEN": bad_cls}):
                with self.assertRaises(RuntimeError):
                    cp_config.validate_startup_credentials("0.0.0.0")

        with patch.dict(os.environ, {"FERELD_API_KEY": "strong-api-key", "FERELD_CLUSTER_TOKEN": "strong-cls-token"}):
            cp_config.validate_startup_credentials("0.0.0.0")

        # Explicit gateway / autoscaler / webhook failure contracts
        headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}", "Content-Type": "application/json"}
        st, raw = asyncio.run(_asgi_request(
            app, "POST", "/v1/chat/completions", headers=headers,
            body=json.dumps({"model": "unknown/model", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
        ))
        self.assertEqual(st, 404)
        self.assertEqual(json.loads(raw.decode("utf-8"))["detail"]["error"]["code"], "model_not_found")

        st, raw = asyncio.run(_asgi_request(app, "POST", "/v1/autoscaler/check", headers=headers))
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["status"], "disabled")

        st, _ = asyncio.run(_asgi_request(
            app, "POST", "/v1/autoscaler/config", headers=headers,
            body=json.dumps({"enabled": True}).encode("utf-8"),
        ))
        self.assertEqual(st, 501)

        with patch.object(cp_config, "HOST", "0.0.0.0"), patch.object(cp_config, "STRIPE_WEBHOOK_SECRET", ""):
            st, _ = asyncio.run(_asgi_request(
                app, "POST", "/v1/billing/webhook/stripe",
                headers={"Content-Type": "application/json"},
                body=b'{"type":"checkout.session.completed","data":{"object":{"amount":100}}}',
            ))
            self.assertEqual(st, 503)

    def test_idempotency_bounded_worker_recovery_and_restart_recovery(self):
        import control_plane.config as cp_config
        from control_plane.main import app
        from control_plane.state import state, WorkerInfo, TaskRecord
        from control_plane.database import Database
        from fereld.function import FunctionCall

        headers = {
            "Authorization": f"Bearer {cp_config.ADMIN_API_KEY}",
            "Content-Type": "application/json",
            "Idempotency-Key": "idem-job-123",
        }
        payload_b64 = base64.b64encode(cloudpickle.dumps({"func": lambda: 42, "args": (), "kwargs": {}, "name": "fn"})).decode("ascii")
        task_req = json.dumps({
            "app_name": "idem-app",
            "function_name": "fn",
            "image": "python:3.10-slim",
            "max_worker_recoveries": 2,
            "payload_b64": payload_b64,
        }).encode("utf-8")

        # Connect a full worker w0 (max_containers=0) so POST /v1/tasks queues tid without dispatching yet,
        # then test bounded recovery across w1 -> w2 -> w3 exhaustion.
        ws0 = MagicMock()
        ws0.send_json = AsyncMock()
        ws0.close = AsyncMock()
        state.workers["w0"] = WorkerInfo(worker_id="w0", hostname="h0", max_containers=0)
        state.worker_sockets["w0"] = ws0

        st1, raw1 = asyncio.run(_asgi_request(app, "POST", "/v1/tasks", headers=headers, body=task_req))
        st2, raw2 = asyncio.run(_asgi_request(app, "POST", "/v1/tasks", headers=headers, body=task_req))
        self.assertEqual((st1, st2), (200, 200))
        d1, d2 = json.loads(raw1.decode("utf-8")), json.loads(raw2.decode("utf-8"))
        self.assertEqual(d1["task_id"], d2["task_id"])
        self.assertTrue(d2.get("deduplicated"))
        tid = d1["task_id"]

        # Connect w1 & w2, dispatch queued task, induce bounded recovery across 2 disconnects + 1 exhaustion
        async def _recovery_flow():
            state.workers.pop("w0", None)
            state.worker_sockets.pop("w0", None)
            ws1, ws2 = MagicMock(), MagicMock()
            ws1.send_json = AsyncMock()
            ws1.close = AsyncMock()
            ws2.send_json = AsyncMock()
            ws2.close = AsyncMock()

            await state.register_worker(WorkerInfo(worker_id="w1", hostname="h1", max_containers=1), ws1)
            await asyncio.sleep(0.05)
            self.assertEqual(state.tasks[tid].status, "RUNNING")
            self.assertEqual(state.tasks[tid].worker_id, "w1")

            await state.register_worker(WorkerInfo(worker_id="w2", hostname="h2", max_containers=1), ws2)
            # Loss #1 (via unregister_worker): recovers onto w2 (recovery_count = 1)
            await state.unregister_worker("w1", reason="socket drop")
            self.assertEqual(state.tasks[tid].worker_recovery_count, 1)
            self.assertEqual(state.tasks[tid].status, "RUNNING")
            self.assertEqual(state.tasks[tid].worker_id, "w2")

            # Register w3 and induce stale heartbeat eviction on w2 (recovery_count = 2)
            ws3 = MagicMock()
            ws3.send_json = AsyncMock()
            ws3.close = AsyncMock()
            await state.register_worker(WorkerInfo(worker_id="w3", hostname="h3", max_containers=1), ws3)
            state.workers["w2"].last_heartbeat = time.time() - 120.0
            evicted = await state.check_evict_dead_workers(timeout_seconds=35.0)
            self.assertIn("w2", evicted)
            await asyncio.sleep(0.05)
            self.assertEqual(state.tasks[tid].worker_recovery_count, 2)
            self.assertEqual(state.tasks[tid].worker_id, "w3")

            # Loss #3 exhausts max_worker_recoveries=2 -> FAILED explicitly
            await state.unregister_worker("w3", reason="third drop")
            self.assertEqual(state.tasks[tid].status, "FAILED")
            self.assertIn("exhausted", state.tasks[tid].error)

        asyncio.run(_recovery_flow())

        # Startup recovery: persist one RUNNING recoverable task & one exhausted RUNNING task, then reload
        rec_tid = "rec-restart-ok"
        ex_tid = "rec-restart-exhausted"
        Database.save_task(TaskRecord(
            task_id=rec_tid, app_name="a", function_name="f", image="python:3.10-slim",
            status="RUNNING", worker_id="gone-w", payload_b64=payload_b64,
            max_worker_recoveries=2, worker_recovery_count=0, attempt_count=1,
        ).model_dump())
        Database.save_task(TaskRecord(
            task_id=ex_tid, app_name="a", function_name="f", image="python:3.10-slim",
            status="RUNNING", worker_id="gone-w", payload_b64=payload_b64,
            max_worker_recoveries=1, worker_recovery_count=1, attempt_count=2,
        ).model_dump())

        summary = Database.prepare_startup_recovery()
        self.assertEqual(summary["requeued"], 1)
        self.assertEqual(summary["failed"], 1)
        state._load_from_db()
        self.assertEqual(state.tasks[rec_tid].status, "QUEUED")
        self.assertIn(rec_tid, state.pending_queue)
        self.assertEqual(state.tasks[ex_tid].status, "FAILED")

        # FunctionCall.get_async HTTP fallback when WS drops
        done_tid = "poll-fallback-ok"
        expected_b64 = base64.b64encode(cloudpickle.dumps("recovered-result")).decode("ascii")
        Database.save_task(TaskRecord(
            task_id=done_tid, app_name="a", function_name="f", image="python:3.10-slim",
            status="COMPLETED", result_b64=expected_b64,
        ).model_dump())

        call = FunctionCall(done_tid)
        with patch("websockets.connect", side_effect=OSError("WS dropped")), \
             patch("urllib.request.urlopen") as mock_urlopen:
            mock_resp = MagicMock()
            mock_resp.read.return_value = json.dumps({"status": "COMPLETED", "result_b64": expected_b64}).encode("utf-8")
            mock_resp.__enter__.return_value = mock_resp
            mock_urlopen.return_value = mock_resp
            res = asyncio.run(call.get_async(timeout=5.0))
            self.assertEqual(res, "recovered-result")

    def test_gpu_reservations_reach_immediate_and_queued_worker_dispatch(self):
        from control_plane import config
        from control_plane.main import app
        from control_plane.state import state, WorkerInfo

        headers = {
            "Authorization": f"Bearer {config.ADMIN_API_KEY}",
            "Content-Type": "application/json",
        }
        gpu_ids = ["GPU-dispatch-a100-0", "GPU-dispatch-a100-1"]
        gpus = [{"uuid": uid, "name": "NVIDIA A100", "vram_total_mb": 40960} for uid in gpu_ids]
        payload = json.dumps({
            "app_name": "gpu-dispatch", "function_name": "fn",
            "image": "python:3.10-slim", "gpu": "A100:2",
            "payload_b64": "eA==",
        }).encode("utf-8")

        async def exercise():
            ws = MagicMock()
            ws.send_json = AsyncMock()
            ws.close = AsyncMock()
            worker = WorkerInfo(worker_id="gpu-dispatch-worker", hostname="gpu-host",
                                gpus=gpus, cpu_count=8, ram_gb=16, max_containers=1)
            await state.register_worker(worker, ws)
            status, raw = await _asgi_request(app, "POST", "/v1/tasks", headers=headers, body=payload)
            self.assertEqual(status, 200, raw)
            first_id = json.loads(raw)["task_id"]
            first = ws.send_json.call_args.args[0]
            self.assertEqual(first["task_id"], first_id)
            self.assertEqual(sorted(first["allocated_gpu_uuids"]), sorted(gpu_ids))

            status, raw = await _asgi_request(app, "POST", "/v1/tasks", headers=headers, body=payload)
            self.assertEqual(status, 200, raw)
            second = json.loads(raw)
            self.assertEqual(second["status"], "QUEUED")
            self.assertEqual(ws.send_json.await_count, 1)

            self.assertTrue(await state.notify_task_complete(
                first_id, "eA==", worker_id=worker.worker_id,
                attempt_id=first["attempt_id"], fencing_token=first["fencing_token"],
            ))
            await state.dispatch_next_pending()
            await asyncio.sleep(0)
            dispatched = [c.args[0] for c in ws.send_json.call_args_list
                          if c.args[0].get("task_id") == second["task_id"]]
            self.assertEqual(len(dispatched), 1)
            self.assertEqual(sorted(dispatched[0]["allocated_gpu_uuids"]), sorted(gpu_ids))

        asyncio.run(exercise())

    def test_worker_nvidia_gpu_device_request_passthrough_and_token_resolution(self):
        from agent.worker import FereldWorker, _resolve_worker_cluster_token
        from fereld.config import Config

        # GPU execution must be bound to a scheduler reservation, never all devices.
        specs = {"gpus": [{"name": "NVIDIA RTX 4090", "uuid": "GPU-test-4090"}]}
        with self.assertRaises(RuntimeError):
            FereldWorker._build_gpu_device_requests(True, specs)
        reqs = FereldWorker._build_gpu_device_requests(True, specs, ["GPU-test-4090"])
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].device_ids, ["GPU-test-4090"])
        self.assertNotEqual(reqs[0].count, -1)
        self.assertEqual(reqs[0].capabilities, [["gpu"]])

        reqs_named = FereldWorker._build_gpu_device_requests("4090", specs, ["GPU-test-4090"])
        self.assertEqual(reqs_named[0].device_ids, ["GPU-test-4090"])

        # Apple MPS / CPU workers do NOT emit NVIDIA DeviceRequests
        self.assertEqual(FereldWorker._build_gpu_device_requests("apple", {"gpus": [{"name": "Apple M5 (Metal/MPS)"}]}), [])
        self.assertEqual(FereldWorker._build_gpu_device_requests(False, {"gpus": [{"name": "NVIDIA RTX 4090"}]}), [])

        # Worker cluster token resolution: remote fails without token, loopback uses dev-secrets.json
        with patch.dict(os.environ, {"FERELD_CLUSTER_TOKEN": ""}):
            with self.assertRaises(SystemExit):
                _resolve_worker_cluster_token("http://192.168.1.50:8080", "")

            fake_home = Path(self._tmp_dir)
            secrets_path = fake_home / ".fereld" / "dev-secrets.json"
            secrets_path.parent.mkdir(parents=True, exist_ok=True)
            secrets_path.write_text(json.dumps({"cluster_token": "om_cluster_local_123", "api_key": "om_dev_local_123"}), encoding="utf-8")
            # Even if legacy ~/.fereld/config.json holds deprecated dev-secret-key, loopback SDK falls back to dev-secrets.json
            (fake_home / ".fereld" / "config.json").write_text(
                json.dumps({"control_plane_url": "http://localhost:8080", "api_key": "dev-secret-key"}),
                encoding="utf-8",
            )
            with patch("pathlib.Path.home", return_value=fake_home):
                self.assertEqual(_resolve_worker_cluster_token("http://127.0.0.1:8080", ""), "om_cluster_local_123")
                with patch.dict(os.environ, {"FERELD_API_KEY": "", "FERELD_STORE_TOKEN": "", "FERELD_CONTROL_PLANE_URL": ""}):
                    cfg = Config()
                    self.assertEqual(cfg.api_key, "om_dev_local_123")


if __name__ == "__main__":
    unittest.main()
