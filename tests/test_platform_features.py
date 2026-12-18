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
import yaml

from tests.test_security_and_worker import _asgi_request


async def _asgi_stream_request(app, method: str, path: str, headers=None, body: bytes = b""):
    """ASGI helper that holds receive() open until streaming response completes."""
    raw_headers = [(b"host", b"localhost")]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin1"), v.encode("latin1")))
    path, _, query = path.partition("?")
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("latin1"),
        "query_string": query.encode("latin1"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    sent = []
    received = False
    done_event = asyncio.Event()

    async def receive():
        nonlocal received
        if not received:
            received = True
            return {"type": "http.request", "body": body, "more_body": False}
        await done_event.wait()
        return {"type": "http.disconnect"}

    async def send(msg):
        sent.append(msg)
        if msg.get("type") == "http.response.body" and not msg.get("more_body", False):
            done_event.set()

    await app(scope, receive, send)
    start = next(m for m in sent if m["type"] == "http.response.start")
    resp_body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
    return start["status"], resp_body


class TestPlatformFeatures(unittest.TestCase):
    def setUp(self):
        self._tmp_dir = tempfile.mkdtemp(prefix="fereld_test_")
        self._db_file = Path(self._tmp_dir) / "test_fereld.db"
        import control_plane.config as cp_config
        import control_plane.database as cp_db

        self._orig_cfg_db = cp_config.DB_PATH
        cp_config.DB_PATH = self._db_file
        cp_db.init_db()

    def tearDown(self):
        import control_plane.config as cp_config

        cp_config.DB_PATH = self._orig_cfg_db
        shutil.rmtree(self._tmp_dir, ignore_errors=True)

    def test_cron_next_run_parser_and_routes(self):
        from datetime import datetime
        from control_plane.main import app
        from control_plane.scheduler import next_cron_time
        import control_plane.config as cp_config

        base = datetime(2026, 11, 11, 10, 7, 30).timestamp()
        nxt = next_cron_time("*/15 * * * *", after_ts=base)
        nxt_dt = datetime.fromtimestamp(nxt)
        self.assertEqual((nxt_dt.hour, nxt_dt.minute), (10, 15))

        nxt_daily = next_cron_time("@daily", after_ts=base)
        self.assertEqual(datetime.fromtimestamp(nxt_daily).hour, 0)
        self.assertEqual(datetime.fromtimestamp(nxt_daily).minute, 0)
        self.assertGreater(nxt_daily, base)

        with self.assertRaises(ValueError):
            next_cron_time("invalid cron expr")

        # Unauthenticated /v1/cron/list must return 401
        status, _ = asyncio.run(_asgi_request(app, "GET", "/v1/cron/list"))
        self.assertEqual(status, 401)

        headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}", "Content-Type": "application/json"}
        bad_payload = json.dumps({
            "app_name": "cron-app",
            "function_name": "bad_fn",
            "schedule_type": "CRON",
            "schedule_expr": "bad * *",
            "image": "python:3.10-slim",
            "payload_b64": "",
        }).encode("utf-8")
        status, _ = asyncio.run(_asgi_request(app, "POST", "/v1/cron/register", headers=headers, body=bad_payload))
        self.assertEqual(status, 400)

        good_payload = json.dumps({
            "app_name": "cron-app",
            "function_name": "good_fn",
            "schedule_type": "CRON",
            "schedule_expr": "*/5 * * * *",
            "image": "python:3.10-slim",
            "payload_b64": "",
        }).encode("utf-8")
        status, raw = asyncio.run(_asgi_request(app, "POST", "/v1/cron/register", headers=headers, body=good_payload))
        self.assertEqual(status, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["status"], "REGISTERED")

        status, _ = asyncio.run(_asgi_request(app, "DELETE", "/v1/cron/cron-app/good_fn", headers=headers))
        self.assertEqual(status, 200)

    def test_openai_worker_dispatch_streaming_and_lora(self):
        from control_plane.main import app
        from control_plane.state import state, WorkerInfo
        from control_plane.database import Database
        import control_plane.config as cp_config

        def custom_serve(prompt: str, lora_adapter: str = None, lora_path: str = ""):
            return f"REAL:{prompt}|lora={lora_adapter}|path={lora_path}"

        payload_b64 = base64.b64encode(cloudpickle.dumps({
            "func": custom_serve, "args": (), "kwargs": {}, "name": "custom_serve"
        })).decode("utf-8")

        Database.save_registered_llm(
            model_id="test/real-model",
            app_name="llm-app",
            function_name="custom_serve",
            engine="transformers",
            payload_b64=payload_b64,
            gpu=False,
        )
        Database.save_lora_adapter(
            adapter_id="sql-lora",
            base_model="test/real-model",
            app_name="llm-app",
            adapter_path="/models/sql-lora",
        )

        # Register mock worker in state
        wid = "mock-llm-worker"
        fake_ws = MagicMock()

        async def _fake_send_json(msg):
            if msg.get("type") == "RUN_TASK":
                tid = msg["task_id"]
                inv = msg.get("invocation") or {}
                self.assertEqual(inv.get("mode"), "llm")
                ck = inv.get("candidate_kwargs") or {}
                res = custom_serve(
                    prompt=ck.get("prompt", ""),
                    lora_adapter=ck.get("lora_adapter"),
                    lora_path=ck.get("lora_path", ""),
                )
                await state.notify_task_complete(tid, "", result_json=json.dumps({"value": res}))

        fake_ws.send_json = AsyncMock(side_effect=_fake_send_json)
        # Only this test's worker and tasks may be dispatched; earlier tests can leave
        # workers and queued tasks in the shared in-memory state.
        saved_workers = dict(state.workers)
        saved_sockets = dict(state.worker_sockets)
        saved_queue = list(state.pending_queue)
        state.workers.clear()
        state.worker_sockets.clear()
        state.pending_queue.clear()
        state.workers[wid] = WorkerInfo(worker_id=wid, hostname="mac-test", gpus=[], max_containers=4)
        state.worker_sockets[wid] = fake_ws

        try:
            headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}", "Content-Type": "application/json"}
            req_body = json.dumps({
                "model": "test/real-model",
                "messages": [{"role": "user", "content": "SELECT 1"}],
                "lora_adapter": "sql-lora",
                "stream": False,
            }).encode("utf-8")
            status, raw = asyncio.run(_asgi_request(app, "POST", "/v1/chat/completions", headers=headers, body=req_body))
            self.assertEqual(status, 200, raw)
            body = json.loads(raw.decode("utf-8"))
            self.assertEqual(body["choices"][0]["message"]["content"], "REAL:SELECT 1|lora=sql-lora|path=/models/sql-lora")

            # Also verify streaming SSE dispatches worker
            req_stream = json.dumps({
                "model": "test/real-model",
                "messages": [{"role": "user", "content": "Hi"}],
                "stream": True,
            }).encode("utf-8")
            status, raw_sse = asyncio.run(_asgi_stream_request(app, "POST", "/v1/chat/completions", headers=headers, body=req_stream))
            self.assertEqual(status, 200, raw_sse)
            sse_text = raw_sse.decode("utf-8")
            self.assertIn("REAL:Hi", sse_text)
            self.assertIn("data: [DONE]", sse_text)

            # Missing GPU worker capacity for H100 model must return explicit 503 (never fallback/simulate)
            Database.save_registered_llm(
                model_id="gpu-only/H100-model",
                app_name="llm-app",
                function_name="gpu_fn",
                engine="vllm",
                payload_b64=payload_b64,
                gpu="H100",
            )
            req_h100 = json.dumps({
                "model": "gpu-only/H100-model",
                "messages": [{"role": "user", "content": "hello"}],
                "stream": False,
            }).encode("utf-8")
            status, raw_fb = asyncio.run(_asgi_request(app, "POST", "/v1/chat/completions", headers=headers, body=req_h100))
            self.assertEqual(status, 503)
            self.assertIn("H100", raw_fb.decode("utf-8"))
        finally:
            state.workers.clear()
            state.workers.update(saved_workers)
            state.worker_sockets.clear()
            state.worker_sockets.update(saved_sockets)
            state.pending_queue[:] = saved_queue

    def test_sandbox_hardening_and_ttl_reaping(self):
        from agent.worker import FereldWorker
        from control_plane.database import Database
        from control_plane.scheduler import CronScheduler
        from control_plane.main import app
        import control_plane.config as cp_config

        worker = object.__new__(FereldWorker)
        worker.active_sandboxes = {}
        worker.warm_pool = {}
        worker.held_debug_sessions = {}
        worker.docker_client = MagicMock()
        fake_container = MagicMock()
        worker.docker_client.containers.run.return_value = fake_container

        ws = MagicMock()
        ws.send = AsyncMock()

        msg = {
            "request_id": "req-hard",
            "sandbox_id": "sb-hardened01",
            "image": "python:3.10-slim",
            "cpu": 1.0,
            "memory": "512Mi",
            "timeout": 2,
            "allow_network": False,
        }
        asyncio.run(worker._create_sandbox(ws, msg))
        run_kwargs = worker.docker_client.containers.run.call_args.kwargs
        self.assertEqual(run_kwargs["pids_limit"], 512)
        self.assertEqual(run_kwargs["security_opt"], ["no-new-privileges:true"])
        self.assertEqual(run_kwargs["network_mode"], "none")

        # Save an already-expired sandbox in DB and verify reaper + GET lazy check mark it TERMINATED
        sb = Database.save_sandbox("sb-expired01", "test-app", "w-1", "python:3.10-slim", status="RUNNING", timeout=1)
        # Backdate created_at so created_at + timeout < now
        conn = cp_db_conn = __import__("control_plane.database", fromlist=["get_db"]).get_db()
        conn.execute("UPDATE sandboxes SET created_at = ? WHERE sandbox_id = ?", (time.time() - 30, "sb-expired01"))
        conn.commit()
        conn.close()

        sched = CronScheduler()
        asyncio.run(sched._reap_expired_sandboxes(time.time()))
        updated = Database.get_sandbox("sb-expired01")
        self.assertEqual(updated["status"], "TERMINATED")
        self.assertIsNotNone(updated["terminated_at"])

        headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}"}
        status, raw = asyncio.run(_asgi_request(app, "GET", "/v1/sandboxes/sb-expired01", headers=headers))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["sandbox"]["status"], "TERMINATED")

    def test_custom_domain_subpath_acme_and_openssl_cert(self):
        import control_plane.routes.domains as dom_mod
        from control_plane.main import app
        import control_plane.config as cp_config

        cert_dir = Path(self._tmp_dir) / "certs"
        with patch.object(dom_mod, "CERT_BASE_DIR", cert_dir):
            headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}", "Content-Type": "application/json"}
            reg_body = json.dumps({
                "domain": "infer.example.com",
                "app_name": "nonexistent-app",
                "endpoint_name": "infer",
            }).encode("utf-8")
            status, raw = asyncio.run(_asgi_request(app, "POST", "/v1/domains", headers=headers, body=reg_body))
            self.assertEqual(status, 200)
            dom = json.loads(raw.decode("utf-8"))["domain"]
            self.assertEqual(dom["ssl_status"], "SELF_SIGNED" if shutil.which("openssl") else "ERROR")
            if shutil.which("openssl"):
                self.assertTrue(Path(dom["cert_path"]).exists())
                self.assertTrue(dom["cert_fingerprint"])

            # Store custom ACME challenge token and retrieve it
            ch_body = json.dumps({"token": "tok-xyz", "key_authorization": "tok-xyz.custom-jwk-thumbprint"}).encode("utf-8")
            status, _ = asyncio.run(_asgi_request(app, "POST", "/v1/domains/infer.example.com/challenge", headers=headers, body=ch_body))
            self.assertEqual(status, 200)

            status, acme_raw = asyncio.run(_asgi_request(app, "GET", "/.well-known/acme-challenge/tok-xyz"))
            self.assertEqual(status, 200)
            self.assertEqual(acme_raw.decode("utf-8"), "tok-xyz.custom-jwk-thumbprint")
            status, _ = asyncio.run(_asgi_request(app, "GET", "/.well-known/acme-challenge/unknown-token"))
            self.assertEqual(status, 404)

            # Test subpath middleware rewrite on Host header -> hits /web/nonexistent-app/infer/v1/predict -> 404 from web_endpoints
            status, err_raw = asyncio.run(
                _asgi_request(app, "POST", "/v1/predict", headers={"Host": "infer.example.com"})
            )
            self.assertEqual(status, 404)
            self.assertIn("nonexistent-app/infer", err_raw.decode("utf-8"))

            # Test renew endpoint
            status, ren_raw = asyncio.run(_asgi_request(app, "POST", "/v1/domains/infer.example.com/renew", headers=headers))
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(ren_raw.decode("utf-8"))["status"], "RENEWED")

    def test_workflow_recovery_and_ha_auto_failover(self):
        from control_plane.main import app
        from control_plane.database import Database
        import control_plane.config as cp_config

        headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}", "Content-Type": "application/json"}
        Database.save_workflow({"workflow_id": "wf-rec-1", "name": "etl", "app_name": "etl", "status": "FAILED", "created_at": time.time()})
        Database.update_workflow_step("wf-rec-1", "step_a", None, "COMPLETED", 1.0, "{}")
        Database.update_workflow_step("wf-rec-1", "step_b", None, "FAILED", 0.5, "", error="boom")

        status, raw = asyncio.run(_asgi_request(app, "POST", "/v1/workflows/wf-rec-1/recover", headers=headers))
        self.assertEqual(status, 200)
        wf = json.loads(raw.decode("utf-8"))["workflow"]
        self.assertEqual(wf["status"], "RUNNING")
        self.assertEqual(wf["steps_reset"], 1)
        self.assertEqual(wf["steps"][1]["status"], "PENDING")

        # HA status must require auth
        status, _ = asyncio.run(_asgi_request(app, "GET", "/v1/cluster/ha/status"))
        self.assertEqual(status, 401)

        # Leadership comes from the scheduler lease, never from registry labels: a stale node is marked
        # inactive and a fresh follower is not "promoted" unless it actually holds the lease.
        from control_plane.ha_coordinator import HACoordinator
        Database.register_ha_node("cp-old-leader", "127.0.0.1", 8080, role="LEADER")
        Database.register_ha_node("cp-healthy-follower", "127.0.0.1", 8081, role="FOLLOWER")
        conn = __import__("control_plane.database", fromlist=["get_db"]).get_db()
        conn.execute("UPDATE ha_cluster_nodes SET last_heartbeat = ? WHERE node_id = ?", (time.time() - 60, "cp-old-leader"))
        conn.commit()
        conn.close()

        status, ha_raw = asyncio.run(_asgi_request(app, "GET", "/v1/cluster/ha/status", headers=headers))
        self.assertEqual(status, 200)
        ha_data = json.loads(ha_raw.decode("utf-8"))
        by_id = {n["node_id"]: n for n in ha_data["nodes"]}
        self.assertEqual(by_id["cp-old-leader"]["is_active"], 0)
        self.assertEqual(by_id["cp-old-leader"]["role"], "FOLLOWER")
        lease = HACoordinator.get_lease_status("scheduler_leader")
        holder = lease["holder_id"] if lease and lease["is_active"] and lease["holder_id"] else None
        if holder != "cp-healthy-follower":
            self.assertEqual(by_id["cp-healthy-follower"]["role"], "FOLLOWER")
        self.assertEqual((ha_data["leader"] or {}).get("node_id"), holder)

    def test_debug_context_and_artifacts_security(self):
        from control_plane.main import app
        from control_plane.state import state, TaskRecord
        import control_plane.config as cp_config

        tid = "dbg-task-0001"
        dbg_ctx = {
            "exception_type": "ZeroDivisionError",
            "exception_message": "division by zero",
            "frames": [{"filename": "fn.py", "function": "compute", "lineno": 12, "locals": {"x": "42", "y": "0"}}],
        }
        task = TaskRecord(
            task_id=tid,
            app_name="dbg-app",
            function_name="compute",
            image="python:3.10-slim",
            status="FAILED",
            error="ZeroDivisionError: division by zero",
            debug_context=dbg_ctx,
        )
        state.tasks[tid] = task
        headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}", "Content-Type": "application/json"}

        status, raw = asyncio.run(_asgi_request(app, "GET", f"/v1/tasks/{tid}/debug", headers=headers))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["debug_context"]["frames"][0]["locals"]["x"], "42")

        status, eval_raw = asyncio.run(_asgi_request(
            app, "POST", f"/v1/tasks/{tid}/debug/eval", headers=headers, body=json.dumps({"expression": "x"}).encode("utf-8")
        ))
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(eval_raw.decode("utf-8"))["result"], "42")

        # Artifacts require auth and block traversal
        status, _ = asyncio.run(_asgi_request(app, "GET", "/v1/artifacts"))
        self.assertEqual(status, 401)
        status, _ = asyncio.run(_asgi_request(app, "GET", "/v1/artifacts/blobs/not-a-valid-sha/check", headers=headers))
        self.assertEqual(status, 400)

    def _storage_env(self):
        import control_plane.config as cp_config
        import control_plane.volume_access as volume_access
        import control_plane.routes.artifacts as artifacts_route

        vol_root = Path(self._tmp_dir) / "volumes"
        blob_root = Path(self._tmp_dir) / "blobs"
        vol_root.mkdir()
        blob_root.mkdir()
        self.addCleanup(patch.object(volume_access, "VOLUMES_DIR", vol_root).stop)
        patch.object(volume_access, "VOLUMES_DIR", vol_root).start()
        self.addCleanup(patch.object(artifacts_route, "BLOBS_DIR", str(blob_root)).stop)
        patch.object(artifacts_route, "BLOBS_DIR", str(blob_root)).start()
        headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}"}
        return vol_root, blob_root, headers

    def test_volume_upload_interrupted_mid_replacement_keeps_old_file(self):
        from control_plane.main import app

        vol_root, _, headers = self._storage_env()
        status, _ = asyncio.run(_asgi_request(app, "POST", "/v1/volumes/qsto-v/upload?path=w.bin", headers=headers, body=b"A" * 4096))
        self.assertEqual(status, 200)

        async def interrupted_upload():
            messages = [
                {"type": "http.request", "body": b"B" * 1024, "more_body": True},
                {"type": "http.request", "body": b"B" * 1024, "more_body": True},
                {"type": "http.disconnect"},
            ]
            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
                "path": "/v1/volumes/qsto-v/upload", "raw_path": b"/v1/volumes/qsto-v/upload", "query_string": b"path=w.bin",
                "headers": [(b"host", b"localhost"), (b"authorization", headers["Authorization"].encode())],
                "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080),
            }
            sent = []

            async def receive():
                return messages.pop(0) if messages else {"type": "http.disconnect"}

            async def send(msg):
                sent.append(msg)

            await app(scope, receive, send)
            return next(m for m in sent if m["type"] == "http.response.start")["status"]

        self.assertEqual(asyncio.run(interrupted_upload()), 400)  # client disconnect, not a server fault
        self.assertEqual((vol_root / "qsto-v" / "w.bin").read_bytes(), b"A" * 4096)
        self.assertEqual(os.listdir(vol_root / "qsto-v"), ["w.bin"])

        # A killed writer's temporary is never listed and never replaces the file.
        (vol_root / "qsto-v" / ".w.bin.dead.fereld-partial").write_bytes(b"B" * 10)
        status, raw = asyncio.run(_asgi_request(app, "GET", "/v1/volumes/qsto-v/ls", headers=headers))
        self.assertEqual([f["name"] for f in json.loads(raw)["files"]], ["w.bin"])
        status, raw = asyncio.run(_asgi_stream_request(app, "GET", "/v1/volumes/qsto-v/download?path=w.bin", headers=headers))
        self.assertEqual((status, raw), (200, b"A" * 4096))

    def test_volume_download_streams_one_version_during_replacement(self):
        from control_plane.main import app
        from control_plane.routes.volumes import download_volume_file

        vol_root, _, headers = self._storage_env()
        old, new = b"A" * (3 * 1024 * 1024), b"B" * 1000
        asyncio.run(_asgi_request(app, "POST", "/v1/volumes/qsto-v/upload?path=w.bin", headers=headers, body=old))

        async def download_while_replaced():
            response = await download_volume_file("qsto-v", path="w.bin", auth={"org_id": "default-org", "is_root_admin": True})
            status, _ = await _asgi_request(app, "POST", "/v1/volumes/qsto-v/upload?path=w.bin", headers=headers, body=new)
            self.assertEqual(status, 200)
            body = b"".join([chunk async for chunk in response.body_iterator])
            return response.headers["content-length"], body

        length, body = asyncio.run(download_while_replaced())
        self.assertEqual((length, body), (str(len(old)), old))
        self.assertEqual((vol_root / "qsto-v" / "w.bin").read_bytes(), new)

    def test_artifact_versions_are_immutable_under_concurrent_writers(self):
        from concurrent.futures import ThreadPoolExecutor
        from control_plane.database import Database
        from control_plane.main import app
        import hashlib

        _, _, headers = self._storage_env()
        manifests = []
        for i in range(2):
            data = f"weights-{i}".encode()
            sha = hashlib.sha256(data).hexdigest()
            status, _ = asyncio.run(_asgi_request(app, "POST", f"/v1/artifacts/blobs/{sha}", headers=headers, body=data))
            self.assertEqual(status, 200)
            manifests.append({"w.bin": {"sha256": sha, "size_bytes": len(data)}})

        def register(manifest):
            body = json.dumps({"name": "qsto-model", "version": "v1", "manifest": manifest, "total_bytes": 9}).encode()
            return asyncio.run(_asgi_request(
                app, "POST", "/v1/artifacts/register", headers={**headers, "Content-Type": "application/json"}, body=body))

        self.assertEqual(register(manifests[0])[0], 200)
        status, raw = register(manifests[0])
        self.assertEqual((status, json.loads(raw)["status"]), (200, "UNCHANGED"))
        self.assertEqual(register(manifests[1])[0], 409)
        status, raw = asyncio.run(_asgi_request(app, "GET", "/v1/artifacts/qsto-model/v1", headers=headers))
        self.assertEqual(json.loads(raw)["manifest"], manifests[0])

        with ThreadPoolExecutor(8) as pool:
            outcomes = list(pool.map(
                lambda i: Database.save_artifact("qsto-race", "v1", {"writer": i}, i, org_id="default-org"), range(8)))
        self.assertEqual(outcomes.count("created"), 1)
        self.assertEqual(outcomes.count("conflict"), 7)
        winner = outcomes.index("created")
        self.assertEqual(Database.get_artifact("qsto-race", "v1", org_id="default-org")["manifest"], {"writer": winner})

    def test_artifact_blob_download_never_completes_with_corrupt_bytes(self):
        from control_plane.main import app
        import hashlib

        _, blob_root, headers = self._storage_env()
        data = os.urandom(3 * 1024 * 1024 + 17)
        sha = hashlib.sha256(data).hexdigest()
        status, _ = asyncio.run(_asgi_request(app, "POST", f"/v1/artifacts/blobs/{sha}", headers=headers, body=data))
        self.assertEqual(status, 200)
        status, raw = asyncio.run(_asgi_stream_request(app, "GET", f"/v1/artifacts/blobs/{sha}", headers=headers))
        self.assertEqual((status, raw), (200, data))

        corrupt = bytearray(data)
        corrupt[-5] ^= 0xFF
        (blob_root / sha).write_bytes(bytes(corrupt))
        with self.assertRaises(RuntimeError):
            asyncio.run(_asgi_stream_request(app, "GET", f"/v1/artifacts/blobs/{sha}", headers=headers))

        (blob_root / sha).write_bytes(data[:-1])
        status, _ = asyncio.run(_asgi_stream_request(app, "GET", f"/v1/artifacts/blobs/{sha}", headers=headers))
        self.assertEqual(status, 500)
        status, raw = asyncio.run(_asgi_request(app, "GET", f"/v1/artifacts/blobs/{sha}/check", headers=headers))
        self.assertFalse(json.loads(raw)["exists"])

        # Re-uploading the correct bytes repairs the stored copy instead of deduplicating against it.
        status, raw = asyncio.run(_asgi_request(app, "POST", f"/v1/artifacts/blobs/{sha}", headers=headers, body=data))
        self.assertEqual((status, json.loads(raw)["status"]), (200, "UPLOADED"))
        status, raw = asyncio.run(_asgi_stream_request(app, "GET", f"/v1/artifacts/blobs/{sha}", headers=headers))
        self.assertEqual((status, raw), (200, data))

    def test_k8s_operator_yaml_and_dashboard_live_ws(self):
        from deploy.k8s.operator import FereldK8sOperator
        from control_plane.main import app

        op = FereldK8sOperator(namespace="fereld-test")
        op.reconcile_function({"appName": "demo", "functionName": "fn", "image": "python:3.10-slim", "gpu": False})
        op.reconcile_service("demo", "fn")
        op.reconcile_hpa("demo", "fn", min_replicas=2, max_replicas=8)
        rendered = op.to_yaml()
        docs = list(yaml.safe_load_all(rendered))
        self.assertEqual([d["kind"] for d in docs], ["Pod", "Service", "HorizontalPodAutoscaler"])
        if shutil.which("kubectl"):
            res = op.apply_with_kubectl(dry_run=True)
            self.assertIn("returncode", res)

        status, html_raw = asyncio.run(_asgi_request(app, "GET", "/dashboard"))
        self.assertEqual(status, 200)
        html = html_raw.decode("utf-8")
        self.assertIn("/ws/shell", html)
        self.assertIn("'fereld.auth.' + token", html)
        self.assertNotIn("Simulate interactive shell output", html)
        import control_plane.config as cp_config
        if cp_config.ADMIN_API_KEY:
            self.assertNotIn(cp_config.ADMIN_API_KEY, html)


if __name__ == "__main__":
    unittest.main()

