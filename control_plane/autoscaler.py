import asyncio
import os
import sys
import time
import uuid
import subprocess
from typing import Dict, List, Optional, Any
from .config import CLUSTER_TOKEN
from .state import state

class CloudBurstAutoscaler:
    """
    Cloud-Bursting BYOC Autoscaler:
    Monitors queue depth and worker load. Automatically provisions cloud worker nodes
    when pending tasks saturate local compute, and scales them back down to zero when idle.
    """
    def __init__(self):
        self.enabled: bool = True
        self.max_cloud_workers: int = 4
        self.scale_up_queue_threshold: int = 1
        self.idle_timeout_seconds: float = 4.0
        self.active_cloud_workers: Dict[str, dict] = {}
        self.scaling_events: List[dict] = []
        self._bg_task: Optional[asyncio.Task] = None
        self._running: bool = False

    def start(self):
        if not self._running:
            self._running = True
            self._bg_task = asyncio.create_task(self._autoscaler_loop())

    def stop(self):
        self._running = False
        if self._bg_task:
            self._bg_task.cancel()
        # Cleanly terminate any active cloud burst subprocesses
        for wid, info in list(self.active_cloud_workers.items()):
            proc = info.get("proc")
            if proc:
                try:
                    proc.terminate()
                except Exception:
                    pass

    async def _autoscaler_loop(self):
        while self._running:
            try:
                if self.enabled:
                    await self.check_and_scale()
                    await self.reap_idle_workers()
            except Exception as e:
                print(f"⚠️ [Autoscaler Error]: {e}")
            await asyncio.sleep(1.0)

    async def check_and_scale(self) -> Optional[str]:
        """Provisions a new cloud-burst worker if queue depth warrants scaling."""
        if not self.enabled:
            return None

        pending_count = len(state.pending_queue)
        if pending_count < self.scale_up_queue_threshold:
            return None

        # Check if existing workers have available capacity
        total_capacity = sum(w.max_containers - w.active_tasks for w in state.workers.values())
        if total_capacity > 0:
            return None  # Current workers can take more tasks

        if len(self.active_cloud_workers) >= self.max_cloud_workers:
            return None  # Reached maximum cloud burst ceiling

        # Launch an ephemeral cloud worker
        cloud_wid = f"cloud-{uuid.uuid4().hex[:8]}"
        worker_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "agent", "worker.py"))
        env = os.environ.copy()
        env["OPENMODAL_GPUS"] = "NVIDIA A100-SXM4-80GB:81920"

        proc = subprocess.Popen(
            [
                sys.executable, worker_script,
                "--server", "http://localhost:8080",
                "--token", CLUSTER_TOKEN,
                "--id", cloud_wid,
                "--region", "cloud-burst-us-east",
                "--max-containers", "2"
            ],
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL
        )

        event = {
            "type": "SCALE_UP",
            "worker_id": cloud_wid,
            "region": "cloud-burst-us-east",
            "reason": f"Queue saturation: {pending_count} pending tasks, 0 available local capacity",
            "timestamp": time.time()
        }
        self.scaling_events.append(event)
        self.active_cloud_workers[cloud_wid] = {
            "worker_id": cloud_wid,
            "proc": proc,
            "region": "cloud-burst-us-east",
            "launched_at": time.time(),
            "idle_since": None
        }

        print(f"\n🚀 \033[35m[Cloud Burst Autoscaler]\033[0m Auto-provisioned cloud worker \033[1m{cloud_wid}\033[0m [Region: cloud-burst-us-east, NVIDIA A100] to drain queue ({pending_count} pending)!")
        return cloud_wid

    async def reap_idle_workers(self) -> List[str]:
        """Terminates cloud worker instances that have been idle past idle_timeout_seconds (Scale-to-Zero)."""
        reaped = []
        now = time.time()

        for wid, info in list(self.active_cloud_workers.items()):
            worker_record = state.workers.get(wid)
            if not worker_record:
                # Worker not yet connected or already disconnected
                continue

            if worker_record.active_tasks == 0 and len(state.pending_queue) == 0:
                if info["idle_since"] is None:
                    info["idle_since"] = now
                elif now - info["idle_since"] >= self.idle_timeout_seconds:
                    # Scale to zero!
                    proc = info.get("proc")
                    if proc:
                        try:
                            proc.terminate()
                            proc.wait(timeout=2.0)
                        except Exception:
                            proc.kill()

                    state.unregister_worker(wid)
                    del self.active_cloud_workers[wid]
                    reaped.append(wid)

                    event = {
                        "type": "SCALE_DOWN_ZERO",
                        "worker_id": wid,
                        "idle_seconds": round(now - info["idle_since"], 2),
                        "timestamp": now
                    }
                    self.scaling_events.append(event)
                    print(f"💤 \033[36m[Cloud Burst Autoscaler]\033[0m Scale-to-zero: Reaped idle cloud worker \033[1m{wid}\033[0m (idle for {self.idle_timeout_seconds}s)!")
            else:
                info["idle_since"] = None

        return reaped

    def get_status(self) -> dict:
        total_capacity = sum(w.max_containers - w.active_tasks for w in state.workers.values())
        return {
            "enabled": self.enabled,
            "queue_depth": len(state.pending_queue),
            "total_available_capacity": total_capacity,
            "active_cloud_workers_count": len(self.active_cloud_workers),
            "max_cloud_workers": self.max_cloud_workers,
            "scale_up_queue_threshold": self.scale_up_queue_threshold,
            "idle_timeout_seconds": self.idle_timeout_seconds,
            "cloud_workers": [
                {
                    "worker_id": wid,
                    "region": info["region"],
                    "launched_at": info["launched_at"],
                    "uptime_seconds": round(time.time() - info["launched_at"], 1),
                    "idle_since": info["idle_since"]
                }
                for wid, info in self.active_cloud_workers.items()
            ],
            "recent_events": self.scaling_events[-15:]
        }

autoscaler = CloudBurstAutoscaler()
