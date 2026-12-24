"""GPU inventory, allocation by UUID and VRAM, and cloud spend limits."""

from __future__ import annotations

import time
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
        if type(count) is not int or count < 1:
            raise ValueError("GPU allocation count must be a positive integer")
        if type(required_vram_mb) is not int or required_vram_mb < 0:
            raise ValueError("Required VRAM must be a nonnegative integer")
        now = time.time()
        prefs = [p.lower() for p in (preferred_models or [])]
        with db_transaction(immediate=True) as (conn, cur):
            sql = """
                SELECT * FROM gpu_devices WHERE allocated_task_id IS NULL AND vram_free_mb >= ?
                ORDER BY device_uuid
            """
            if conn.is_postgres:
                sql += " FOR UPDATE"
            cur.execute(sql, (required_vram_mb,))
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
    def reserve_worker_gpus(worker_id: str, task_id: str, require_gpu: Any) -> Optional[List[str]]:
        """
        Reserves free devices on one worker for a task sent outside the durable queue
        (web endpoints, the OpenAI gateway, cron). Returns the reserved device UUIDs,
        [] when the task needs no GPU or the worker has no registered devices, and
        None when the worker lacks enough free devices of the requested model.
        """
        from .durable_scheduler import _parse_gpu_requirement

        count, model = _parse_gpu_requirement(require_gpu)
        if count <= 0:
            return []
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT COUNT(*) AS cnt FROM gpu_devices WHERE worker_id = ?", (worker_id,))
            if int((cur.fetchone() or {"cnt": 0})["cnt"] or 0) == 0:
                return []
            sql = "SELECT device_uuid, name FROM gpu_devices WHERE worker_id = ? AND allocated_task_id IS NULL ORDER BY device_uuid ASC"
            if conn.is_postgres:
                sql += " FOR UPDATE"
            cur.execute(sql, (worker_id,))
            free = [str(r["device_uuid"]) for r in cur.fetchall() if not model or model in str(r["name"] or "").lower()]
            if len(free) < count:
                return None
            chosen = free[:count]
            for dev_uuid in chosen:
                cur.execute(
                    "UPDATE gpu_devices SET allocated_task_id = ?, updated_at = ? WHERE device_uuid = ? AND allocated_task_id IS NULL",
                    (task_id, now, dev_uuid),
                )
                if cur.rowcount == 0:
                    raise RuntimeError("Concurrent GPU allocation conflict")
            return chosen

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
