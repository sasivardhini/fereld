"""Regression tests for control-plane correctness fixes."""
import asyncio
import base64
import json
import unittest

from tests._isolated_db import IsolatedDatabaseTestCase

from control_plane.durable_scheduler import _gpu_matches, _parse_gpu_requirement
from control_plane.gpu_manager import GPUInventoryManager


class GpuAnyMatchesEveryModelTests(IsolatedDatabaseTestCase):
    def test_any_parses_without_model_filter(self):
        for spec in ("any", "ANY", " Any ", "any:2", "2xany"):
            count, model = _parse_gpu_requirement(spec)
            self.assertIsNone(model, spec)
            self.assertGreaterEqual(count, 1, spec)
        self.assertEqual(_parse_gpu_requirement("any:2"), (2, None))
        self.assertEqual(_parse_gpu_requirement("A100"), (1, "a100"))

    def test_any_matches_worker_gpus_of_any_model(self):
        gpus = [{"name": "NVIDIA A100"}, {"name": "Tesla T4"}]
        self.assertTrue(_gpu_matches(gpus, "any"))
        self.assertTrue(_gpu_matches(gpus, "Any:2"))
        self.assertFalse(_gpu_matches(gpus, "any:3"))
        self.assertFalse(_gpu_matches([], "any"))

    def test_any_reserves_device_of_any_model(self):
        GPUInventoryManager.register_worker_gpus("w-any", [{"uuid": "GPU-1", "name": "NVIDIA L4", "vram_total_mb": 24000}])
        self.assertEqual(GPUInventoryManager.reserve_worker_gpus("w-any", "t-any", "any"), ["GPU-1"])


class AsgiSetupFailureSurfacesTests(unittest.TestCase):
    def _runner_namespace(self):
        from agent.worker import RUNNER_SCRIPT

        ns = {"__name__": "fereld_runner_under_test"}
        exec(compile(RUNNER_SCRIPT, "<runner>", "exec"), ns)
        return ns

    def test_failing_asgi_setup_raises_its_own_error(self):
        import asyncio

        ns = self._runner_namespace()

        def make_app():
            raise RuntimeError("model weights missing")

        with self.assertRaisesRegex(RuntimeError, "model weights missing"):
            ns["_resolve_asgi_app"](make_app)
        with self.assertRaisesRegex(RuntimeError, "model weights missing"):
            asyncio.run(ns["run_asgi_request"](make_app, {"method": "GET", "path": "/"}))

    def test_working_asgi_factory_still_resolves(self):
        import asyncio

        ns = self._runner_namespace()

        def make_app():
            async def app(scope, receive, send):
                await send({"type": "http.response.start", "status": 201, "headers": []})
                await send({"type": "http.response.body", "body": b"ok"})
            return app

        out = asyncio.run(ns["run_asgi_request"](make_app, {"method": "GET", "path": "/"}))
        self.assertEqual(out["status_code"], 201)
        self.assertEqual(out["body"], b"ok")


class MigrationRollbackOrderTests(IsolatedDatabaseTestCase):
    def test_only_newest_applied_migration_can_be_rolled_back(self):
        from control_plane.migrations import get_schema_status, rollback_migration, run_migrations

        latest = get_schema_status()["latest_version"]
        with self.assertRaisesRegex(ValueError, "newest"):
            rollback_migration(latest - 1)
        self.assertEqual(get_schema_status()["current_version"], latest)
        self.assertEqual(get_schema_status()["pending"], [])

        self.assertTrue(rollback_migration(latest))
        self.assertEqual(get_schema_status()["current_version"], latest - 1)
        self.assertTrue(rollback_migration(latest - 1))
        self.assertEqual(len(run_migrations()["applied"]), 2)
        self.assertEqual(get_schema_status()["current_version"], latest)

    def test_schema_written_by_newer_release_is_not_reported_compatible(self):
        import time
        from control_plane.db_backend import db_transaction
        from control_plane.migrations import get_schema_status

        self.assertTrue(get_schema_status()["compatible"])
        future = get_schema_status()["latest_version"] + 1
        with db_transaction() as (conn, cur):
            cur.execute(
                "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
                (future, "future_release", "0", time.time()),
            )
        status = get_schema_status()
        self.assertEqual(status["unknown"], [future])
        self.assertFalse(status["compatible"])

    def test_migration_17_adds_web_endpoint_columns_and_rolls_back(self):
        from control_plane.db_backend import get_db
        from control_plane.migrations import rollback_migration, run_migrations

        def cols():
            conn = get_db()
            try:
                return {r["name"] for r in conn.execute("PRAGMA table_info(web_endpoints)").fetchall()}
            finally:
                conn.close()

        self.assertTrue({"gpu_spec", "secrets_json"} <= cols())
        self.assertTrue(rollback_migration(18))
        self.assertTrue(rollback_migration(17))
        self.assertFalse({"gpu_spec", "secrets_json"} & cols())
        self.assertEqual(run_migrations()["applied"], ["0017_web_endpoint_gpu_spec_and_secrets", "0018_cron_job_gpu_spec"])
        self.assertTrue({"gpu_spec", "secrets_json"} <= cols())


