"""Explicitly enabled scale-out for a dedicated, operator-owned AWS group."""
import asyncio
from collections import deque
import os
import time

from .ha_coordinator import HACoordinator
from .state import state


class CloudBurstAutoscaler:
    def __init__(self):
        self.provider = os.getenv("FERELD_CLOUD_PROVIDER", "unconfigured").strip()
        self.group = os.getenv("FERELD_AWS_GROUP", "").strip()
        self.policy = os.getenv("FERELD_AWS_SCALE_OUT_POLICY", "").strip()
        self.region = os.getenv("FERELD_AWS_REGION", "").strip()
        self.enabled = False
        self.max_cloud_workers = 4
        self.scale_up_queue_threshold = 1
        self.scaling_events = deque(maxlen=15)
        self._bg_task = None
        self._next_check = 0.0
        self._in_service = None
        self._lock = asyncio.Lock()

    def is_provider_configured(self):
        return bool(self.provider == "aws-asg" and self.group and self.policy and self.region)

    def start(self):
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self._autoscaler_loop())

    def stop(self):
        if self._bg_task:
            self._bg_task.cancel()

    async def _autoscaler_loop(self):
        while True:
            await self.check_and_scale()
            await asyncio.sleep(5)

    def _needs_capacity(self):
        return (self.enabled and self.is_provider_configured()
                and len(state.pending_queue) >= self.scale_up_queue_threshold
                and not any(w.active_tasks < w.max_containers for w in state.workers.values()))

    def _scale_out(self):
        import boto3
        from botocore.config import Config

        client = boto3.client("autoscaling", region_name=self.region,
                              config=Config(connect_timeout=3, read_timeout=6, retries={"total_max_attempts": 1}))
        group, = client.describe_auto_scaling_groups(AutoScalingGroupNames=[self.group])["AutoScalingGroups"]
        if (group["MaxSize"] > self.max_cloud_workers or group.get("MixedInstancesPolicy")
                or group.get("DesiredCapacityType", "units") != "units"):
            raise ValueError("An unweighted group with a bounded maximum is required")
        self._in_service = sum(i["LifecycleState"] == "InService" for i in group["Instances"])
        if group["DesiredCapacity"] >= group["MaxSize"] or self._in_service != group["DesiredCapacity"]:
            return "capacity_limited"
        policy, = client.describe_policies(AutoScalingGroupName=self.group, PolicyNames=[self.policy])["ScalingPolicies"]
        if (policy["PolicyType"] != "SimpleScaling" or policy["AdjustmentType"] != "ChangeInCapacity"
                or policy["ScalingAdjustment"] != 1 or not policy.get("Enabled", True)
                or policy.get("Cooldown", group["DefaultCooldown"]) < 60):
            raise ValueError("Only a single-instance scale-out policy with cooldown is supported")
        if not self.enabled or group["MaxSize"] > self.max_cloud_workers:
            return "disabled"
        client.execute_policy(AutoScalingGroupName=self.group, PolicyName=policy["PolicyARN"], HonorCooldown=True)
        return "scale_out_requested"

    async def check_and_scale(self):
        async with self._lock:
            if not self._needs_capacity():
                return "no_request" if self.enabled else "disabled"
            if time.monotonic() < self._next_check:
                return "cooldown"
            self._next_check = time.monotonic() + 60
            try:
                lease = await asyncio.to_thread(HACoordinator.try_acquire_or_renew_lease,
                                                lease_name="cloud_scale_out", ttl_seconds=60)
                if not lease["is_leader"] or not self._needs_capacity():
                    return "no_request"
                outcome = await asyncio.to_thread(self._scale_out)
            except Exception as exc:
                self.scaling_events.append({"type": "error", "reason": type(exc).__name__, "timestamp": time.time()})
                return "error"
            self.scaling_events.append({"type": outcome, "timestamp": time.time()})
            return outcome

    def get_status(self):
        return {
            "enabled": self.enabled, "configured": self.is_provider_configured(), "provider": self.provider,
            "queue_depth": len(state.pending_queue),
            "total_available_capacity": sum(max(0, w.max_containers - w.active_tasks) for w in state.workers.values()),
            "in_service_instances_at_last_check": self._in_service,
            "max_cloud_workers": self.max_cloud_workers,
            "scale_up_queue_threshold": self.scale_up_queue_threshold,
            "scale_in": "operator_managed",
            "recent_events": list(self.scaling_events),
        }


autoscaler = CloudBurstAutoscaler()
