"""GPU reservation for tasks sent outside the durable queue: web endpoints, the OpenAI gateway and cron.

NVIDIA workers refuse a GPU task that arrives without scheduler-reserved device UUIDs, so every
direct dispatch path must reserve devices, send them, and free them when the task ends or the
worker is lost.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock

from tests._isolated_db import IsolatedDatabaseTestCase

from control_plane.gpu_manager import GPUInventoryManager
from control_plane.scheduler import scheduler
from control_plane.state import WorkerInfo, state

NVIDIA = [
    {"uuid": "GPU-aaaa", "name": "NVIDIA RTX 4090", "vram_total_mb": 24576},
    {"uuid": "GPU-bbbb", "name": "NVIDIA RTX 4090", "vram_total_mb": 24576},
]


def _allocations():
    return {d["device_uuid"]: d["allocated_task_id"] for d in GPUInventoryManager.list_devices()}


class GpuDirectDispatchTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        self._saved = (dict(state.workers), dict(state.worker_sockets), list(state.pending_queue), dict(state.tasks))
        state.workers.clear()
        state.worker_sockets.clear()
        state.pending_queue.clear()
        state.tasks.clear()

    def tearDown(self):
        workers, sockets, queue, tasks = self._saved
        state.workers.clear()
        state.workers.update(workers)
        state.worker_sockets.clear()
        state.worker_sockets.update(sockets)
        state.pending_queue[:] = queue
        state.tasks.clear()
        state.tasks.update(tasks)
        super().tearDown()

    def _add_worker(self, wid, gpus):
        state.workers[wid] = WorkerInfo(worker_id=wid, hostname=wid, gpus=gpus, max_containers=8)
        GPUInventoryManager.register_worker_gpus(wid, gpus)

    def test_reserves_distinct_devices_then_moves_to_a_worker_with_free_devices(self):
        self._add_worker("w1", NVIDIA)
        w_a, ids_a = state.find_worker_and_reserve_gpus(True, "t-a")
        w_b, ids_b = state.find_worker_and_reserve_gpus(True, "t-b")
        self.assertEqual((w_a.worker_id, w_b.worker_id), ("w1", "w1"))
        self.assertEqual(len(ids_a), 1)
        self.assertNotEqual(ids_a, ids_b)

        w_c, ids_c = state.find_worker_and_reserve_gpus(True, "t-c")
        self.assertIsNone(w_c, "all devices reserved: must not oversubscribe")
        self.assertEqual(ids_c, [])

        self._add_worker("w2", [{"uuid": "GPU-cccc", "name": "NVIDIA A100", "vram_total_mb": 40960}])
        w_d, ids_d = state.find_worker_and_reserve_gpus("A100", "t-d")
        self.assertEqual((w_d.worker_id, ids_d), ("w2", ["GPU-cccc"]))

    def test_model_and_count_requirements(self):
        self._add_worker("w1", NVIDIA)
        self.assertEqual(state.find_worker_and_reserve_gpus("H100", "t-x"), (None, []))
        w, ids = state.find_worker_and_reserve_gpus("RTX 4090:2", "t-y")
        self.assertEqual(sorted(ids), ["GPU-aaaa", "GPU-bbbb"])
        w_cpu, ids_cpu = state.find_worker_and_reserve_gpus(False, "t-z")
        self.assertEqual((w_cpu.worker_id, ids_cpu), ("w1", []))

    def test_cron_dispatch_sends_reserved_uuids_and_completion_frees_them(self):
        self._add_worker("w1", NVIDIA)
        sent = []
        ws = MagicMock()
        ws.send_json = AsyncMock(side_effect=lambda m: sent.append(m))
        state.worker_sockets["w1"] = ws

        job = {
            "job_key": "app.nightly", "app_name": "app", "function_name": "nightly",
            "schedule_type": "PERIOD", "schedule_expr": "3600", "image": "python:3.10-slim",
            "gpu": True, "payload_b64": "eA==", "org_id": "org-1", "next_run_at": 1.0,
        }
        # Cron runs are claimed against the stored job, so dispatch a job loaded from the database.
        from control_plane.database import Database
        Database.save_cron_job(job)
        job = Database.load_cron_jobs(org_id="org-1")[0]
        asyncio.run(scheduler._trigger_job(job))
        self.assertEqual(len(sent), 1)
        msg = sent[0]
        self.assertEqual(len(msg["allocated_gpu_uuids"]), 1)
        self.assertEqual(_allocations()[msg["allocated_gpu_uuids"][0]], msg["task_id"])

        async def _complete():
            await state.notify_task_complete(msg["task_id"], "", worker_id="w1")
            await asyncio.sleep(0)

        asyncio.run(_complete())
        self.assertTrue(all(v is None for v in _allocations().values()))

    def test_worker_loss_frees_reserved_devices(self):
        from control_plane.state import TaskRecord

        self._add_worker("w1", NVIDIA)
        worker, ids = state.find_worker_and_reserve_gpus(True, "t-lost")
        from control_plane.ha_coordinator import HACoordinator
        from control_plane.durable_scheduler import DurableScheduler

        DurableScheduler.upsert_worker_state("w1", "w1")
        HACoordinator.set_worker_owner_node("w1")
        task = TaskRecord(
            task_id="t-lost", app_name="app", function_name="f", image="python:3.10-slim",
            gpu=True, payload_b64="", status="RUNNING", worker_id="w1",
        )
        self.assertEqual(_allocations()[ids[0]], "t-lost")
        envelope = state.start_direct_task(task, worker)
        self.assertEqual(envelope["attempt_id"], task.attempt_id)
        asyncio.run(state.unregister_worker("w1"))
        self.assertNotIn("w1", state.workers)
        self.assertIsNone(_allocations()[ids[0]])