class _WebEndpointTestBase(IsolatedDatabaseTestCase):
    """Drives the real FastAPI app with one fake worker whose socket records RUN_TASK messages."""

    def setUp(self):
        super().setUp()
        from control_plane import config as cp_config
        from control_plane.main import app
        from control_plane.state import state

        self.app = app
        self.state = state
        self._clear_state()
        self.headers = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}", "Content-Type": "application/json"}
        self.sent = []
        self.on_run = None

        test = self

        class _FakeWorkerSocket:
            async def send_json(self, msg):
                test.sent.append(msg)
                if msg.get("type") == "RUN_TASK" and test.on_run:
                    await test.on_run(msg)

        from control_plane.state import WorkerInfo

        self.worker = WorkerInfo(worker_id="w-web", hostname="h", gpus=[{"name": "NVIDIA A100", "uuid": "GPU-a100"}], max_containers=2)
        state.workers["w-web"] = self.worker
        state.worker_sockets["w-web"] = _FakeWorkerSocket()
        GPUInventoryManager.register_worker_gpus("w-web", [{"uuid": "GPU-a100", "name": "NVIDIA A100", "vram_total_mb": 40000}])

    def tearDown(self):
        self._clear_state()
        super().tearDown()

    def _clear_state(self):
        for attr in ("workers", "worker_sockets", "tasks", "web_endpoints", "task_wait_events", "task_yield_queues", "asgi_ws_out_queues"):
            getattr(self.state, attr).clear()
        self.state.pending_queue.clear()

    def _request(self, method, path, body=None, headers=None):
        from tests.test_security_and_worker import _asgi_request

        raw = json.dumps(body).encode("utf-8") if body is not None else b""
        return asyncio.run(_asgi_request(self.app, method, path, headers=headers or self.headers, body=raw))

    def _register(self, **overrides):
        body = {
            "app_name": "web-app",
            "function_name": "fn",
            "method": "POST",
            "image": "python:3.10-slim",
            "payload_b64": base64.b64encode(b"opaque").decode("ascii"),
        }
        body.update(overrides)
        st, raw = self._request("POST", "/v1/web/register", body)
        self.assertEqual(st, 200, raw)

    def _run_tasks(self):
        return [m for m in self.sent if m.get("type") == "RUN_TASK"]


class WebEndpointGpuTypeTests(_WebEndpointTestBase):
    def test_gpu_model_string_is_kept_persisted_and_forwarded(self):
        from control_plane.database import Database

        async def complete(msg):
            await self.state.notify_task_complete(msg["task_id"], "", result_json=json.dumps({"value": {"ok": True}}))

        self.on_run = complete
        self._register(gpu="A100")
        self.assertEqual(self.state.web_endpoints["web-app/fn"].gpu, "A100")
        saved = [ep for ep in Database.load_endpoints() if ep["function_name"] == "fn"]
        self.assertEqual(saved[0]["gpu"], "A100")

        st, raw = self._request("POST", "/web/web-app/fn", {"x": 1}, headers={"Content-Type": "application/json"})
        self.assertEqual(st, 200, raw)
        run = self._run_tasks()[0]
        self.assertEqual(run["gpu"], "A100")
        self.assertEqual(run["allocated_gpu_uuids"], ["GPU-a100"])

    def test_boolean_gpu_still_round_trips(self):
        from control_plane.database import Database

        self._register(gpu=True)
        saved = [ep for ep in Database.load_endpoints() if ep["function_name"] == "fn"]
        self.assertIs(saved[0]["gpu"], True)


