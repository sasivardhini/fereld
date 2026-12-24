"""Feature tests for GPU UUID scheduling, exclusive allocation, lease release, and worker device binding."""
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from agent.worker import FereldWorker, detect_hardware
from control_plane import config
from control_plane.database import init_db
from control_plane.durable_scheduler import DurableScheduler
from control_plane.gpu_manager import GPUInventoryManager


class GpuSchedulingAndWorkerTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._orig_db = config.DB_PATH
        self._orig_url = config.DATABASE_URL
        config.DATABASE_URL = ""
        config.DB_PATH = Path(self._tmp.name) / "gpu_sched.db"
        init_db()

    def tearDown(self):
        config.DB_PATH = self._orig_db
        config.DATABASE_URL = self._orig_url
        self._tmp.cleanup()

    def test_scheduler_allocates_disjoint_gpu_uuids_and_releases_on_completion_and_expiry(self):
        gpus = [
            {"uuid": "GPU-UUID-0", "name": "NVIDIA RTX 4090", "vram_total_mb": 24576},
            {"uuid": "GPU-UUID-1", "name": "NVIDIA RTX 4090", "vram_total_mb": 24576},
        ]
        DurableScheduler.upsert_worker_state(
            "gpu-w1", "host-gpu", gpus=gpus, cpu_count=16, ram_gb=64.0, max_containers=8
        )
        for i in range(3):
            DurableScheduler.enqueue_task({
                "task_id": f"gpu-task-{i}",
                "org_id": "org-gpu",
                "app_name": "train",
                "function_name": "step",
                "image": "python:3.10-slim",
                "gpu": True,
                "payload_b64": "eA==",
            })

        c0 = DurableScheduler.claim_next_task_for_worker("gpu-w1", worker_gpus=gpus, cpu_count=16, ram_gb=64.0, max_containers=8, lease_ttl=60.0)
        c1 = DurableScheduler.claim_next_task_for_worker("gpu-w1", worker_gpus=gpus, cpu_count=16, ram_gb=64.0, max_containers=8, lease_ttl=60.0)
        self.assertIsNotNone(c0)
        self.assertIsNotNone(c1)
        self.assertEqual(len(c0["allocated_gpu_uuids"]), 1)
        self.assertEqual(len(c1["allocated_gpu_uuids"]), 1)
        self.assertNotEqual(c0["allocated_gpu_uuids"][0], c1["allocated_gpu_uuids"][0])

        # 3rd task must NOT oversubscribe when both GPU UUIDs are allocated
        c2_blocked = DurableScheduler.claim_next_task_for_worker("gpu-w1", worker_gpus=gpus, cpu_count=16, ram_gb=64.0, max_containers=8, lease_ttl=60.0)
        self.assertIsNone(c2_blocked)

        # Completing c0 releases its GPU UUID so c2 can claim it immediately
        res = DurableScheduler.complete_task_attempt(
            c0["task_id"], "gpu-w1", "eA==", attempt_id=c0["attempt_id"], fencing_token=c0["fencing_token"]
        )
        self.assertTrue(res["accepted"])
        c2 = DurableScheduler.claim_next_task_for_worker("gpu-w1", worker_gpus=gpus, cpu_count=16, ram_gb=64.0, max_containers=8, lease_ttl=0.01)
        self.assertIsNotNone(c2)
        self.assertEqual(c2["allocated_gpu_uuids"], c0["allocated_gpu_uuids"])

        # Reclaiming expired lease on c2 frees its GPU UUID back into inventory
        reclaimed = DurableScheduler.reclaim_expired_leases(now=c2["lease_expires_at"] + 5.0)
        self.assertTrue(any(t["task_id"] == c2["task_id"] for t in reclaimed["requeued"]))
        free_devs = [d for d in GPUInventoryManager.list_devices("gpu-w1") if d["allocated_task_id"] is None]
        self.assertEqual(len(free_devs), 1)
        self.assertEqual(free_devs[0]["device_uuid"], c2["allocated_gpu_uuids"][0])

    def test_worker_binds_allocated_gpu_uuids_not_all_gpus(self):
        specs = {"gpus": [{"uuid": "GPU-UUID-0", "name": "NVIDIA RTX 4090", "memory_mb": "24576"}]}
        reqs = FereldWorker._build_gpu_device_requests(True, specs, allocated_gpu_uuids=["GPU-UUID-0"])
        self.assertEqual(len(reqs), 1)
        self.assertEqual(reqs[0].device_ids, ["GPU-UUID-0"])
        self.assertNotEqual(reqs[0].count, -1)

        fake_smi = subprocess.CompletedProcess(["nvidia-smi"], 0, stdout="GPU-abc-123, NVIDIA Tesla T4, 15360\n", stderr="")
        with patch.dict(os.environ, {"FERELD_GPUS": ""}, clear=False), patch("subprocess.run", return_value=fake_smi):
            hw = detect_hardware()
        self.assertEqual(hw["gpus"][0]["uuid"], "GPU-abc-123")
        self.assertEqual(hw["gpus"][0]["name"], "NVIDIA Tesla T4")

        # Fail-closed: missing allocated_gpu_uuids must NOT fall back to count=-1
        with self.assertRaises(RuntimeError):
            FereldWorker._build_gpu_device_requests(True, specs, allocated_gpu_uuids=None)

    def test_model_aware_multi_gpu_allocation_and_qualify_cuda_exit_code(self):
        mixed_gpus = [
            {"uuid": "GPU-T4-0", "name": "NVIDIA Tesla T4", "vram_total_mb": 15360},
            {"uuid": "GPU-A100-0", "name": "NVIDIA A100-SXM4-80GB", "vram_total_mb": 81920},
            {"uuid": "GPU-A100-1", "name": "NVIDIA A100-SXM4-80GB", "vram_total_mb": 81920},
        ]
        DurableScheduler.upsert_worker_state(
            "gpu-mixed", "host-mixed", gpus=mixed_gpus, cpu_count=32, ram_gb=128.0, max_containers=8
        )
        DurableScheduler.enqueue_task({
            "task_id": "multi-a100",
            "org_id": "org-gpu",
            "app_name": "train",
            "function_name": "ddp",
            "image": "python:3.10-slim",
            "gpu": "A100:2",
            "payload_b64": "eA==",
        })
        claimed = DurableScheduler.claim_next_task_for_worker("gpu-mixed", worker_gpus=mixed_gpus, cpu_count=32, ram_gb=128.0, max_containers=8)
        self.assertIsNotNone(claimed)
        self.assertEqual(sorted(claimed["allocated_gpu_uuids"]), ["GPU-A100-0", "GPU-A100-1"])

        # scripts/qualify_cuda.py must exit non-zero when status == "FAILED"
        import sys
        from scripts import qualify_cuda
        with patch.object(sys, "argv", ["qualify_cuda.py"]), patch.object(qualify_cuda, "run_cuda_qualification", return_value={"status": "FAILED"}):
            with self.assertRaises(SystemExit) as se:
                qualify_cuda.main()
            self.assertEqual(se.exception.code, 1)

        # Unknown or duplicate allocated_gpu_uuids must fail closed; Tesla T4 (without 'nvidia' in name) is detected via GPU- UUID
        t4_specs = {"gpus": [{"uuid": "GPU-T4-0", "name": "Tesla T4"}]}
        with self.assertRaises(RuntimeError):
            FereldWorker._build_gpu_device_requests(True, t4_specs, allocated_gpu_uuids=["GPU-UNKNOWN"])
        with self.assertRaises(RuntimeError):
            FereldWorker._build_gpu_device_requests(True, t4_specs, allocated_gpu_uuids=["GPU-T4-0", "GPU-T4-0"])
        t4_reqs = FereldWorker._build_gpu_device_requests(True, t4_specs, allocated_gpu_uuids=["GPU-T4-0"])
        self.assertEqual(t4_reqs[0].device_ids, ["GPU-T4-0"])

        # GPU tasks must NOT reuse warm containers
        from agent.worker_tasks import _task_warm_key
        t_a = {"org_id": "o1", "app_name": "a", "function_name": "f", "image": "py", "keep_warm": 60, "gpu": True, "allocated_gpu_uuids": ["GPU-0"]}
        self.assertIsNone(_task_warm_key(t_a))


if __name__ == "__main__":
    unittest.main()
