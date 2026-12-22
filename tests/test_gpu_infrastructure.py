"""GPU inventory, scheduling, distributed training and autoscaler tests."""
from __future__ import annotations

import asyncio
import sys
import time
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.worker import FereldWorker  # noqa: E402
from control_plane.database import Database  # noqa: E402
from control_plane.durable_scheduler import DurableScheduler  # noqa: E402
from control_plane.routes.autoscaler import AutoscalerConfigRequest, configure_autoscaler, trigger_scale_check  # noqa: E402
from control_plane.routes.platform import list_gpus  # noqa: E402
from scripts.gpu_benchmark import run_gpu_benchmark  # noqa: E402
from sdk.fereld.distributed import build_ddp_env, torchrun_command  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class GpuInfrastructureTests(IsolatedDatabaseTestCase):
    def test_gpu_inventory_route_and_multi_gpu_scheduling(self):
        gpus = [
            {"uuid": "GPU-1111", "name": "NVIDIA A100", "vram_gb": 80.0},
            {"uuid": "GPU-2222", "name": "NVIDIA A100", "vram_gb": 80.0},
        ]
        DurableScheduler.upsert_worker_state(
            worker_id="gpu-w-1",
            hostname="gpu-host-1",
            gpus=gpus,
            cpu_count=16.0,
            ram_gb=128.0,
            max_containers=4,
            region="local",
        )
        with self.assertRaises(HTTPException) as ctx_non_root:
            asyncio.run(list_gpus(worker_id="gpu-w-1", auth={"org_id": "default-org", "role": "read_only"}))
        self.assertEqual(ctx_non_root.exception.status_code, 403)

        inv = asyncio.run(list_gpus(worker_id="gpu-w-1", auth={"org_id": "default-org", "role": "admin", "is_root_admin": True}))
        self.assertEqual(len(inv["devices"]), 2)

        org = Database.create_organization("gpu-infra-org")["org_id"]
        DurableScheduler.enqueue_task({
            "task_id": "mgpu-task-1",
            "org_id": org,
            "app_name": "train",
            "function_name": "ddp",
            "image": "pytorch/pytorch:latest",
            "payload_b64": "ZHVtbXk=",
            "gpu": "A100:2",
            "created_at": time.time(),
        })
        claimed = DurableScheduler.claim_next_task_for_worker(
            "gpu-w-1", worker_gpus=gpus, worker_region="local", max_containers=4, cpu_count=16.0, ram_gb=128.0,
        )
        self.assertIsNotNone(claimed)
        self.assertEqual(sorted(claimed["allocated_gpu_uuids"]), ["GPU-1111", "GPU-2222"])

        # Fail-closed Docker DeviceRequest passthrough binds only allocated UUIDs
        reqs = FereldWorker._build_gpu_device_requests(
            "A100:2", {"gpus": gpus}, allocated_gpu_uuids=claimed["allocated_gpu_uuids"],
        )
        self.assertEqual(len(reqs), 1)
        self.assertEqual(sorted(reqs[0].device_ids), ["GPU-1111", "GPU-2222"])

    def test_multi_node_ddp_env_and_torchrun_command(self):
        env = build_ddp_env(
            node_rank=1,
            nnodes=2,
            master_addr="10.0.0.10",
            master_port=29501,
            nproc_per_node=4,
            nccl_socket_ifname="eth0",
        )
        self.assertEqual(env["WORLD_SIZE"], "8")
        self.assertEqual(env["NODE_RANK"], "1")
        self.assertEqual(env["NCCL_SOCKET_IFNAME"], "eth0")

        cmd = torchrun_command(
            "train.py",
            node_rank=0,
            nnodes=2,
            master_addr="10.0.0.10",
            nproc_per_node=4,
            extra_args=["--epochs", "5"],
        )
        self.assertEqual(cmd[0], "torchrun")
        self.assertIn("--nnodes=2", cmd)
        self.assertIn("train.py", cmd)
        self.assertEqual(cmd[-2:], ["--epochs", "5"])

        with self.assertRaises(ValueError):
            build_ddp_env(node_rank=2, nnodes=2, master_addr="10.0.0.10")

    def test_gpu_benchmark_blocks_cleanly_without_nvidia_and_autoscaler_fails_closed(self):
        with patch("shutil.which", return_value=None):
            res = run_gpu_benchmark()
            self.assertEqual(res["status"], "BLOCKED_EXTERNAL")

        check = asyncio.run(trigger_scale_check(key_info={"is_root_admin": True, "role": "admin"}))
        self.assertEqual(check["status"], "disabled")
        self.assertFalse(check["configured"])

        with self.assertRaises(HTTPException) as ctx:
            asyncio.run(
                configure_autoscaler(AutoscalerConfigRequest(enabled=True), key_info={"is_root_admin": True, "role": "admin"})
            )
        self.assertEqual(ctx.exception.status_code, 501)


if __name__ == "__main__":
    import unittest

    unittest.main()