class WebEndpointSecretsTests(_WebEndpointTestBase):
    def test_named_and_inline_secrets_reach_the_execution(self):
        from control_plane.database import Database
        from control_plane.db_backend import get_db

        Database.save_secret("hf-token", {"HF_TOKEN": "hf-123"}, org_id="default-org")

        async def complete(msg):
            await self.state.notify_task_complete(msg["task_id"], "", result_json=json.dumps({"value": {"ok": True}}))

        self.on_run = complete
        self._register(secrets=[{"name": "hf-token", "env_vars": {}}, {"name": None, "env_vars": {"MODE": "prod"}}])

        st, raw = self._request("POST", "/web/web-app/fn", {"x": 1}, headers={"Content-Type": "application/json"})
        self.assertEqual(st, 200, raw)
        run = self._run_tasks()[0]
        self.assertEqual(run["env"].get("HF_TOKEN"), "hf-123")
        self.assertEqual(run["env"].get("MODE"), "prod")

        # Persisted (encrypted at rest) and restored after a reload.
        conn = get_db()
        try:
            raw_col = conn.execute("SELECT secrets_json FROM web_endpoints").fetchone()["secrets_json"]
        finally:
            conn.close()
        self.assertTrue(raw_col.startswith("enc_v1:"))
        self.assertNotIn("prod", raw_col)
        saved = [ep for ep in Database.load_endpoints() if ep["function_name"] == "fn"]
        self.assertEqual(saved[0]["secrets"][0]["name"], "hf-token")

        # Listing endpoints does not echo inline secret values.
        st, raw = self._request("GET", "/v1/web/list")
        self.assertEqual(st, 200)
        self.assertNotIn("prod", raw.decode("utf-8"))

    def test_sdk_registration_sends_function_secrets(self):
        import importlib
        import sys
        from pathlib import Path
        from unittest.mock import patch

        # Import this checkout's SDK even if another checkout is installed in the venv.
        saved = {k: v for k, v in sys.modules.items() if k == "fereld" or k.startswith("fereld.")}
        for k in saved:
            del sys.modules[k]
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "sdk"))
        try:
            fereld = importlib.import_module("fereld")
            from fereld.secret import Secret

            app = fereld.App("sdk-web-secrets")
            with patch("urllib.request.urlopen", side_effect=OSError("not sending")):
                @app.web_endpoint(method="POST", secrets=[Secret.from_name("hf-token")])
                def handler(x: int = 0):
                    return x

            self.assertEqual(app.registered_endpoints["handler"]["secrets"], [{"name": "hf-token", "env_vars": {}}])
        finally:
            sys.path.pop(0)
            for k in [k for k in sys.modules if k == "fereld" or k.startswith("fereld.")]:
                del sys.modules[k]
            sys.modules.update(saved)

class WebEndpointTimeoutTests(_WebEndpointTestBase):
    def _gpu_owner(self):
        return {d["device_uuid"]: d["allocated_task_id"] for d in GPUInventoryManager.list_devices("w-web")}["GPU-a100"]

    def test_timed_out_request_frees_worker_slot_and_gpu(self):
        from control_plane.database import Database

        self._register(gpu="A100", timeout=1)  # the fake worker never answers
        st, raw = self._request("POST", "/web/web-app/fn", {"x": 1}, headers={"Content-Type": "application/json"})
        self.assertEqual(st, 504, raw)

        task_id = self._run_tasks()[0]["task_id"]
        self.assertEqual(self.worker.active_tasks, 0)
        self.assertIsNone(self._gpu_owner())
        self.assertEqual(self.state.tasks[task_id].status, "FAILED")
        self.assertIn(task_id, {t["task_id"]: t for t in Database.get_all_tasks(limit=50) if t["status"] == "FAILED"})
        self.assertIn({"type": "CANCEL_TASK", "task_id": task_id}, self.sent)

        # A late completion from the worker must not double-free the slot.
        asyncio.run(self.state.notify_task_complete(task_id, "", result_json="{}", worker_id="w-web"))
        self.assertEqual(self.worker.active_tasks, 0)

    def _stream_call(self):
        """POSTs to the streaming endpoint with a client that stays connected; returns sent messages."""
        sent = []

        async def call():
            got_body = False

            async def receive():
                nonlocal got_body
                if not got_body:
                    got_body = True
                    return {"type": "http.request", "body": b"{}", "more_body": False}
                await asyncio.Event().wait()

            async def send(msg):
                sent.append(msg)

            scope = {
                "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST",
                "scheme": "http", "path": "/web/web-app/fn", "raw_path": b"/web/web-app/fn", "query_string": b"",
                "headers": [(b"host", b"localhost"), (b"content-type", b"application/json")],
                "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8080),
            }
            await asyncio.wait_for(self.app(scope, receive, send), timeout=5)

        asyncio.run(call())
        return sent

    def test_timed_out_stream_frees_worker_slot_and_gpu(self):
        self._register(gpu="A100", timeout=1, stream=True)
        sent = self._stream_call()
        self.assertEqual(sent[0]["status"], 200)
        task_id = self._run_tasks()[0]["task_id"]
        self.assertEqual(self.state.tasks[task_id].status, "FAILED")
        self.assertEqual(self.worker.active_tasks, 0)
        self.assertIsNone(self._gpu_owner())

    def test_completed_stream_keeps_its_result(self):
        async def stream_and_complete(msg):
            async def later():
                await asyncio.sleep(0.05)
                await self.state.broadcast_yield(msg["task_id"], "", data_json=json.dumps({"tok": 1}))
                await self.state.notify_task_complete(msg["task_id"], "", result_json="{}", worker_id="w-web")
            asyncio.get_running_loop().create_task(later())

        self.on_run = stream_and_complete
        self._register(stream=True, timeout=3)
        sent = self._stream_call()
        body = b"".join(m.get("body", b"") for m in sent if m["type"] == "http.response.body")
        self.assertIn(b'"tok": 1', body)
        self.assertIn(b"[DONE]", body)
        task_id = self._run_tasks()[0]["task_id"]
        self.assertEqual(self.state.tasks[task_id].status, "COMPLETED")
        self.assertEqual(self.worker.active_tasks, 0)

