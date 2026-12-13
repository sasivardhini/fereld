"""Durable single-control-plane scheduler and worker ownership regression tests."""
import asyncio
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch, AsyncMock

from control_plane import config
from control_plane.database import Database, init_db
from control_plane.state import SystemState, TaskRecord, WorkerInfo


class DurableTaskRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        p = patch.object(config, "DB_PATH", Path(tmp.name) / "tasks.db")
        p.start()
        self.addCleanup(p.stop)
        init_db()

    def task(self, task_id, **kwargs):
        return TaskRecord(task_id=task_id, app_name="app", function_name="fn", image="python:3.10-slim", payload_b64="opaque", **kwargs)

    def test_full_queue_recovery_preserves_placement_and_isolation(self):
        # More tasks than the dashboard history limit, including old tasks
        # that are still pending. They must all be recoverable.
        for i in range(270):
            t = self.task(f"task-{i}", org_id="tenant", region="gpu-east", sandbox="microvm", created_at=float(i))
            Database.save_task(t.model_dump())
        Database.prepare_startup_recovery()
        restored = SystemState()
        self.assertEqual(len(restored.pending_queue), 270)
        self.assertEqual(restored.pending_queue[0], "task-0")
        self.assertEqual(restored.tasks["task-0"].region, "gpu-east")
        self.assertEqual(restored.tasks["task-0"].sandbox, "microvm")
        self.assertEqual(restored.tasks["task-0"].org_id, "tenant")

    def test_running_websocket_is_not_replayed_after_restart(self):
        t = self.task("socket", status="RUNNING", worker_id="old", invocation={"mode": "asgi_ws"})
        Database.save_task(t.model_dump())
        result = Database.prepare_startup_recovery()
        self.assertEqual(result["failed"], 1)
        restored = SystemState()
        self.assertEqual(restored.tasks["socket"].status, "FAILED")
        self.assertNotIn("socket", restored.pending_queue)

    def test_tenant_concurrency_is_independent(self):
        s = SystemState()
        s.tasks["a"] = self.task("a", org_id="a", status="RUNNING")
        s.tasks["b"] = self.task("b", org_id="b", status="RUNNING")
        self.assertEqual(s.get_active_function_count("app", "fn", "a"), 1)
        self.assertEqual(s.get_active_function_count("app", "fn", "b"), 1)
        self.assertEqual(s.get_active_function_count("app", "fn", "c"), 0)

    def test_stale_worker_and_duplicate_terminal_messages_ignored(self):
        s = SystemState()
        t = self.task("job", worker_id="new", status="RUNNING")
        s.tasks[t.task_id] = t
        s.workers["new"] = WorkerInfo(worker_id="new", hostname="new", active_tasks=1)
        async def scenario():
            await s.notify_task_complete("job", "wrong", source_worker="old")
            await s.notify_task_failed("job", "wrong", source_worker="old")
            self.assertEqual(t.status, "RUNNING")
            self.assertEqual(s.workers["new"].active_tasks, 1)
            await s.notify_task_complete("job", "correct", source_worker="new")
            await s.notify_task_failed("job", "duplicate", source_worker="new")
            await s.notify_task_complete("job", "duplicate", source_worker="new")
            self.assertEqual(t.status, "COMPLETED")
            self.assertEqual(t.result_b64, "correct")
            self.assertEqual(s.workers["new"].active_tasks, 0)
            self.assertEqual(s.workers["new"].total_tasks_completed, 1)
        asyncio.run(scenario())

    def test_queued_dispatch_keeps_org_and_region(self):
        s = SystemState()
        t = self.task("job", org_id="tenant", region="east", sandbox="microvm")
        s.tasks[t.task_id] = t
        s.pending_queue.append(t.task_id)
        s.workers["west"] = WorkerInfo(worker_id="west", hostname="west", region="west")
        s.workers["east"] = WorkerInfo(worker_id="east", hostname="east", region="east")
        s.worker_sockets["west"] = AsyncMock()
        s.worker_sockets["east"] = AsyncMock()
        asyncio.run(s.dispatch_next_pending())
        s.worker_sockets["west"].send_json.assert_not_called()
        msg = s.worker_sockets["east"].send_json.call_args.args[0]
        self.assertEqual(msg["org_id"], "tenant")
        self.assertEqual(msg["sandbox"], "microvm")
        self.assertEqual(t.worker_id, "east")


if __name__ == "__main__":
    unittest.main()
