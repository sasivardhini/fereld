"""Task records, attempts and recovery after a restart."""

from __future__ import annotations

import json
import logging
import os
import socket
import time
from contextlib import closing
from typing import List, Optional

from .db_backend import db_transaction, get_db
from .security import (
    decrypt_task_env,
    decrypt_task_secrets,
    encrypt_task_env,
    encrypt_task_secrets,
)

log = logging.getLogger("fereld.database")


# Invocation modes of synchronous requests (web endpoints and the OpenAI-compatible gateway):
# the HTTP/WebSocket caller waits on one control-plane process and cannot outlive it, so these
# tasks are never re-run after that process goes away.
WEB_REQUEST_INVOCATION_MODES = ("web", "asgi_http", "asgi_ws", "llm")

# Extra time past the request timeout before another control plane may treat the request as orphaned.
SYNC_REQUEST_LEASE_GRACE_S = 60.0

def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (OSError, ValueError):
        return False
    return True

def stamp_sync_request(task, timeout_s: Optional[float] = None, now: Optional[float] = None):
    """Marks a synchronous request task as owned by this control-plane process until its timeout.

    Startup recovery on another control-plane instance leaves the task alone while the lease is
    live; once it lapses, the expired-lease reaper fails it instead of re-running it.
    """
    ts = now if now is not None else time.time()
    inv = dict(task.invocation or {})
    inv["control_plane"] = {"host": socket.gethostname(), "pid": os.getpid()}
    task.invocation = inv
    task.lease_expires_at = ts + float(timeout_s if timeout_s is not None else (task.timeout or 300)) + SYNC_REQUEST_LEASE_GRACE_S
    return task

def sync_request_owner_alive(task: dict, now: Optional[float] = None) -> bool:
    """True while a synchronous request may still have a live caller on another control plane."""
    ts = now if now is not None else time.time()
    lease_exp = task.get("lease_expires_at")
    owner = (task.get("invocation") or {}).get("control_plane") or {}
    if not owner or lease_exp is None or float(lease_exp) <= ts:
        return False
    if owner.get("host") == socket.gethostname():
        try:
            pid = int(owner.get("pid"))
        except (TypeError, ValueError):
            return False
        return pid != os.getpid() and _pid_alive(pid)
    return True


