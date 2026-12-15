import logging
import asyncio
import os
import time
from typing import Dict, List, Optional
from .state import state

log = logging.getLogger("fereld.autoscaler")


class CloudBurstAutoscaler:
    """
    Cloud-Bursting BYOC Autoscaler.

    Cloud bursting requires a real configured infrastructure provider (FERELD_CLOUD_PROVIDER).
    Local fake subprocess workers with simulated A100 GPUs are intentionally disabled so capacity
    and hardware failures remain explicit.
    """

    def __init__(self):
        self.provider: str = os.getenv("FERELD_CLOUD_PROVIDER", "unconfigured").strip().lower() or "unconfigured"
        self.enabled: bool = False
        self.max_cloud_workers: int = 4
        self.scale_up_queue_threshold: int = 1
        self.idle_timeout_seconds: float = 4.0
        self.active_cloud_workers: Dict[str, dict] = {}
        self.scaling_events: List[dict] = []
        self._bg_task: Optional[asyncio.Task] = None
        self._running: bool = False

    def is_provider_configured(self) -> bool:
        return self.provider not in ("", "none", "unconfigured", "disabled", "mock", "simulated")

    def start(self):
        if not self._running:
            self._running = True
            self._bg_task = asyncio.create_task(self._autoscaler_loop())

    def stop(self):
        self._running = False
        if self._bg_task:
            self._bg_task.cancel()

    async def _autoscaler_loop(self):
        while self._running:
            try:
                if self.enabled and self.is_provider_configured():
                    await self.check_and_scale()
                    await self.reap_idle_workers()
            except Exception as e:
                log.exception("Autoscaler iteration failed: %s", e)
            await asyncio.sleep(1.0)

    async def check_and_scale(self) -> Optional[str]:
        """Returns provisioned worker ID only when a real cloud provider is configured."""
        if not self.enabled or not self.is_provider_configured():
            return None

        pending_count = len(state.pending_queue)
        if pending_count < self.scale_up_queue_threshold:
            return None

        total_capacity = sum(w.max_containers - w.active_tasks for w in state.workers.values())
        if total_capacity > 0 or len(self.active_cloud_workers) >= self.max_cloud_workers:
            return None

        self.scaling_events.append({
            "type": "PROVIDER_UNIMPLEMENTED",
            "provider": self.provider,
            "reason": f"Cloud provider '{self.provider}' provisioning hook is not implemented in this binary.",
            "timestamp": time.time(),
        })
        return None

    async def reap_idle_workers(self) -> List[str]:
        return []

    def get_status(self) -> dict:
        total_capacity = sum(w.max_containers - w.active_tasks for w in state.workers.values())
        configured = self.is_provider_configured()
        return {
            "enabled": self.enabled,
            "configured": configured,
            "provider": self.provider,
            "message": (
                None
                if configured
                else "Cloud-bursting is disabled (no real cloud infrastructure provider configured; set FERELD_CLOUD_PROVIDER or join additional real workers)."
            ),
            "queue_depth": len(state.pending_queue),
            "total_available_capacity": total_capacity,
            "active_cloud_workers_count": len(self.active_cloud_workers),
            "max_cloud_workers": self.max_cloud_workers,
            "scale_up_queue_threshold": self.scale_up_queue_threshold,
            "idle_timeout_seconds": self.idle_timeout_seconds,
            "cloud_workers": [],
            "recent_events": self.scaling_events[-15:],
        }


autoscaler = CloudBurstAutoscaler()
