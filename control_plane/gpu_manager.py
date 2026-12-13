"""
Phase 7 — GPU Inventory, UUID Allocation, VRAM-Aware Placement, and Cloud Spend Guard.
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Dict, List, Optional

from .db_backend import db_transaction, get_db


class GPUInventoryManager:
    """Manages NVIDIA/Apple GPU UUID inventory, VRAM-aware placement, and exclusive reservations."""

    @staticmethod
    def register_worker_gpus(worker_id: str, gpus: List[Dict[str, Any]]) -> int:
        now = time.time()
        count = 0
        with db_transaction(immediate=True) as (conn, cur):
            for idx, g in enumerate(gpus or []):
                dev_uuid = g.get("uuid") or f"GPU-{worker_id}-{idx}"
                name = g.get("name") or "Unknown-GPU"
                vram_total_raw = g.get("vram_total_mb") if g.get("vram_total_mb") is not None else g.get("memory_mb")
                vram_total = int(vram_total_raw if vram_total_raw is not None else 0)
                vram_free_raw = g.get("vram_free_mb")
                vram_free = int(vram_free_raw if vram_free_raw is not None else vram_total)
                mig = g.get("mig_profile")
                util = float(g.get("utilization_pct") or 0.0)
                temp = float(g.get("temp_c") or 0.0)
                cur.execute(
                    """
                    INSERT INTO gpu_devices (
                        device_uuid, worker_id, name, vram_total_mb, vram_free_mb,
                        mig_profile, utilization_pct, temp_c, updated_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT (device_uuid) DO UPDATE SET
                        worker_id = EXCLUDED.worker_id,
                        name = EXCLUDED.name,
                        vram_total_mb = EXCLUDED.vram_total_mb,
                        vram_free_mb = EXCLUDED.vram_free_mb,
                        mig_profile = EXCLUDED.mig_profile,
                        utilization_pct = EXCLUDED.utilization_pct,
                        temp_c = EXCLUDED.temp_c,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (dev_uuid, worker_id, name, vram_total, vram_free, mig, util, temp, now),
                )
                count += 1
        return count

    @staticmethod
    def allocate_gpu(
        task_id: str,
        required_vram_mb: int = 0,
        preferred_models: Optional[List[str]] = None,
        count: int = 1,
    ) -> List[Dict[str, Any]]:
        """
        Atomically allocates `count` GPU device UUIDs matching VRAM requirements and
        ordered GPU fallback preferences (e.g. ['H100', 'A100', 'L40S']).
        """
        now = time.time()
        prefs = [p.lower() for p in (preferred_models or [])]
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM gpu_devices WHERE allocated_task_id IS NULL AND vram_free_mb >= ?",
                (int(required_vram_mb),),
            )
            available = [dict(r) for r in cur.fetchall()]
            if len(available) < count:
                return []

            def _pref_rank(dev: Dict[str, Any]) -> tuple:
                d_name = dev["name"].lower()
                for idx, p in enumerate(prefs):
                    if p in d_name:
                        return (0, idx, -dev["vram_free_mb"])
                return (1 if prefs else 0, 999, -dev["vram_free_mb"])

            available.sort(key=_pref_rank)
            chosen = available[:count]
            allocated: List[Dict[str, Any]] = []
            for dev in chosen:
                cur.execute(
                    "UPDATE gpu_devices SET allocated_task_id = ?, updated_at = ? WHERE device_uuid = ? AND allocated_task_id IS NULL",
                    (task_id, now, dev["device_uuid"]),
                )
                if cur.rowcount == 0:
                    raise RuntimeError("Concurrent GPU allocation conflict")
                dev["allocated_task_id"] = task_id
                allocated.append(dev)
            return allocated

    @staticmethod
    def release_gpu(task_id: str) -> int:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?",
                (now, task_id),
            )
            return cur.rowcount

    @staticmethod
    def list_devices(worker_id: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = get_db()
        cur = conn.cursor()
        try:
            if worker_id:
                cur.execute("SELECT * FROM gpu_devices WHERE worker_id = ? ORDER BY device_uuid ASC", (worker_id,))
            else:
                cur.execute("SELECT * FROM gpu_devices ORDER BY worker_id ASC, device_uuid ASC")
            return [dict(r) for r in cur.fetchall()]
        finally:
            cur.close()
            conn.close()


PROVIDER_HOURLY_RATE_CATALOG: Dict[str, Dict[str, float]] = {
    "aws": {"H100": 4.20, "A100": 2.40, "L40S": 1.85, "L4": 0.85, "T4": 0.55},
    "gcp": {"H100": 4.10, "A100": 2.30, "L4": 0.80, "T4": 0.50},
    "azure": {"H100": 4.30, "A100": 2.50, "T4": 0.58},
    "runpod": {"H100": 2.69, "A100": 1.39, "L40S": 0.99, "RTX4090": 0.44},
    "lambda": {"H100": 2.99, "A100": 1.29, "L40": 0.89},
}


def build_skypilot_task_yaml(
    *,
    provider: str,
    gpu_type: str,
    count: int = 1,
    region: str = "us-east-1",
    use_spot: bool = True,
    max_hourly_usd: float = 5.0,
    estimated_hourly_usd: float = 1.5,
) -> Dict[str, Any]:
    """Builds a SkyPilot cluster/task spec while enforcing provider-backed spend limits."""
    supported = {"aws", "gcp", "azure", "runpod", "lambda"}
    prov = provider.lower().strip()
    if prov not in supported:
        raise ValueError(f"Unsupported cloud provider '{provider}'; supported: {sorted(supported)}")

    gpu_key = gpu_type.strip().upper()
    catalog_unit = PROVIDER_HOURLY_RATE_CATALOG.get(prov, {}).get(gpu_key, 1.0)
    if use_spot:
        catalog_unit *= 0.65
    effective_hourly = max(float(estimated_hourly_usd), catalog_unit * max(1, int(count)))
    if effective_hourly > max_hourly_usd:
        raise ValueError(
            f"Spend cap exceeded: effective ${effective_hourly:.2f}/hr > max ${max_hourly_usd:.2f}/hr"
        )

    job_id = f"sky_{uuid.uuid4().hex[:10]}"
    spec = {
        "name": f"openmodal-{job_id}",
        "resources": {
            "cloud": prov,
            "region": region,
            "accelerators": f"{gpu_type}:{count}",
            "use_spot": use_spot,
        },
        "setup": "pip install openmodal-worker",
        "run": "openmodal-worker --connect",
    }
    return {"job_id": job_id, "status": "PLANNED_DRY_RUN", "skypilot_spec": spec}


def launch_skypilot_cluster(
    *,
    org_id: str = "default-org",
    provider: str,
    gpu_type: str,
    count: int = 1,
    region: str = "us-east-1",
    use_spot: bool = True,
    max_hourly_usd: float = 5.0,
    estimated_hourly_usd: float = 1.5,
) -> Dict[str, Any]:
    """Launches a SkyPilot cluster ONLY when explicitly authorized (`OPENMODAL_ALLOW_CLOUD_PROVISION=1`) and `sky` is installed."""
    import json
    import os
    import shutil
    import subprocess
    import tempfile
    from .database import Database

    plan = build_skypilot_task_yaml(
        provider=provider,
        gpu_type=gpu_type,
        count=count,
        region=region,
        use_spot=use_spot,
        max_hourly_usd=max_hourly_usd,
        estimated_hourly_usd=estimated_hourly_usd,
    )
    if os.getenv("OPENMODAL_ALLOW_CLOUD_PROVISION", "").strip() != "1":
        raise PermissionError("Cloud provisioning disabled: set OPENMODAL_ALLOW_CLOUD_PROVISION=1 to authorize billable SkyPilot launches")
    sky_bin = shutil.which("sky")
    if not sky_bin:
        raise RuntimeError("SkyPilot CLI ('sky') is not installed")
    cluster_name = plan["skypilot_spec"]["name"]
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tf:
        tf.write(json.dumps(plan["skypilot_spec"], indent=2))
        yaml_path = tf.name
    try:
        proc = subprocess.run([sky_bin, "launch", "-y", "-c", cluster_name, yaml_path], capture_output=True, text=True, check=False, timeout=600)
        if proc.returncode != 0:
            raise RuntimeError(f"SkyPilot launch failed: {proc.stderr.strip()}")
        Database.kv_set(
            "skypilot_clusters",
            cluster_name,
            {"org_id": org_id, "job_id": plan["job_id"], "cluster_name": cluster_name, "status": "LAUNCHED"},
            org_id,
        )
        return {"job_id": plan["job_id"], "org_id": org_id, "cluster_name": cluster_name, "status": "LAUNCHED"}
    finally:
        if os.path.exists(yaml_path):
            os.unlink(yaml_path)


def get_skypilot_cluster_status(cluster_name: str, *, org_id: str = "default-org") -> Dict[str, Any]:
    import shutil
    import subprocess
    from .database import Database

    if not Database.kv_get("skypilot_clusters", cluster_name, org_id):
        raise PermissionError("SkyPilot cluster not found for organization")
    sky_bin = shutil.which("sky")
    if not sky_bin:
        raise RuntimeError("SkyPilot CLI ('sky') is not installed")
    proc = subprocess.run([sky_bin, "status", cluster_name], capture_output=True, text=True, check=False, timeout=30)
    if proc.returncode != 0:
        raise RuntimeError(f"SkyPilot status failed: {proc.stderr.strip()}")
    return {"cluster_name": cluster_name, "org_id": org_id, "raw_status": proc.stdout.strip()}


def terminate_skypilot_cluster(cluster_name: str, *, org_id: str = "default-org") -> Dict[str, Any]:
    import os
    import shutil
    import subprocess
    from .database import Database

    if os.getenv("OPENMODAL_ALLOW_CLOUD_PROVISION", "").strip() != "1":
        raise PermissionError("Cloud provisioning operations disabled: set OPENMODAL_ALLOW_CLOUD_PROVISION=1")
    rec = Database.kv_get("skypilot_clusters", cluster_name, org_id)
    if not rec:
        raise PermissionError("SkyPilot cluster not found for organization")
    sky_bin = shutil.which("sky")
    if not sky_bin:
        raise RuntimeError("SkyPilot CLI ('sky') is not installed")
    proc = subprocess.run([sky_bin, "down", "-y", cluster_name], capture_output=True, text=True, check=False, timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"SkyPilot termination failed: {proc.stderr.strip()}")
    rec["status"] = "TERMINATED"
    Database.kv_set("skypilot_clusters", cluster_name, rec, org_id)
    return {"cluster_name": cluster_name, "org_id": org_id, "status": "TERMINATED"}