class RestartRecoveryOfWebRequestsTests(IsolatedDatabaseTestCase):
    def _task(self, task_id, mode, status="RUNNING"):
        from control_plane.state import TaskRecord

        return TaskRecord(
            task_id=task_id, app_name="app", function_name="fn", image="python:3.10-slim",
            payload_b64="opaque", status=status, worker_id="old-worker", lease_owner="old-worker",
            fencing_token=1, invocation={"mode": mode}, gpu="A100",
        )

    def test_in_flight_web_requests_fail_and_free_gpus_instead_of_rerunning(self):
        from control_plane.database import Database
        from control_plane.state import SystemState

        GPUInventoryManager.register_worker_gpus("old-worker", [
            {"uuid": f"GPU-{i}", "name": "NVIDIA A100", "vram_total_mb": 40000} for i in range(4)
        ])
        for i, (tid, mode, status) in enumerate([
            ("web-1", "web", "RUNNING"),
            ("asgi-1", "asgi_http", "RUNNING"),
            ("web-requeued", "web", "QUEUED"),
            ("batch-1", None, "RUNNING"),
        ]):
            Database.save_task(self._task(tid, mode, status).model_dump())
            GPUInventoryManager.reserve_worker_gpus("old-worker", tid, "A100")

        result = Database.prepare_startup_recovery()
        restored = SystemState()

        for tid in ("web-1", "asgi-1", "web-requeued"):
            self.assertEqual(restored.tasks[tid].status, "FAILED", tid)
            self.assertIn("in flight", restored.tasks[tid].error)
            self.assertNotIn(tid, restored.pending_queue)
        # Ordinary tasks keep their bounded recovery.
        self.assertEqual(restored.tasks["batch-1"].status, "QUEUED")
        self.assertEqual(result["failed"], 3)

        owners = {d["device_uuid"]: d["allocated_task_id"] for d in GPUInventoryManager.list_devices("old-worker")}
        self.assertNotIn("web-1", owners.values())
        self.assertNotIn("asgi-1", owners.values())
        self.assertNotIn("web-requeued", owners.values())


class SwallowedErrorsAreLoggedTests(IsolatedDatabaseTestCase):
    def test_failed_dispatch_send_is_logged(self):
        from control_plane.state import state

        class _BrokenSocket:
            async def send_json(self, msg):
                raise ConnectionError("socket gone")

        state.worker_sockets["w-broken"] = _BrokenSocket()
        try:
            with self.assertLogs("fereld.state", level="WARNING") as logs:
                ok = asyncio.run(state.send_to_worker("w-broken", {"type": "CANCEL_TASK", "task_id": "t"}))
        finally:
            state.worker_sockets.pop("w-broken", None)
        self.assertFalse(ok)
        self.assertIn("CANCEL_TASK", logs.output[0])

    def test_failed_telemetry_persistence_is_logged(self):
        from unittest.mock import patch

        from control_plane.database import Database

        with patch("control_plane.database.get_db") as get_db:
            get_db.return_value.cursor.return_value.execute.side_effect = RuntimeError("disk full")
            with self.assertLogs("fereld.database", level="WARNING"):
                Database.record_compute_telemetry({"task_id": "t-telemetry", "started_at": 1.0, "completed_at": 2.0})


if __name__ == "__main__":
    unittest.main()