class TaskStore:
    @staticmethod
    def insert_running_attempt(cursor, attempt_id, task_id, org_id, worker_id, fence, now, expires_at):
        cursor.execute("""
            INSERT INTO task_attempts (
                attempt_id, task_id, org_id, worker_id, fencing_token,
                status, claimed_at, lease_expires_at, heartbeat_at
            ) VALUES (?, ?, ?, ?, ?, 'RUNNING', ?, ?, ?)
        """, (attempt_id, task_id, org_id, worker_id, fence, now, expires_at, now))

    @classmethod
    def save_task(cls, task: dict):
        gpu_val = task.get("gpu")
        if isinstance(gpu_val, bool):
            gpu_str = "1" if gpu_val else "0"
        elif gpu_val:
            gpu_str = str(gpu_val)
        else:
            gpu_str = "0"

        with db_transaction(immediate=True) as (_, cursor):
            cls._write_task(cursor, task, gpu_str)
            if task.get("status") == "RUNNING" and task.get("attempt_id"):
                cls.insert_running_attempt(
                    cursor, task["attempt_id"], task["task_id"], task.get("org_id") or "default-org",
                    task["worker_id"], task["fencing_token"], task["heartbeat_at"], task["lease_expires_at"],
                )

    @staticmethod
    def _write_task(cursor, task, gpu_str):
        cursor.execute("""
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
        ON CONFLICT (task_id) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            idempotency_key = EXCLUDED.idempotency_key,
            app_name = EXCLUDED.app_name,
            function_name = EXCLUDED.function_name,
            image = EXCLUDED.image,
            image_recipe = EXCLUDED.image_recipe,
            volumes = EXCLUDED.volumes,
            mounts_json = EXCLUDED.mounts_json,
            ports_json = EXCLUDED.ports_json,
            env_json = EXCLUDED.env_json,
            secrets_json = EXCLUDED.secrets_json,
            payload_b64 = EXCLUDED.payload_b64,
            invocation_json = EXCLUDED.invocation_json,
            gpu = EXCLUDED.gpu,
            timeout = EXCLUDED.timeout,
            keep_warm = EXCLUDED.keep_warm,
            cpu = EXCLUDED.cpu,
            memory = EXCLUDED.memory,
            retries = EXCLUDED.retries,
            retry_count = EXCLUDED.retry_count,
            retries_remaining = EXCLUDED.retries_remaining,
            retry_backoff = EXCLUDED.retry_backoff,
            concurrency_limit = EXCLUDED.concurrency_limit,
            max_worker_recoveries = EXCLUDED.max_worker_recoveries,
            worker_recovery_count = EXCLUDED.worker_recovery_count,
            attempt_count = EXCLUDED.attempt_count,
            status = EXCLUDED.status,
            worker_id = EXCLUDED.worker_id,
            created_at = EXCLUDED.created_at,
            started_at = EXCLUDED.started_at,
            completed_at = EXCLUDED.completed_at,
            logs = EXCLUDED.logs,
            result_b64 = EXCLUDED.result_b64,
            result_json = EXCLUDED.result_json,
            error = EXCLUDED.error,
            debug_context = EXCLUDED.debug_context,
            attempt_id = EXCLUDED.attempt_id,
            fencing_token = EXCLUDED.fencing_token,
            lease_owner = EXCLUDED.lease_owner,
            lease_expires_at = EXCLUDED.lease_expires_at,
            heartbeat_at = EXCLUDED.heartbeat_at,
            next_retry_at = EXCLUDED.next_retry_at,
            priority = EXCLUDED.priority,
            deadline_at = EXCLUDED.deadline_at,
            cpu_reserved = EXCLUDED.cpu_reserved,
            ram_reserved_gb = EXCLUDED.ram_reserved_gb,
            gpu_reserved = EXCLUDED.gpu_reserved,
            vram_reserved_gb = EXCLUDED.vram_reserved_gb,
            dead_lettered = EXCLUDED.dead_lettered,
            dead_letter_reason = EXCLUDED.dead_letter_reason,
            region = EXCLUDED.region,
            sandbox = EXCLUDED.sandbox
        """, (
            task["task_id"],
            task.get("org_id") or "default-org",
            task.get("idempotency_key"),
            task.get("app_name"),
            task.get("function_name"),
            task.get("image"),
            json.dumps(task.get("image_recipe")),
            json.dumps(task.get("volumes")),
            json.dumps(task.get("mounts") or []),
            json.dumps(task.get("ports") or []),
            encrypt_task_env(task.get("env")),
            encrypt_task_secrets(task.get("secrets")),
            task.get("payload_b64"),
            json.dumps(task.get("invocation")) if task.get("invocation") is not None else None,
            gpu_str,
            task.get("timeout", 300),
            task.get("keep_warm", 0),
            task.get("cpu"),
            task.get("memory"),
            task.get("retries", 0),
            task.get("retry_count", 0),
            task.get("retries_remaining", task.get("retries", 0)),
            task.get("retry_backoff", 1.0),
            task.get("concurrency_limit"),
            task.get("max_worker_recoveries", 2),
            task.get("worker_recovery_count", 0),
            task.get("attempt_count", 1),
            task.get("status", "QUEUED"),
            task.get("worker_id"),
            task.get("created_at"),
            task.get("started_at"),
            task.get("completed_at"),
            json.dumps(task.get("logs", [])),
            task.get("result_b64"),
            task.get("result_json"),
            task.get("error"),
            json.dumps(task.get("debug_context")) if task.get("debug_context") is not None else None,
            task.get("attempt_id"),
            int(task.get("fencing_token") or 0),
            task.get("lease_owner"),
            task.get("lease_expires_at"),
            task.get("heartbeat_at"),
            task.get("next_retry_at"),
            int(task.get("priority") or 0),
            task.get("deadline_at"),
            float(task.get("cpu_reserved") or 0.0),
            float(task.get("ram_reserved_gb") or 0.0),
            int(task.get("gpu_reserved") or 0),
            float(task.get("vram_reserved_gb") or 0.0),
            1 if task.get("dead_lettered") else 0,
            task.get("dead_letter_reason"),
            task.get("region"),
            task.get("sandbox") or "docker",
        ))

    @staticmethod
    def _decrypt_task_column(r, keys, col, decode, default):
        raw = r[col] if col in keys else None
        if not raw:
            return default
        try:
            return decode(raw)
        except Exception:
            log.warning("Could not decrypt %s for task %s", col, r["task_id"], exc_info=True)
            return default

    @classmethod
    def _hydrate_task_row(cls, r) -> dict:
        keys = r.keys()
        def _jload(col, default):
            raw = r[col] if col in keys else None
            if not raw:
                return default
            try:
                return json.loads(raw)
            except Exception:
                return default

        return {
            "task_id": r["task_id"],
            "org_id": (r["org_id"] if "org_id" in keys and r["org_id"] else "default-org"),
            "idempotency_key": r["idempotency_key"] if "idempotency_key" in keys else None,
            "app_name": r["app_name"],
            "function_name": r["function_name"],
            "image": r["image"],
            "image_recipe": _jload("image_recipe", None),
            "volumes": _jload("volumes", {}),
            "mounts": _jload("mounts_json", []),
            "ports": _jload("ports_json", []),
            "env": cls._decrypt_task_column(r, keys, "env_json", decrypt_task_env, {}),
            "secrets": cls._decrypt_task_column(r, keys, "secrets_json", decrypt_task_secrets, []),
            "payload_b64": r["payload_b64"] if "payload_b64" in keys else None,
            "invocation": _jload("invocation_json", None),
            "region": r["region"] if "region" in keys else None,
            "sandbox": (r["sandbox"] or "docker") if "sandbox" in keys else "docker",
            "gpu": cls._decode_gpu_val(r["gpu"]),
            "timeout": r["timeout"],
            "keep_warm": r["keep_warm"] if "keep_warm" in keys else 0,
            "cpu": r["cpu"] if "cpu" in keys else None,
            "memory": r["memory"] if "memory" in keys else None,
            "retries": r["retries"] if "retries" in keys and r["retries"] is not None else 0,
            "retry_count": r["retry_count"] if "retry_count" in keys and r["retry_count"] is not None else 0,
            "retries_remaining": r["retries_remaining"] if "retries_remaining" in keys and r["retries_remaining"] is not None else 0,
            "retry_backoff": r["retry_backoff"] if "retry_backoff" in keys and r["retry_backoff"] is not None else 1.0,
            "concurrency_limit": r["concurrency_limit"] if "concurrency_limit" in keys else None,
            "max_worker_recoveries": r["max_worker_recoveries"] if "max_worker_recoveries" in keys and r["max_worker_recoveries"] is not None else 2,
            "worker_recovery_count": r["worker_recovery_count"] if "worker_recovery_count" in keys and r["worker_recovery_count"] is not None else 0,
            "attempt_count": r["attempt_count"] if "attempt_count" in keys and r["attempt_count"] is not None else 1,
            "status": r["status"],
            "worker_id": r["worker_id"],
            "created_at": r["created_at"],
            "started_at": r["started_at"],
            "completed_at": r["completed_at"],
            "logs": _jload("logs", []),
            "result_b64": r["result_b64"],
            "result_json": r["result_json"] if "result_json" in keys else None,
            "error": r["error"],
            "debug_context": _jload("debug_context", None),
            "attempt_id": r["attempt_id"] if "attempt_id" in keys else None,
            "fencing_token": int(r["fencing_token"]) if "fencing_token" in keys and r["fencing_token"] is not None else 0,
            "lease_owner": r["lease_owner"] if "lease_owner" in keys else None,
            "lease_expires_at": r["lease_expires_at"] if "lease_expires_at" in keys else None,
            "heartbeat_at": r["heartbeat_at"] if "heartbeat_at" in keys else None,
            "next_retry_at": r["next_retry_at"] if "next_retry_at" in keys else None,
            "priority": int(r["priority"]) if "priority" in keys and r["priority"] is not None else 0,
            "deadline_at": r["deadline_at"] if "deadline_at" in keys else None,
            "cpu_reserved": float(r["cpu_reserved"]) if "cpu_reserved" in keys and r["cpu_reserved"] is not None else 0.0,
            "ram_reserved_gb": float(r["ram_reserved_gb"]) if "ram_reserved_gb" in keys and r["ram_reserved_gb"] is not None else 0.0,
            "gpu_reserved": int(r["gpu_reserved"]) if "gpu_reserved" in keys and r["gpu_reserved"] is not None else 0,
            "vram_reserved_gb": float(r["vram_reserved_gb"]) if "vram_reserved_gb" in keys and r["vram_reserved_gb"] is not None else 0.0,
            "dead_lettered": bool(r["dead_lettered"]) if "dead_lettered" in keys and r["dead_lettered"] is not None else False,
            "dead_letter_reason": r["dead_letter_reason"] if "dead_letter_reason" in keys else None,
        }

    @classmethod
    def get_all_tasks(
        cls,
        limit: int = 100,
        org_id: Optional[str] = None,
        *,
        include_queued: bool = False,
    ) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT * FROM tasks WHERE org_id = ? ORDER BY created_at DESC LIMIT ?", (org_id, limit))
        elif include_queued:
            cursor.execute(
                """
                SELECT * FROM tasks WHERE status = 'QUEUED'
                UNION ALL
                SELECT * FROM (
                    SELECT * FROM tasks WHERE status != 'QUEUED'
                    ORDER BY created_at DESC LIMIT ?
                ) AS recent_tasks
                ORDER BY created_at DESC
                """,
                (limit,),
            )
        else:
            cursor.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))
        rows = cursor.fetchall()
        tasks = [cls._hydrate_task_row(r) for r in rows]
        conn.close()
        return tasks

    @classmethod
    def get_active_tasks(cls) -> List[dict]:
        with closing(get_db()) as conn:
            rows = conn.execute("SELECT * FROM tasks WHERE status IN ('QUEUED', 'RUNNING') ORDER BY created_at ASC, task_id ASC").fetchall()
            return [cls._hydrate_task_row(row) for row in rows]

    @classmethod
    def get_task_by_idempotency_key(cls, org_id: str, idempotency_key: str) -> Optional[dict]:
        if not idempotency_key:
            return None
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            "SELECT * FROM tasks WHERE org_id = ? AND idempotency_key = ? ORDER BY created_at DESC LIMIT 1",
            (org_id or "default-org", idempotency_key),
        )
        row = cursor.fetchone()
        conn.close()
        return cls._hydrate_task_row(row) if row else None

    @staticmethod
    def save_task_debug_context(task_id: str, debug_context: dict):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute(
            "UPDATE tasks SET debug_context = ? WHERE task_id = ?",
            (json.dumps(debug_context), task_id)
        )
        conn.commit()
        conn.close()

    @classmethod
    def prepare_startup_recovery(cls, respect_active_leases: bool = True) -> dict:
        """
        Explicit control-plane restart recovery:
        - Preserves QUEUED tasks (with persisted payload_b64) so they are re-enqueued once workers join.
        - Respects active unexpired worker leases (`lease_expires_at > now`) so starting a second replica
          NEVER hijacks or requeues tasks legitimately running on another replica.
        - Re-queues interrupted RUNNING tasks without an active unexpired lease that still have recovery budget
          AND persisted payload_b64.
        - Marks exhausted or unrecoverable RUNNING/QUEUED tasks (missing payload_b64) as FAILED explicitly.
        """
        with db_transaction(immediate=True) as (conn, cursor):
            now = time.time()
            cursor.execute("SELECT * FROM tasks WHERE status IN ('RUNNING', 'QUEUED') ORDER BY task_id" + (" FOR UPDATE" if conn.is_postgres else ""))
            rows = cursor.fetchall()
            requeued = 0
            failed = 0
            skipped_active_leases = 0
            for r in rows:
                t = cls._hydrate_task_row(r)
                is_sync_request = (t.get("invocation") or {}).get("mode") in WEB_REQUEST_INVOCATION_MODES
                if is_sync_request and respect_active_leases and sync_request_owner_alive(t, now):
                    # Another live control plane is still serving this request's caller.
                    skipped_active_leases += 1
                    continue
                if t["status"] == "RUNNING" and respect_active_leases and not is_sync_request:
                    lease_exp = t.get("lease_expires_at")
                    if t.get("lease_owner") and lease_exp is not None and float(lease_exp) > now:
                        skipped_active_leases += 1
                        continue

                if t["status"] == "RUNNING" or is_sync_request:
                    if t.get("attempt_id"):
                        cursor.execute(
                            "UPDATE task_attempts SET status = 'LEASE_EXPIRED', completed_at = ?, error = ? "
                            "WHERE attempt_id = ? AND status = 'RUNNING'",
                            (now, "Control plane restarted", t["attempt_id"]),
                        )
                    cursor.execute(
                        "UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?",
                        (now, t["task_id"]),
                    )
                if is_sync_request:
                    # The HTTP/WebSocket caller waiting on this request is gone; never re-run it.
                    cursor.execute(
                        "UPDATE tasks SET status = 'FAILED', worker_id = NULL, lease_owner = NULL, lease_expires_at = NULL, "
                        "completed_at = ?, error = ? WHERE task_id = ?",
                        (now, "Control plane restarted while this web request was in flight", t["task_id"]),
                    )
                    failed += 1
                    continue

                has_payload = bool(t.get("payload_b64"))
                if not has_payload:
                    cursor.execute(
                        "UPDATE tasks SET status = 'FAILED', worker_id = NULL, lease_owner = NULL, lease_expires_at = NULL, completed_at = COALESCE(completed_at, ?), "
                        "error = COALESCE(error, 'Control plane restarted and task payload was not persisted') "
                        "WHERE task_id = ?",
                        (now, t["task_id"]),
                    )
                    failed += 1
                    continue
                if t["status"] == "QUEUED":
                    requeued += 1
                    continue
                # Interrupted RUNNING task: apply bounded recovery budget
                rec_count = int(t.get("worker_recovery_count") or 0)
                max_rec = int(t.get("max_worker_recoveries") if t.get("max_worker_recoveries") is not None else 2)
                if rec_count < max_rec and (t.get("invocation") or {}).get("mode") != "asgi_ws":
                    cursor.execute(
                        "UPDATE tasks SET status = 'QUEUED', worker_id = NULL, lease_owner = NULL, lease_expires_at = NULL, "
                        "started_at = NULL, worker_recovery_count = ?, attempt_id = NULL, "
                        "error = NULL WHERE task_id = ?",
                        (rec_count + 1, t["task_id"]),
                    )
                    requeued += 1
                else:
                    cursor.execute(
                        "UPDATE tasks SET status = 'FAILED', worker_id = NULL, lease_owner = NULL, lease_expires_at = NULL, "
                        "completed_at = ?, error = ? WHERE task_id = ?",
                        (now, ("Control plane restarted during a non-resumable WebSocket invocation" if (t.get("invocation") or {}).get("mode") == "asgi_ws" else f"Control plane restarted after exhausting bounded recovery attempts ({max_rec})"), t["task_id"]),
                    )
                    failed += 1

            if skipped_active_leases == 0:
                cursor.execute(
                    """
                    UPDATE workflows
                    SET status = 'INTERRUPTED'
                    WHERE status = 'RUNNING'
                    """
                )
            return {"requeued": requeued, "failed": failed, "skipped_active_leases": skipped_active_leases}

    @staticmethod
    def mark_orphaned_tasks_failed(reason: str = "Control plane restarted before task completed") -> int:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute(
            """
            UPDATE tasks
            SET status = 'FAILED', completed_at = COALESCE(completed_at, ?), error = COALESCE(error, ?)
            WHERE status IN ('RUNNING', 'QUEUED')
            """,
            (now, reason),
        )
        changed = cursor.rowcount
        cursor.execute(
            """
            UPDATE workflows
            SET status = 'INTERRUPTED'
            WHERE status = 'RUNNING'
            """
        )
        conn.commit()
        conn.close()
        return changed
