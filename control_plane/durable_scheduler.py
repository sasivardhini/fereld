"""
Durable distributed scheduler, execution leases, fencing tokens, resource reservations,
fair tenant scheduling, dead-letter queue, transactional outbox, and backup/retention
for Fereld (PostgreSQL + SQLite).
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import shutil
import sqlite3
import subprocess
import tempfile
import time
import uuid
from contextlib import closing
from graphlib import CycleError, TopologicalSorter
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple, Union

from . import config
from .db_backend import db_transaction, get_database_url, get_db, is_postgres
from .security import encrypt_task_env, encrypt_task_secrets

log = logging.getLogger("fereld.durable_scheduler")

DEFAULT_LEASE_TTL_SECONDS = float(os.getenv("FERELD_TASK_LEASE_TTL", "60.0"))
MAX_GLOBAL_QUEUED_TASKS = int(os.getenv("FERELD_MAX_QUEUED_TASKS", "10000"))
DEFAULT_RETRY_MAX_BACKOFF = float(os.getenv("FERELD_MAX_RETRY_BACKOFF", "300.0"))


def parse_memory_gb(mem: Optional[str]) -> float:
    """Parses memory strings like '512MiB', '2GiB', '4GB', '1024M' into GiB."""
    if not mem:
        return 0.25
    s = str(mem).strip().lower()
    m = re.match(r"^(\d+(?:\.\d+)?)\s*(k|kb|kib|m|mb|mib|g|gb|gib|t|tb|tib)?$", s)
    if not m:
        return 0.25
    val = float(m.group(1))
    unit = m.group(2) or "m"
    if unit in ("k", "kb", "kib"):
        return val / (1024.0 * 1024.0)
    if unit in ("m", "mb", "mib"):
        return val / 1024.0
    if unit in ("g", "gb", "gib"):
        return val
    if unit in ("t", "tb", "tib"):
        return val * 1024.0
    return 0.25


def _parse_gpu_requirement(require_gpu: Union[bool, int, str, None]) -> tuple:
    """Returns (count, model_substring_or_none) for bool, int, 'A100:2', '2xA100', or 'T4'.

    The model name "any" (case-insensitive, e.g. 'any', 'ANY:2') matches every GPU model.
    """
    count, model = _parse_gpu_requirement_raw(require_gpu)
    if model is not None and model.strip().lower() == "any":
        model = None
    return count, model


def _parse_gpu_requirement_raw(require_gpu: Union[bool, int, str, None]) -> tuple:
    if not require_gpu or str(require_gpu).strip().lower() in ("0", "false", "none", ""):
        return 0, None
    if isinstance(require_gpu, bool):
        return 1, None
    if isinstance(require_gpu, int):
        return max(0, require_gpu), None
    raw = str(require_gpu).strip()
    low = raw.lower()
    if low in ("true", "1", "yes"):
        return 1, None
    if low.isdigit():
        return max(0, int(low)), None
    if ":" in raw:
        left, right = raw.rsplit(":", 1)
        if right.strip().isdigit():
            return max(1, int(right.strip())), (left.strip().lower() or None)
    if "x" in low:
        head, tail = low.split("x", 1)
        if head.strip().isdigit() and tail.strip():
            return max(1, int(head.strip())), tail.strip()
    return 1, low


def _gpu_matches(worker_gpus: List[Dict[str, Any]], require_gpu: Union[bool, int, str, None]) -> bool:
    req_count, req_model = _parse_gpu_requirement(require_gpu)
    if req_count <= 0:
        return True
    if not worker_gpus:
        return False
    if req_model:
        matching = [g for g in worker_gpus if req_model in (g.get("name") or "").lower()]
        return len(matching) >= req_count
    return len(worker_gpus) >= req_count


def _required_gpu_count(require_gpu: Union[bool, int, str, None]) -> int:
    req_count, _ = _parse_gpu_requirement(require_gpu)
    return req_count


def _append_outbox(
    cur,
    task_id: str,
    org_id: str,
    event_type: str,
    payload: Dict[str, Any],
    now: Optional[float] = None,
) -> None:
    cur.execute(
        """
        INSERT INTO task_outbox (task_id, org_id, event_type, payload_json, status, attempts, created_at)
        VALUES (?, ?, ?, ?, 'PENDING', 0, ?)
        """,
        (task_id, org_id or "default-org", event_type, json.dumps(payload), now or time.time()),
    )


def _record_dead_letter(
    cur,
    task_row: Dict[str, Any],
    reason: str,
    now: float,
) -> None:
    cur.execute(
        """
        INSERT INTO dead_letter_tasks (
            task_id, org_id, app_name, function_name, last_worker_id,
            last_attempt_id, fencing_token, reason, payload_b64, failed_at, requeued_count
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
        ON CONFLICT (task_id) DO UPDATE SET
            last_worker_id = EXCLUDED.last_worker_id,
            last_attempt_id = EXCLUDED.last_attempt_id,
            fencing_token = EXCLUDED.fencing_token,
            reason = EXCLUDED.reason,
            failed_at = EXCLUDED.failed_at
        """,
        (
            task_row["task_id"],
            task_row.get("org_id") or "default-org",
            task_row.get("app_name"),
            task_row.get("function_name"),
            task_row.get("worker_id") or task_row.get("lease_owner"),
            task_row.get("attempt_id"),
            int(task_row.get("fencing_token") or 0),
            reason,
            task_row.get("payload_b64"),
            now,
        ),
    )


class DurableScheduler:
    """PostgreSQL & SQLite backed durable scheduler with leases and fencing."""

    @staticmethod
    def upsert_worker_state(
        worker_id: str,
        hostname: str,
        region: str = "local",
        gpus: Optional[List[Dict[str, Any]]] = None,
        cpu_count: int = 1,
        ram_gb: float = 1.0,
        max_containers: int = 4,
        ping_ms: float = 1.0,
    ) -> None:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO workers_state (
                    worker_id, hostname, region, gpus_json, cpu_count, ram_gb,
                    max_containers, active_tasks, cpu_used, ram_used_gb, gpu_used,
                    status, ping_ms, connected_at, last_heartbeat
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0.0, 0.0, 0, 'ONLINE', ?, ?, ?)
                ON CONFLICT (worker_id) DO UPDATE SET
                    hostname = EXCLUDED.hostname,
                    region = EXCLUDED.region,
                    gpus_json = EXCLUDED.gpus_json,
                    cpu_count = EXCLUDED.cpu_count,
                    ram_gb = EXCLUDED.ram_gb,
                    max_containers = EXCLUDED.max_containers,
                    status = 'ONLINE',
                    ping_ms = EXCLUDED.ping_ms,
                    last_heartbeat = EXCLUDED.last_heartbeat
                """,
                (
                    worker_id,
                    hostname,
                    region or "local",
                    json.dumps(gpus or []),
                    int(cpu_count or 1),
                    float(ram_gb or 1.0),
                    int(max_containers or 4),
                    float(ping_ms or 1.0),
                    now,
                    now,
                ),
            )
            for idx, g in enumerate(gpus or []):
                if not isinstance(g, dict):
                    continue
                dev_uuid = str(g.get("uuid") or f"GPU-{worker_id}-{idx}")
                dev_name = str(g.get("name") or "Unknown-GPU")
                vram_total_raw = g.get("vram_total_mb") if g.get("vram_total_mb") is not None else g.get("memory_mb")
                try:
                    vram_total = int(float(vram_total_raw or 0))
                except (TypeError, ValueError):
                    vram_total = 0
                vram_free_raw = g.get("vram_free_mb")
                try:
                    vram_free = int(float(vram_free_raw)) if vram_free_raw is not None else vram_total
                except (TypeError, ValueError):
                    vram_free = vram_total
                mig = g.get("mig_profile")
                cur.execute(
                    """
                    INSERT INTO gpu_devices (device_uuid, worker_id, name, vram_total_mb, vram_free_mb, mig_profile, allocated_task_id, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, NULL, ?)
                    ON CONFLICT (device_uuid) DO UPDATE SET
                        worker_id = EXCLUDED.worker_id,
                        name = EXCLUDED.name,
                        vram_total_mb = EXCLUDED.vram_total_mb,
                        vram_free_mb = EXCLUDED.vram_free_mb,
                        mig_profile = EXCLUDED.mig_profile,
                        updated_at = EXCLUDED.updated_at
                    """,
                    (dev_uuid, worker_id, dev_name, vram_total, vram_free, mig, now),
                )

    @staticmethod
    def update_worker_heartbeat(worker_id: str, ping_ms: float = 1.0) -> None:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE workers_state SET last_heartbeat = ?, ping_ms = ?, status = 'ONLINE' WHERE worker_id = ?",
                (now, float(ping_ms), worker_id),
            )

    @staticmethod
    def set_org_quota(
        org_id: str,
        *,
        max_concurrent_tasks: int = 100,
        max_queued_tasks: int = 1000,
        max_cpu: float = 256.0,
        max_ram_gb: float = 1024.0,
        max_gpus: int = 32,
    ) -> dict:
        now = time.time()
        org = org_id or "default-org"
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO org_quotas (
                    org_id, max_concurrent_tasks, max_queued_tasks, max_cpu, max_ram_gb, max_gpus, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (org_id) DO UPDATE SET
                    max_concurrent_tasks = EXCLUDED.max_concurrent_tasks,
                    max_queued_tasks = EXCLUDED.max_queued_tasks,
                    max_cpu = EXCLUDED.max_cpu,
                    max_ram_gb = EXCLUDED.max_ram_gb,
                    max_gpus = EXCLUDED.max_gpus,
                    updated_at = EXCLUDED.updated_at
                """,
                (org, int(max_concurrent_tasks), int(max_queued_tasks), float(max_cpu), float(max_ram_gb), int(max_gpus), now),
            )
            cur.execute("SELECT * FROM org_quotas WHERE org_id = ?", (org,))
            return dict(cur.fetchone())

    @staticmethod
    def get_org_quota(org_id: str) -> dict:
        org = org_id or "default-org"
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM org_quotas WHERE org_id = ?", (org,))
            row = cur.fetchone()
            if row:
                return dict(row)
            return {
                "org_id": org,
                "max_concurrent_tasks": 100,
                "max_queued_tasks": 1000,
                "max_cpu": 256.0,
                "max_ram_gb": 1024.0,
                "max_gpus": 32,
            }
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def check_admission_control(org_id: str) -> Tuple[bool, Optional[str]]:
        """Checks global and per-org queue depth for backpressure."""
        org = org_id or "default-org"
        quota = DurableScheduler.get_org_quota(org)
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT COUNT(*) AS cnt FROM tasks WHERE status = 'QUEUED'")
            global_queued = int(cur.fetchone()["cnt"])
            if global_queued >= MAX_GLOBAL_QUEUED_TASKS:
                return False, f"Global queue capacity reached ({global_queued}/{MAX_GLOBAL_QUEUED_TASKS})"

            cur.execute("SELECT COUNT(*) AS cnt FROM tasks WHERE org_id = ? AND status = 'QUEUED'", (org,))
            org_queued = int(cur.fetchone()["cnt"])
            max_org_q = int(quota["max_queued_tasks"])
            if org_queued >= max_org_q:
                return False, f"Organization '{org}' queued task quota reached ({org_queued}/{max_org_q})"
            return True, None
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def enqueue_task(task: dict) -> dict:
        """
        Atomically persists a task as QUEUED and emits a TASK_QUEUED outbox event.
        Enforces transactional idempotency if `idempotency_key` is set.
        """
        from .database import Database

        org = task.get("org_id") or "default-org"
        idem_key = task.get("idempotency_key")
        now = task.get("created_at") or time.time()

        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT * FROM tasks WHERE task_id = ? LIMIT 1", (task["task_id"],))
            existing_id = cur.fetchone()
            if existing_id:
                return {"deduplicated": True, "task": Database._hydrate_task_row(existing_id)}
            if idem_key:
                cur.execute(
                    "SELECT * FROM tasks WHERE org_id = ? AND idempotency_key = ? LIMIT 1",
                    (org, idem_key),
                )
                existing = cur.fetchone()
                if existing:
                    return {"deduplicated": True, "task": Database._hydrate_task_row(existing)}

            gpu_val = task.get("gpu")
            if isinstance(gpu_val, bool):
                gpu_str = "1" if gpu_val else "0"
            elif gpu_val:
                gpu_str = str(gpu_val)
            else:
                gpu_str = "0"

            cpu_req = float(task.get("cpu") or 0.0)
            ram_req = parse_memory_gb(task.get("memory")) if task.get("memory") else 0.0
            gpu_req = _required_gpu_count(gpu_val)

            cur.execute(
                """
                INSERT INTO tasks (
                    task_id, org_id, idempotency_key, app_name, function_name, image, image_recipe,
                    volumes, mounts_json, ports_json, env_json, secrets_json, payload_b64, invocation_json,
                    gpu, timeout, keep_warm, cpu, memory, retries, retry_count, retries_remaining, retry_backoff,
                    concurrency_limit, max_worker_recoveries, worker_recovery_count, attempt_count,
                    status, worker_id, created_at, started_at, completed_at, logs, result_b64, result_json, error, debug_context,
                    attempt_id, fencing_token, lease_owner, lease_expires_at, heartbeat_at, next_retry_at,
                    priority, deadline_at, cpu_reserved, ram_reserved_gb, gpu_reserved, vram_reserved_gb,
                    dead_lettered, dead_letter_reason, region, sandbox
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task["task_id"],
                    org,
                    idem_key,
                    task.get("app_name"),
                    task.get("function_name"),
                    task.get("image"),
                    json.dumps(task.get("image_recipe")),
                    json.dumps(task.get("volumes") or {}),
                    json.dumps(task.get("mounts") or []),
                    json.dumps(task.get("ports") or []),
                    encrypt_task_env(task.get("env")),
                    encrypt_task_secrets(task.get("secrets")),
                    task.get("payload_b64"),
                    json.dumps(task.get("invocation")) if task.get("invocation") is not None else None,
                    gpu_str,
                    int(task.get("timeout") or 300),
                    int(task.get("keep_warm") or 0),
                    task.get("cpu"),
                    task.get("memory"),
                    int(task.get("retries") or 0),
                    int(task.get("retry_count") or 0),
                    int(task.get("retries_remaining") if task.get("retries_remaining") is not None else (task.get("retries") or 0)),
                    float(task.get("retry_backoff") or 1.0),
                    task.get("concurrency_limit"),
                    int(task.get("max_worker_recoveries") if task.get("max_worker_recoveries") is not None else 2),
                    int(task.get("worker_recovery_count") or 0),
                    int(task.get("attempt_count") or 0),
                    "QUEUED",
                    None,
                    now,
                    None,
                    None,
                    json.dumps(task.get("logs") or []),
                    None,
                    None,
                    None,
                    None,
                    None,
                    0,
                    None,
                    None,
                    None,
                    task.get("next_retry_at"),
                    int(task.get("priority") or 0),
                    task.get("deadline_at"),
                    cpu_req,
                    ram_req,
                    gpu_req,
                    float(task.get("vram_reserved_gb") or 0.0),
                    0,
                    None,
                    task.get("region"),
                    task.get("sandbox") or "docker",
                ),
            )
            _append_outbox(
                cur,
                task["task_id"],
                org,
                "TASK_QUEUED",
                {"task_id": task["task_id"], "app_name": task.get("app_name"), "function_name": task.get("function_name")},
                now=now,
            )
            return {"deduplicated": False, "task": task}

    @staticmethod
    def _can_fit_and_within_quota(
        cur,
        task_row: Dict[str, Any],
        worker_id: str,
        worker_gpus: List[Dict[str, Any]],
        worker_region: str,
        worker_max_containers: int,
        worker_cpu_count: float,
        worker_ram_gb: float,
    ) -> Tuple[bool, float, float, int]:
        from .database import Database

        task_region = task_row.get("region")
        if task_region and worker_region.lower() != str(task_region).lower():
            return False, 0.0, 0.0, 0

        gpu_req_val = Database._decode_gpu_val(task_row.get("gpu"))
        if not _gpu_matches(worker_gpus, gpu_req_val):
            return False, 0.0, 0.0, 0

        # Check worker current active reservations from durable tasks table
        cur.execute(
            """
            SELECT COUNT(*) AS cnt,
                   COALESCE(SUM(cpu_reserved), 0.0) AS cpu_used,
                   COALESCE(SUM(ram_reserved_gb), 0.0) AS ram_used,
                   COALESCE(SUM(gpu_reserved), 0) AS gpu_used
            FROM tasks
            WHERE status = 'RUNNING' AND lease_owner = ?
            """,
            (worker_id,),
        )
        w_usage = cur.fetchone()
        w_cnt = int(w_usage["cnt"])
        w_cpu_used = float(w_usage["cpu_used"])
        w_ram_used = float(w_usage["ram_used"])
        w_gpu_used = int(w_usage["gpu_used"])

        if w_cnt >= int(worker_max_containers or 4):
            return False, 0.0, 0.0, 0

        req_cpu = float(task_row.get("cpu") or 0.0)
        req_ram = parse_memory_gb(task_row.get("memory")) if task_row.get("memory") else 0.0
        req_gpu = _required_gpu_count(gpu_req_val)

        if req_cpu > 0 and (w_cpu_used + req_cpu) > float(worker_cpu_count or 1):
            return False, 0.0, 0.0, 0
        if req_ram > 0 and (w_ram_used + req_ram) > float(worker_ram_gb or 1.0):
            return False, 0.0, 0.0, 0
        if req_gpu > 0 and (w_gpu_used + req_gpu) > len(worker_gpus or []):
            return False, 0.0, 0.0, 0

        org_id = task_row.get("org_id") or "default-org"
        # Per-function concurrency limit
        conc_limit = task_row.get("concurrency_limit")
        if conc_limit:
            cur.execute(
                "SELECT COUNT(*) AS cnt FROM tasks WHERE status = 'RUNNING' AND org_id = ? AND app_name = ? AND function_name = ?",
                (org_id, task_row.get("app_name"), task_row.get("function_name")),
            )
            if int(cur.fetchone()["cnt"]) >= int(conc_limit):
                return False, 0.0, 0.0, 0

        # Per-org resource quota
        cur.execute("SELECT * FROM org_quotas WHERE org_id = ?", (org_id,))
        q_row = cur.fetchone()
        if q_row:
            cur.execute(
                """
                SELECT COUNT(*) AS cnt,
                       COALESCE(SUM(cpu_reserved), 0.0) AS cpu_used,
                       COALESCE(SUM(ram_reserved_gb), 0.0) AS ram_used,
                       COALESCE(SUM(gpu_reserved), 0) AS gpu_used
                FROM tasks
                WHERE org_id = ? AND status = 'RUNNING'
                """,
                (org_id,),
            )
            org_usage = cur.fetchone()
            if int(org_usage["cnt"]) >= int(q_row["max_concurrent_tasks"]):
                return False, 0.0, 0.0, 0
            if (float(org_usage["cpu_used"]) + req_cpu) > float(q_row["max_cpu"]):
                return False, 0.0, 0.0, 0
            if (float(org_usage["ram_used"]) + req_ram) > float(q_row["max_ram_gb"]):
                return False, 0.0, 0.0, 0
            if (int(org_usage["gpu_used"]) + req_gpu) > int(q_row["max_gpus"]):
                return False, 0.0, 0.0, 0

        return True, req_cpu, req_ram, req_gpu

    @staticmethod
    def claim_next_task_for_worker(
        worker_id: str,
        worker_gpus: Optional[List[Dict[str, Any]]] = None,
        worker_region: str = "local",
        max_containers: int = 4,
        cpu_count: float = 1.0,
        ram_gb: float = 1.0,
        lease_ttl: float = DEFAULT_LEASE_TTL_SECONDS,
        target_task_id: Optional[str] = None,
    ) -> Optional[dict]:
        """
        Atomically claims the next eligible QUEUED task for `worker_id` using
        PostgreSQL `FOR UPDATE SKIP LOCKED` (or SQLite `BEGIN IMMEDIATE`), assigning
        a unique `attempt_id` and monotonically incrementing `fencing_token`.

        Implements fair tenant scheduling by ordering across organizations' active
        running counts alongside task priority and FIFO age.
        """
        from .database import Database

        now = time.time()
        gpus = worker_gpus or []

        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT status FROM worker_identities WHERE worker_id = ?", (worker_id,))
            identity = cur.fetchone()
            if identity and identity["status"] != "ACTIVE":
                return None
            if target_task_id:
                lock_clause = " FOR UPDATE SKIP LOCKED" if conn.is_postgres else ""
                cur.execute(
                    f"""
                    SELECT * FROM tasks
                    WHERE task_id = ? AND status = 'QUEUED'
                      AND (next_retry_at IS NULL OR next_retry_at <= ?)
                      AND (deadline_at IS NULL OR deadline_at > ?)
                    {lock_clause}
                    """,
                    (target_task_id, now, now),
                )
            else:
                # Fair tenant scheduling + priority + FIFO:
                # Prefer higher priority, then organizations with fewer currently running tasks, then older tasks.
                lock_clause = " FOR UPDATE OF t SKIP LOCKED" if conn.is_postgres else ""
                cur.execute(
                    f"""
                    SELECT t.*
                    FROM tasks t
                    LEFT JOIN (
                        SELECT org_id, COUNT(*) AS running_cnt
                        FROM tasks
                        WHERE status = 'RUNNING'
                        GROUP BY org_id
                    ) active_orgs ON t.org_id = active_orgs.org_id
                    WHERE t.status = 'QUEUED'
                      AND COALESCE(t.app_name, '') != 'hosting.deploy'
                      AND (t.region IS NULL OR t.region = '' OR LOWER(t.region) = LOWER(?))
                      AND (t.next_retry_at IS NULL OR t.next_retry_at <= ?)
                      AND (t.deadline_at IS NULL OR t.deadline_at > ?)
                    ORDER BY t.priority DESC, COALESCE(active_orgs.running_cnt, 0) ASC, t.created_at ASC
                    LIMIT 25
                    {lock_clause}
                    """,
                    (worker_region, now, now),
                )

            candidates = cur.fetchall()
            for row in candidates:
                row_d = dict(row)
                fits, req_cpu, req_ram, req_gpu = DurableScheduler._can_fit_and_within_quota(
                    cur,
                    row_d,
                    worker_id=worker_id,
                    worker_gpus=gpus,
                    worker_region=worker_region,
                    worker_max_containers=max_containers,
                    worker_cpu_count=cpu_count,
                    worker_ram_gb=ram_gb,
                )
                if not fits:
                    continue

                allocated_gpu_uuids: List[str] = []
                if req_gpu > 0:
                    _, req_model = _parse_gpu_requirement(row_d.get("gpu"))
                    req_vram_mb = int(float(row_d.get("vram_reserved_gb") or 0) * 1024)
                    cur.execute("SELECT COUNT(*) AS cnt FROM gpu_devices WHERE worker_id = ?", (worker_id,))
                    total_registered = int((cur.fetchone() or {"cnt": 0})["cnt"] or 0)
                    if total_registered > 0:
                        gpu_sql = "SELECT device_uuid, name, vram_free_mb FROM gpu_devices WHERE worker_id = ? AND allocated_task_id IS NULL ORDER BY device_uuid ASC"
                        if conn.is_postgres:
                            gpu_sql += " FOR UPDATE"
                        cur.execute(gpu_sql, (worker_id,))
                        free_rows = [dict(r) for r in cur.fetchall()]
                        matching_uuids = [
                            str(r["device_uuid"])
                            for r in free_rows
                            if (not req_model or req_model in str(r.get("name") or "").lower())
                            and (req_vram_mb <= 0 or int(r.get("vram_free_mb") or 0) >= req_vram_mb)
                        ]
                        if len(matching_uuids) < req_gpu:
                            continue
                        allocated_gpu_uuids = matching_uuids[:req_gpu]

                new_fence = int(row_d.get("fencing_token") or 0) + 1
                new_attempt_count = int(row_d.get("attempt_count") or 0) + 1
                attempt_id = f"att_{uuid.uuid4().hex[:16]}"
                lease_expires_at = now + lease_ttl

                cur.execute(
                    """
                    UPDATE tasks
                    SET status = 'RUNNING',
                        worker_id = ?,
                        lease_owner = ?,
                        attempt_id = ?,
                        fencing_token = ?,
                        attempt_count = ?,
                        lease_expires_at = ?,
                        heartbeat_at = ?,
                        started_at = ?,
                        next_retry_at = NULL,
                        cpu_reserved = ?,
                        ram_reserved_gb = ?,
                        gpu_reserved = ?
                    WHERE task_id = ? AND status = 'QUEUED' AND fencing_token = ?
                    """,
                    (
                        worker_id,
                        worker_id,
                        attempt_id,
                        new_fence,
                        new_attempt_count,
                        lease_expires_at,
                        now,
                        now,
                        req_cpu,
                        req_ram,
                        req_gpu,
                        row_d["task_id"],
                        int(row_d.get("fencing_token") or 0),
                    ),
                )
                if cur.rowcount == 0:
                    continue
                for dev_uuid in allocated_gpu_uuids:
                    cur.execute(
                        "UPDATE gpu_devices SET allocated_task_id = ?, updated_at = ? WHERE device_uuid = ? AND allocated_task_id IS NULL",
                        (row_d["task_id"], now, dev_uuid),
                    )

                Database.insert_running_attempt(
                    cur, attempt_id, row_d["task_id"], row_d.get("org_id") or "default-org",
                    worker_id, new_fence, now, lease_expires_at,
                )
                _append_outbox(
                    cur,
                    row_d["task_id"],
                    row_d.get("org_id") or "default-org",
                    "TASK_CLAIMED",
                    {
                        "task_id": row_d["task_id"],
                        "worker_id": worker_id,
                        "attempt_id": attempt_id,
                        "fencing_token": new_fence,
                        "lease_expires_at": lease_expires_at,
                    },
                    now=now,
                )

                cur.execute("SELECT * FROM tasks WHERE task_id = ?", (row_d["task_id"],))
                claimed = cur.fetchone()
                if not claimed:
                    return None
                hydrated = Database._hydrate_task_row(claimed)
                if allocated_gpu_uuids:
                    hydrated["allocated_gpu_uuids"] = allocated_gpu_uuids
                return hydrated

        return None

    @staticmethod
    def renew_task_lease(
        task_id: str,
        worker_id: str,
        attempt_id: Optional[str] = None,
        fencing_token: Optional[int] = None,
        lease_ttl: float = DEFAULT_LEASE_TTL_SECONDS,
    ) -> bool:
        """
        Renews an active task lease ONLY if the caller holds the current lease_owner
        and matching fencing_token/attempt_id. Rejects stale or unauthorized renewals.
        """
        now = time.time()
        new_expiry = now + lease_ttl
        with db_transaction(immediate=True) as (conn, cur):
            query = """
                UPDATE tasks
                SET lease_expires_at = ?, heartbeat_at = ?
                WHERE task_id = ? AND status = 'RUNNING' AND lease_owner = ?
            """
            params: list[Any] = [new_expiry, now, task_id, worker_id]
            if fencing_token is not None:
                query += " AND fencing_token = ?"
                params.append(int(fencing_token))
            if attempt_id:
                query += " AND attempt_id = ?"
                params.append(attempt_id)

            cur.execute(query, tuple(params))
            if cur.rowcount == 0:
                return False

            if attempt_id:
                cur.execute(
                    "UPDATE task_attempts SET lease_expires_at = ?, heartbeat_at = ? WHERE attempt_id = ? AND status = 'RUNNING'",
                    (new_expiry, now, attempt_id),
                )
            return True

    @staticmethod
    def renew_worker_leases(worker_id: str, lease_ttl: float = DEFAULT_LEASE_TTL_SECONDS) -> int:
        """Renews all active leases currently owned by `worker_id` upon worker heartbeat."""
        now = time.time()
        new_expiry = now + lease_ttl
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                UPDATE tasks
                SET lease_expires_at = ?, heartbeat_at = ?
                WHERE status = 'RUNNING' AND lease_owner = ?
                """,
                (new_expiry, now, worker_id),
            )
            updated = cur.rowcount
            cur.execute(
                "UPDATE workers_state SET last_heartbeat = ?, status = 'ONLINE' WHERE worker_id = ?",
                (now, worker_id),
            )
            return updated

    @staticmethod
    def complete_task_attempt(
        task_id: str,
        worker_id: str,
        result_b64: str,
        result_json: Optional[str] = None,
        attempt_id: Optional[str] = None,
        fencing_token: Optional[int] = None,
    ) -> dict:
        """
        Atomically completes a RUNNING task ONLY if `worker_id` holds the active lease
        and (if provided) `fencing_token` and `attempt_id` match.
        Returns {"accepted": bool, "reason": str, "task": Optional[dict]}.
        """
        from .database import Database

        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT * FROM tasks WHERE task_id = ?" + (" FOR UPDATE" if conn.is_postgres else ""), (task_id,))
            row = cur.fetchone()
            if not row:
                return {"accepted": False, "reason": "task_not_found", "task": None}

            t = dict(row)
            if t["status"] != "RUNNING":
                return {"accepted": False, "reason": f"stale_status_{t['status']}", "task": None}
            if t.get("lease_owner") and t["lease_owner"] != worker_id:
                return {"accepted": False, "reason": "unauthorized_worker", "task": None}
            if fencing_token is not None and int(t.get("fencing_token") or 0) != int(fencing_token):
                return {"accepted": False, "reason": "fencing_token_mismatch", "task": None}
            if attempt_id and t.get("attempt_id") and t["attempt_id"] != attempt_id:
                return {"accepted": False, "reason": "attempt_id_mismatch", "task": None}

            cur.execute(
                """
                UPDATE tasks
                SET status = 'COMPLETED',
                    completed_at = ?,
                    result_b64 = ?,
                    result_json = COALESCE(?, result_json),
                    lease_expires_at = NULL
                WHERE task_id = ? AND status = 'RUNNING' AND fencing_token = ?
                """,
                (now, result_b64, result_json, task_id, int(t.get("fencing_token") or 0)),
            )
            if cur.rowcount == 0:
                return {"accepted": False, "reason": "concurrent_state_change", "task": None}

            cur.execute("UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?", (now, task_id))

            if t.get("attempt_id"):
                cur.execute(
                    "UPDATE task_attempts SET status = 'COMPLETED', completed_at = ? WHERE attempt_id = ?",
                    (now, t["attempt_id"]),
                )

            _append_outbox(
                cur,
                task_id,
                t.get("org_id") or "default-org",
                "TASK_COMPLETED",
                {"task_id": task_id, "worker_id": worker_id, "fencing_token": int(t.get("fencing_token") or 0)},
                now=now,
            )

            cur.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
            hydrated = Database._hydrate_task_row(cur.fetchone())
            return {"accepted": True, "reason": "ok", "task": hydrated}

    @staticmethod
    def fail_task_attempt(
        task_id: str,
        worker_id: str,
        error: str,
        debug_context: Optional[Dict[str, Any]] = None,
        attempt_id: Optional[str] = None,
        fencing_token: Optional[int] = None,
    ) -> dict:
        """
        Atomically handles a worker failure report with fencing checks.
        Schedules exponential backoff + jitter retry if retries remain, otherwise
        marks FAILED and records in dead_letter_tasks.
        """
        from .database import Database

        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT * FROM tasks WHERE task_id = ?" + (" FOR UPDATE" if conn.is_postgres else ""), (task_id,))
            row = cur.fetchone()
            if not row:
                return {"accepted": False, "reason": "task_not_found", "action": "rejected", "task": None}

            t = dict(row)
            if t["status"] != "RUNNING":
                return {"accepted": False, "reason": f"stale_status_{t['status']}", "action": "rejected", "task": None}
            if t.get("lease_owner") and t["lease_owner"] != worker_id:
                return {"accepted": False, "reason": "unauthorized_worker", "action": "rejected", "task": None}
            if fencing_token is not None and int(t.get("fencing_token") or 0) != int(fencing_token):
                return {"accepted": False, "reason": "fencing_token_mismatch", "action": "rejected", "task": None}
            if attempt_id and t.get("attempt_id") and t["attempt_id"] != attempt_id:
                return {"accepted": False, "reason": "attempt_id_mismatch", "action": "rejected", "task": None}

            if t.get("attempt_id"):
                cur.execute(
                    "UPDATE task_attempts SET status = 'FAILED', completed_at = ?, error = ? WHERE attempt_id = ?",
                    (now, error, t["attempt_id"]),
                )

            retries_rem = int(t.get("retries_remaining") or 0)
            dbg_json = json.dumps(debug_context) if debug_context is not None else t.get("debug_context")

            if retries_rem > 0:
                new_retry_count = int(t.get("retry_count") or 0) + 1
                base_backoff = float(t.get("retry_backoff") or 2.0)
                raw_delay = min(DEFAULT_RETRY_MAX_BACKOFF, base_backoff ** (new_retry_count - 1))
                jittered_delay = round(raw_delay * random.uniform(0.75, 1.25), 3)
                next_retry_at = now + jittered_delay

                cur.execute(
                    """
                    UPDATE tasks
                    SET status = 'QUEUED',
                        worker_id = NULL,
                        lease_owner = NULL,
                        attempt_id = NULL,
                        lease_expires_at = NULL,
                        started_at = NULL,
                        retries_remaining = ?,
                        retry_count = ?,
                        next_retry_at = ?,
                        debug_context = ?
                    WHERE task_id = ? AND status = 'RUNNING' AND fencing_token = ?
                    """,
                    (
                        retries_rem - 1,
                        new_retry_count,
                        next_retry_at,
                        dbg_json,
                        task_id,
                        int(t.get("fencing_token") or 0),
                    ),
                )
                if cur.rowcount == 0:
                    return {"accepted": False, "reason": "concurrent_state_change", "action": "rejected", "task": None}

                cur.execute("UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?", (now, task_id))

                _append_outbox(
                    cur,
                    task_id,
                    t.get("org_id") or "default-org",
                    "TASK_RETRY_SCHEDULED",
                    {"task_id": task_id, "retry_count": new_retry_count, "delay_seconds": jittered_delay},
                    now=now,
                )
                cur.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
                return {
                    "accepted": True,
                    "reason": "ok",
                    "action": "requeued",
                    "delay_seconds": jittered_delay,
                    "task": Database._hydrate_task_row(cur.fetchone()),
                }

            # Exhausted retries -> FAILED + Dead-letter queue
            cur.execute(
                """
                UPDATE tasks
                SET status = 'FAILED',
                    completed_at = ?,
                    error = ?,
                    debug_context = ?,
                    lease_expires_at = NULL,
                    dead_lettered = 1,
                    dead_letter_reason = ?
                WHERE task_id = ? AND status = 'RUNNING' AND fencing_token = ?
                """,
                (now, error, dbg_json, error, task_id, int(t.get("fencing_token") or 0)),
            )
            if cur.rowcount == 0:
                return {"accepted": False, "reason": "concurrent_state_change", "action": "rejected", "task": None}

            cur.execute("UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?", (now, task_id))

            _record_dead_letter(cur, t, error, now)
            _append_outbox(
                cur,
                task_id,
                t.get("org_id") or "default-org",
                "TASK_DEAD_LETTERED",
                {"task_id": task_id, "error": error},
                now=now,
            )
            cur.execute("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
            return {
                "accepted": True,
                "reason": "ok",
                "action": "failed",
                "task": Database._hydrate_task_row(cur.fetchone()),
            }

    @staticmethod
    def reclaim_expired_leases(
        now: Optional[float] = None, *, worker_id: Optional[str] = None,
        live_attempts: Optional[dict] = None, disconnect: bool = False,
    ) -> dict:
        """
        Finds all RUNNING tasks whose lease_expires_at < now, fences out the stale owner,
        and either re-queues them (with bounded recovery & backoff) or moves them to DLQ.
        Works independently of in-memory state (survives control-plane restarts).
        """
        from .database import WEB_REQUEST_INVOCATION_MODES, Database

        ts = now if now is not None else time.time()
        requeued: List[dict] = []
        failed: List[dict] = []

        with db_transaction(immediate=True) as (conn, cur):
            condition = "lease_expires_at < ?"
            params = (ts,)
            kept = 0
            if worker_id is not None:
                from .ha_coordinator import HACoordinator

                if live_attempts is None:
                    raise ValueError("Reconciliation requires an attempt inventory")
                lock = " FOR UPDATE" if conn.is_postgres else ""
                cur.execute("SELECT control_plane_node_id FROM workers_state WHERE worker_id = ?" + lock, (worker_id,))
                owner = cur.fetchone()
                if not owner or owner["control_plane_node_id"] != HACoordinator.get_node_id():
                    return {"requeued": [], "failed": [], "kept": 0}
                if disconnect:
                    cur.execute("UPDATE workers_state SET status = 'OFFLINE', active_tasks = 0, cpu_used = 0, "
                                "ram_used_gb = 0, gpu_used = 0 WHERE worker_id = ?", (worker_id,))
                condition = "lease_owner = ?"
                params = (worker_id,)
            lock = (" FOR UPDATE SKIP LOCKED" if worker_id is None else " FOR UPDATE") if conn.is_postgres else ""
            cur.execute(
                "SELECT * FROM tasks WHERE status = 'RUNNING' AND COALESCE(app_name, '') != 'hosting.deploy' "
                "AND " + condition + " ORDER BY task_id" + lock, params,
            )
            expired_rows = [dict(r) for r in cur.fetchall()]
            for t in expired_rows:
                if (worker_id is not None and t.get("attempt_id")
                        and live_attempts.get(t["attempt_id"]) == t["fencing_token"]
                        and (t["lease_expires_at"] or 0) > ts):
                    kept += 1
                    continue
                tid = t["task_id"]
                fence = int(t.get("fencing_token") or 0)
                has_payload = bool(t.get("payload_b64"))
                rec_cnt = int(t.get("worker_recovery_count") or 0)
                max_rec = int(t.get("max_worker_recoveries") if t.get("max_worker_recoveries") is not None else 2)

                if t.get("attempt_id"):
                    cur.execute(
                        "UPDATE task_attempts SET status = 'LEASE_EXPIRED', completed_at = ?, error = 'Lease expired' WHERE attempt_id = ? AND status = 'RUNNING'",
                        (ts, t["attempt_id"]),
                    )

                try:
                    inv_mode = (json.loads(t.get("invocation_json") or "null") or {}).get("mode")
                except (TypeError, ValueError):
                    inv_mode = None
                is_sync_request = inv_mode in WEB_REQUEST_INVOCATION_MODES

                if has_payload and rec_cnt < max_rec and not is_sync_request:
                    next_retry = None if worker_id is not None or rec_cnt == 0 else ts + round(min(30.0, (1.5 ** rec_cnt)) * random.uniform(0.8, 1.2), 3)
                    cur.execute(
                        """
                        UPDATE tasks
                        SET status = 'QUEUED',
                            worker_id = NULL,
                            lease_owner = NULL,
                            attempt_id = NULL,
                            lease_expires_at = NULL,
                            started_at = NULL,
                            worker_recovery_count = ?,
                            next_retry_at = ?
                        WHERE task_id = ? AND status = 'RUNNING' AND fencing_token = ?
                        """,
                        (rec_cnt + 1, next_retry, tid, fence),
                    )
                    if cur.rowcount > 0:
                        cur.execute("UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?", (ts, tid))
                        _append_outbox(
                            cur,
                            tid,
                            t.get("org_id") or "default-org",
                            "TASK_LEASE_RECLAIMED",
                            {"task_id": tid, "old_worker": t.get("lease_owner"), "fencing_token": fence},
                            now=ts,
                        )
                        cur.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,))
                        requeued.append(Database._hydrate_task_row(cur.fetchone()))
                else:
                    if is_sync_request:
                        reason = "Lease expired on a synchronous request; its caller is gone, so it is not re-run"
                    elif has_payload:
                        reason = f"Lease expired on worker '{t.get('lease_owner')}'; recovery budget ({max_rec}) exhausted"
                    else:
                        reason = "Lease expired and task payload missing"
                    cur.execute(
                        """
                        UPDATE tasks
                        SET status = 'FAILED',
                            worker_id = NULL,
                            lease_owner = NULL,
                            lease_expires_at = NULL,
                            completed_at = ?,
                            error = ?,
                            dead_lettered = 1,
                            dead_letter_reason = ?
                        WHERE task_id = ? AND status = 'RUNNING' AND fencing_token = ?
                        """,
                        (ts, reason, reason, tid, fence),
                    )
                    if cur.rowcount > 0:
                        cur.execute("UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?", (ts, tid))
                        _record_dead_letter(cur, t, reason, ts)
                        _append_outbox(
                            cur,
                            tid,
                            t.get("org_id") or "default-org",
                            "TASK_DEAD_LETTERED",
                            {"task_id": tid, "reason": reason},
                            now=ts,
                        )
                        cur.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,))
                        failed.append(Database._hydrate_task_row(cur.fetchone()))

        result = {"requeued": requeued, "failed": failed}
        if worker_id is not None:
            result["kept"] = kept
        return result

    @staticmethod
    def enforce_task_deadlines(now: Optional[float] = None) -> List[dict]:
        """Fails any QUEUED or RUNNING tasks that have exceeded their `deadline_at`."""
        from .database import Database

        ts = now if now is not None else time.time()
        expired_tasks: List[dict] = []
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                SELECT * FROM tasks
                WHERE status IN ('QUEUED', 'RUNNING')
                  AND deadline_at IS NOT NULL
                  AND deadline_at <= ?
                ORDER BY task_id
                """ + (" FOR UPDATE SKIP LOCKED" if conn.is_postgres else ""),
                (ts,),
            )
            for row in cur.fetchall():
                t = dict(row)
                tid = t["task_id"]
                reason = "Task execution deadline exceeded"
                cur.execute(
                    """
                    UPDATE tasks
                    SET status = 'FAILED',
                        completed_at = ?,
                        error = ?,
                        lease_owner = NULL,
                        lease_expires_at = NULL,
                        dead_lettered = 1,
                        dead_letter_reason = ?
                    WHERE task_id = ? AND status IN ('QUEUED', 'RUNNING')
                    """,
                    (ts, reason, reason, tid),
                )
                if cur.rowcount > 0:
                    cur.execute("UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?", (ts, tid))
                    if t.get("attempt_id"):
                        cur.execute(
                            "UPDATE task_attempts SET status = 'FAILED', completed_at = ?, error = ? WHERE attempt_id = ? AND status = 'RUNNING'",
                            (ts, reason, t["attempt_id"]),
                        )
                    _record_dead_letter(cur, t, reason, ts)
                    _append_outbox(cur, tid, t.get("org_id") or "default-org", "TASK_DEADLINE_EXCEEDED", {"task_id": tid}, now=ts)
                    cur.execute("SELECT * FROM tasks WHERE task_id = ?", (tid,))
                    expired_tasks.append(Database._hydrate_task_row(cur.fetchone()))
        return expired_tasks

    @staticmethod
    def cancel_task_durable(task_id: str, org_id: Optional[str] = None) -> dict:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            query = "SELECT * FROM tasks WHERE task_id = ?"
            params: list[Any] = [task_id]
            if org_id:
                query += " AND org_id = ?"
                params.append(org_id)
            if conn.is_postgres:
                query += " FOR UPDATE"
            cur.execute(query, tuple(params))
            row = cur.fetchone()
            if not row:
                return {"cancelled": False, "reason": "not_found"}
            t = dict(row)
            if t["status"] in ("COMPLETED", "FAILED", "CANCELED"):
                return {"cancelled": False, "reason": f"already_{t['status']}"}
            cur.execute(
                """
                UPDATE tasks
                SET status = 'CANCELED',
                    completed_at = ?,
                    error = 'Cancelled by user',
                    lease_owner = NULL,
                    lease_expires_at = NULL
                WHERE task_id = ? AND status IN ('QUEUED', 'RUNNING')
                """,
                (now, task_id),
            )
            if cur.rowcount != 1:
                return {"cancelled": False, "reason": "concurrent_state_change"}
            cur.execute("UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?", (now, task_id))
            if t.get("attempt_id"):
                cur.execute(
                    "UPDATE task_attempts SET status = 'CANCELED', completed_at = ? WHERE attempt_id = ? AND status = 'RUNNING'",
                    (now, t["attempt_id"]),
                )
            _append_outbox(cur, task_id, t.get("org_id") or "default-org", "TASK_CANCELED", {"task_id": task_id}, now=now)
            return {"cancelled": True, "worker_id": t.get("worker_id"), "completed_at": now, "was_running": t["status"] == "RUNNING"}

    @staticmethod
    def list_dead_letter_tasks(org_id: Optional[str] = None, limit: int = 100) -> List[dict]:
        conn = get_db()
        cur = conn.cursor()
        try:
            if org_id:
                cur.execute(
                    "SELECT * FROM dead_letter_tasks WHERE org_id = ? ORDER BY failed_at DESC LIMIT ?",
                    (org_id, limit),
                )
            else:
                cur.execute("SELECT * FROM dead_letter_tasks ORDER BY failed_at DESC LIMIT ?", (limit,))
            return [dict(r) for r in cur.fetchall()]
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def requeue_dead_letter_task(task_id: str, org_id: Optional[str] = None) -> bool:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            query = "SELECT * FROM dead_letter_tasks WHERE task_id = ?"
            params: list[Any] = [task_id]
            if org_id:
                query += " AND org_id = ?"
                params.append(org_id)
            cur.execute(query, tuple(params))
            dlq = cur.fetchone()
            if not dlq:
                return False
            cur.execute(
                """
                UPDATE tasks
                SET status = 'QUEUED',
                    worker_id = NULL,
                    lease_owner = NULL,
                    attempt_id = NULL,
                    lease_expires_at = NULL,
                    completed_at = NULL,
                    error = NULL,
                    dead_lettered = 0,
                    dead_letter_reason = NULL,
                    worker_recovery_count = 0,
                    next_retry_at = NULL
                WHERE task_id = ? AND status = 'FAILED' AND dead_lettered = 1
                """,
                (task_id,),
            )
            if cur.rowcount != 1:
                return False
            cur.execute("DELETE FROM dead_letter_tasks WHERE task_id = ?", (task_id,))
            _append_outbox(cur, task_id, dlq["org_id"], "TASK_REQUEUED_FROM_DLQ", {"task_id": task_id}, now=now)
            return True

    @staticmethod
    def fetch_pending_outbox(limit: int = 50) -> List[dict]:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT * FROM task_outbox WHERE status = 'PENDING' ORDER BY id ASC LIMIT ?",
                (limit,),
            )
            return [dict(r) for r in cur.fetchall()]
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def mark_outbox_delivered(outbox_id: int) -> None:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE task_outbox SET status = 'DELIVERED', delivered_at = ?, attempts = attempts + 1 WHERE id = ?",
                (now, outbox_id),
            )

    @staticmethod
    def purge_expired_tasks_and_logs(retention_days: float = 30.0, max_logs_per_task: int = 1000) -> dict:
        """Applies configurable retention & bounded log trimming."""
        cutoff = time.time() - (retention_days * 86400.0)
        trimmed = 0
        deleted_tasks = 0
        deleted_outbox = 0
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "DELETE FROM task_outbox WHERE status = 'DELIVERED' AND delivered_at IS NOT NULL AND delivered_at < ?",
                (cutoff,),
            )
            deleted_outbox = cur.rowcount

            cur.execute(
                "SELECT task_id FROM tasks WHERE status IN ('COMPLETED', 'FAILED', 'CANCELED') AND completed_at IS NOT NULL AND completed_at < ?",
                (cutoff,),
            )
            old_ids = [r["task_id"] for r in cur.fetchall()]
            for tid in old_ids:
                cur.execute("DELETE FROM task_attempts WHERE task_id = ?", (tid,))
                cur.execute("DELETE FROM tasks WHERE task_id = ?", (tid,))
                deleted_tasks += cur.rowcount

            cur.execute("SELECT task_id, logs FROM tasks WHERE logs IS NOT NULL")
            for row in cur.fetchall():
                try:
                    logs_list = json.loads(row["logs"])
                    if isinstance(logs_list, list) and len(logs_list) > max_logs_per_task:
                        cur.execute(
                            "UPDATE tasks SET logs = ? WHERE task_id = ?",
                            (json.dumps(logs_list[-max_logs_per_task:]), row["task_id"]),
                        )
                        trimmed += 1
                except ValueError:
                    log.warning("Task %s has unreadable stored logs; leaving them untrimmed", row["task_id"])
        return {"deleted_tasks": deleted_tasks, "deleted_outbox": deleted_outbox, "trimmed_logs": trimmed}

    @staticmethod
    def backup_database(dest_path: str) -> dict:
        """Creates a consistent backup of either SQLite or PostgreSQL and records it."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        db_url = get_database_url()
        now = time.time()
        backup_id = f"bkp_{uuid.uuid4().hex[:12]}"

        # Keep the last complete snapshot intact until its replacement is durable.
        with tempfile.TemporaryDirectory(dir=dest.parent) as directory:
            staged = Path(directory) / "snapshot"
            if is_postgres(db_url):
                pg_dump = shutil.which("pg_dump")
                if not pg_dump:
                    raise RuntimeError("pg_dump binary not found on PATH")
                res = subprocess.run(
                    [pg_dump, "--format=custom", f"--file={staged}", db_url],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if res.returncode != 0:
                    raise RuntimeError(f"pg_dump failed: {res.stderr.strip()}")
                backend = "postgres"
            else:
                source = Path(config.DB_PATH).resolve()
                if dest.resolve() == source:
                    raise ValueError("Backup destination must differ from the running database")
                with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True)) as src_conn, \
                        closing(sqlite3.connect(staged)) as dst_conn:
                    src_conn.backup(dst_conn)
                backend = "sqlite"

            staged.chmod(0o600)
            with staged.open("rb") as snapshot:
                size_bytes = os.fstat(snapshot.fileno()).st_size
                if size_bytes == 0:
                    raise RuntimeError("Database backup is empty")
            from .storage import publish_file
            publish_file(staged, dest)

        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO backup_history (backup_id, backend, path, size_bytes, verified, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (backup_id, backend, str(dest), size_bytes, now),
            )
        return {"backup_id": backup_id, "backend": backend, "path": str(dest), "size_bytes": size_bytes}

    @staticmethod
    def restore_database(src_path: str, target_db_url: Optional[str] = None) -> dict:
        """Restores a SQLite or PostgreSQL backup to the configured or target database."""
        src = Path(src_path)
        if not src.exists():
            raise FileNotFoundError(f"Backup file not found: {src}")
        if target_db_url is not None and not target_db_url.strip():
            raise ValueError("Restore target must not be empty")
        db_url = target_db_url if target_db_url is not None else get_database_url()
        if is_postgres(db_url):
            pg_restore = shutil.which("pg_restore")
            if not pg_restore:
                raise RuntimeError("pg_restore binary not found on PATH")
            res = subprocess.run(
                [pg_restore, "--single-transaction", "--exit-on-error", "--clean", "--if-exists", "--no-owner", f"--dbname={db_url}", str(src)],
                capture_output=True,
                text=True,
                check=False,
            )
            if res.returncode != 0:
                raise RuntimeError(f"pg_restore failed: {res.stderr.strip()}")
            return {"backend": "postgres", "restored_from": str(src)}

        target_path = Path(target_db_url) if target_db_url else Path(config.DB_PATH)
        src_conn = sqlite3.connect(str(src))
        dst_conn = sqlite3.connect(str(target_path))
        try:
            src_conn.backup(dst_conn)
        finally:
            dst_conn.close()
            src_conn.close()
        return {"backend": "sqlite", "restored_from": str(src), "target": str(target_path)}


class PersistentWorkflowEngine:
    """Durable PostgreSQL/SQLite-backed DAG workflow execution & step recovery."""

    @staticmethod
    def _validate_dag(steps: list[dict]) -> None:
        if not isinstance(steps, list) or not steps:
            raise ValueError("A workflow requires a non-empty list of steps")
        graph = {}
        for step in steps:
            if not isinstance(step, dict):
                raise ValueError("Each workflow step must be an object")
            sid = step.get("step_id")
            if not isinstance(sid, str) or not sid.strip() or sid in graph:
                raise ValueError("Workflow steps must have unique non-empty step_id values")
            action = step.get("action")
            if not isinstance(action, str) or not action.strip():
                raise ValueError(f"Step '{sid}' requires an action")
            deps = step.get("depends_on", [])
            if not isinstance(deps, list) or not all(isinstance(d, str) for d in deps):
                raise ValueError(f"Step '{sid}' requires a list of dependency IDs")
            retries = step.get("max_retries", 2)
            if type(retries) is not int or not 0 <= retries <= 2147483647:
                raise ValueError(f"Step '{sid}' requires a non-negative integer retry limit")
            graph[sid] = deps
        for sid, deps in graph.items():
            for dep in deps:
                if dep not in graph:
                    raise ValueError(f"Step '{sid}' depends on unknown step '{dep}'")
        try:
            TopologicalSorter(graph).prepare()
        except CycleError as exc:
            raise ValueError("Cycle detected in workflow DAG") from exc

    @classmethod
    def create_run(cls, org_id: str, workflow_name: str, steps: list[dict], payload: Optional[dict] = None) -> dict:
        cls._validate_dag(steps)
        run_id = f"wfr_{uuid.uuid4().hex[:16]}"
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO dag_workflow_runs (run_id, org_id, workflow_name, status, payload_json, created_at, updated_at)
                VALUES (?, ?, ?, 'RUNNING', ?, ?, ?)
                """,
                (run_id, org_id, workflow_name, json.dumps(payload or {}), now, now),
            )
            for step in steps:
                cur.execute(
                    """
                    INSERT INTO dag_workflow_steps
                        (run_id, step_id, org_id, action, depends_on_json, payload_json, status, attempt, max_retries)
                    VALUES (?, ?, ?, ?, ?, ?, 'PENDING', 0, ?)
                    """,
                    (
                        run_id,
                        step["step_id"],
                        org_id,
                        step["action"],
                        json.dumps(list(step.get("depends_on") or [])),
                        json.dumps(step.get("payload") or {}),
                        int(step.get("max_retries", 2)),
                    ),
                )
        return cls.get_run(run_id, org_id) or {"run_id": run_id}

    @staticmethod
    def _lock_running_run(conn, cur, run_id: str, org_id: str) -> bool:
        query = "SELECT status FROM dag_workflow_runs WHERE run_id = ? AND org_id = ?"
        if conn.is_postgres:
            query += " FOR UPDATE"
        cur.execute(query, (run_id, org_id))
        run = cur.fetchone()
        return bool(run and run["status"] == "RUNNING")

    @staticmethod
    def claim_ready_steps(run_id: str, org_id: str, worker_id: str) -> list[dict]:
        now = time.time()
        claimed: list[dict] = []
        with db_transaction(immediate=True) as (conn, cur):
            if not PersistentWorkflowEngine._lock_running_run(conn, cur, run_id, org_id):
                return []
            cur.execute(
                """
                SELECT step_id, action, depends_on_json, payload_json, status, attempt, max_retries
                FROM dag_workflow_steps
                WHERE run_id = ? AND org_id = ?
                """,
                (run_id, org_id),
            )
            rows = [dict(r) for r in cur.fetchall()]
            completed_ids = {r["step_id"] for r in rows if r["status"] == "COMPLETED"}
            for r in rows:
                if r["status"] != "PENDING":
                    continue
                deps = json.loads(r["depends_on_json"] or "[]")
                if all(d in completed_ids for d in deps):
                    new_attempt = int(r["attempt"] or 0) + 1
                    cur.execute(
                        """
                        UPDATE dag_workflow_steps
                        SET status = 'RUNNING', worker_id = ?, attempt = ?, started_at = ?
                        WHERE run_id = ? AND step_id = ? AND status = 'PENDING'
                        """,
                        (worker_id, new_attempt, now, run_id, r["step_id"]),
                    )
                    if cur.rowcount == 1:
                        claimed.append({
                            "step_id": r["step_id"],
                            "action": r["action"],
                            "payload": json.loads(r["payload_json"] or "{}"),
                            "attempt": new_attempt,
                        })
        return claimed

    @classmethod
    def complete_step(
        cls, run_id: str, step_id: str, org_id: str, output: Optional[dict] = None, *, worker_id: str, attempt: int,
    ) -> dict:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            if not cls._lock_running_run(conn, cur, run_id, org_id):
                raise KeyError(f"Workflow run not active: {run_id}")
            cur.execute(
                """
                UPDATE dag_workflow_steps
                SET status = 'COMPLETED', output_json = ?, completed_at = ?
                WHERE run_id = ? AND step_id = ? AND org_id = ? AND status = 'RUNNING'
                    AND worker_id = ? AND attempt = ?
                """,
                (json.dumps(output or {}), now, run_id, step_id, org_id, worker_id, attempt),
            )
            if cur.rowcount == 0:
                raise KeyError(f"Workflow step not active: {run_id}/{step_id}")
            cur.execute(
                "SELECT COUNT(*) AS remaining FROM dag_workflow_steps WHERE run_id = ? AND status != 'COMPLETED'",
                (run_id,),
            )
            row_rem = cur.fetchone()
            remaining = int(row_rem["remaining"]) if row_rem else 1
            if remaining == 0:
                cur.execute(
                    "UPDATE dag_workflow_runs SET status = 'COMPLETED', updated_at = ?, completed_at = ? WHERE run_id = ?",
                    (now, now, run_id),
                )
            else:
                cur.execute("UPDATE dag_workflow_runs SET updated_at = ? WHERE run_id = ?", (now, run_id))
        return cls.get_run(run_id, org_id) or {"run_id": run_id}

    @classmethod
    def fail_step(cls, run_id: str, step_id: str, org_id: str, error: str, *, worker_id: str, attempt: int) -> dict:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            if not cls._lock_running_run(conn, cur, run_id, org_id):
                raise KeyError(f"Workflow run not active: {run_id}")
            cur.execute(
                """
                SELECT max_retries FROM dag_workflow_steps
                WHERE run_id = ? AND step_id = ? AND org_id = ? AND status = 'RUNNING'
                    AND worker_id = ? AND attempt = ?
                """,
                (run_id, step_id, org_id, worker_id, attempt),
            )
            row = cur.fetchone()
            if not row:
                raise KeyError(f"Workflow step not found: {run_id}/{step_id}")
            if attempt <= int(row["max_retries"] or 0):
                cur.execute(
                    """
                    UPDATE dag_workflow_steps
                    SET status = 'PENDING', worker_id = NULL, error = ?
                    WHERE run_id = ? AND step_id = ? AND org_id = ?
                    """,
                    (error[:500], run_id, step_id, org_id),
                )
                cur.execute("UPDATE dag_workflow_runs SET updated_at = ? WHERE run_id = ?", (now, run_id))
            else:
                cur.execute(
                    """
                    UPDATE dag_workflow_steps
                    SET status = 'FAILED', error = ?, completed_at = ?
                    WHERE run_id = ? AND step_id = ? AND org_id = ?
                    """,
                    (error[:500], now, run_id, step_id, org_id),
                )
                cur.execute(
                    "UPDATE dag_workflow_runs SET status = 'FAILED', error = ?, updated_at = ?, completed_at = ? WHERE run_id = ?",
                    (error[:500], now, now, run_id),
                )
        return cls.get_run(run_id, org_id) or {"run_id": run_id}

    @classmethod
    def recover_interrupted_runs(cls, org_id: Optional[str] = None) -> int:
        """Requeue interrupted attempts under the same run lock as completion."""
        now = time.time()
        recovered = 0
        with db_transaction(immediate=True) as (conn, cur):
            clauses = ["status = 'RUNNING'", "(started_at IS NULL OR started_at <= ?)"]
            params = [now]
            if org_id is not None:
                clauses.append("org_id = ?")
                params.append(org_id)
            cur.execute(
                f"""
                SELECT run_id, step_id, org_id, attempt, max_retries FROM dag_workflow_steps
                WHERE {' AND '.join(clauses)} ORDER BY run_id, step_id
                """,
                params,
            )
            for row in cur.fetchall():
                run_id, tenant, step_id = row["run_id"], row["org_id"], row["step_id"]
                if not cls._lock_running_run(conn, cur, run_id, tenant):
                    continue
                exhausted = int(row["attempt"]) > int(row["max_retries"])
                status = "FAILED" if exhausted else "PENDING"
                cur.execute(
                    """
                    UPDATE dag_workflow_steps SET status = ?, worker_id = NULL, started_at = NULL,
                        error = ?, completed_at = ?
                    WHERE run_id = ? AND step_id = ? AND org_id = ? AND status = 'RUNNING' AND attempt = ?
                    """,
                    (status, "interrupted_retries_exhausted" if exhausted else None, now if exhausted else None,
                     run_id, step_id, tenant, row["attempt"]),
                )
                if cur.rowcount != 1:
                    continue
                recovered += 1
                if exhausted:
                    cur.execute(
                        """
                        UPDATE dag_workflow_runs SET status = 'FAILED', error = 'interrupted_retries_exhausted',
                            updated_at = ?, completed_at = ? WHERE run_id = ? AND org_id = ?
                        """,
                        (now, now, run_id, tenant),
                    )
                else:
                    cur.execute("UPDATE dag_workflow_runs SET updated_at = ? WHERE run_id = ? AND org_id = ?",
                                (now, run_id, tenant))
        return recovered

    @staticmethod
    def get_run(run_id: str, org_id: str) -> Optional[dict]:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM dag_workflow_runs WHERE run_id = ? AND org_id = ?", (run_id, org_id))
            run = cur.fetchone()
            if not run:
                return None
            cur.execute(
                "SELECT step_id, action, depends_on_json, payload_json, output_json, status, worker_id, attempt, max_retries, error FROM dag_workflow_steps WHERE run_id = ? ORDER BY step_id ASC",
                (run_id,),
            )
            steps = [dict(r) for r in cur.fetchall()]
            out = dict(run)
            out["steps"] = steps
            return out
        finally:
            cur.close()
            conn.close()
