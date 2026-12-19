import hashlib
import hmac
from contextlib import closing
import json
import logging
import os
import socket
import time
from typing import Any, Dict, List, Optional

from . import config
from .db_backend import db_transaction, get_db, is_postgres
from .migrations import run_migrations
from .security import (
    SecretDecryptionError,
    decrypt_secret_payload,
    decrypt_task_env,
    decrypt_task_secrets,
    encrypt_secret_payload,
    encrypt_task_env,
    encrypt_task_secrets,
    needs_reencryption,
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

def _api_key_digest(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()

# Columns holding values encrypted with the master key: (table, primary key columns, column).
_ENCRYPTED_COLUMNS = (
    ("secrets", ("org_id", "secret_name"), "env_vars_json"),
    ("environments", ("env_id",), "variables_enc"),
    ("managed_services", ("service_id",), "connection_uri_enc"),
)


def _upgrade_stored_credentials(cursor) -> dict:
    """Hashes legacy plaintext API keys and (re-)encrypts stored secrets with the current master key.

    Values readable only with a key listed in FERELD_MASTER_KEY_PREVIOUS are re-encrypted, so a retired
    key can be dropped once every replica has restarted. Values no configured key can read are left
    untouched (never overwritten) and reported.
    """
    cursor.execute("SELECT key_id, token FROM api_keys WHERE token NOT LIKE ?", ("sha256:%",))
    legacy = [(r["key_id"], r["token"]) for r in cursor.fetchall()]
    for key_id, token in legacy:
        cursor.execute("UPDATE api_keys SET token = ? WHERE key_id = ?", (_api_key_digest(token), key_id))
    reencrypted = unreadable = 0
    for table, pks, col in _ENCRYPTED_COLUMNS:
        cursor.execute(f"SELECT {', '.join(pks)}, {col} FROM {table}")
        for r in cursor.fetchall():
            raw = r[col]
            if not needs_reencryption(raw):
                continue
            try:
                data = decrypt_secret_payload(raw)
            except (SecretDecryptionError, ValueError):
                unreadable += 1
                continue
            where = " AND ".join(f"{pk} = ?" for pk in pks)
            cursor.execute(
                f"UPDATE {table} SET {col} = ? WHERE {where}",
                (encrypt_secret_payload(data), *(r[pk] for pk in pks)),
            )
            reencrypted += 1
    if unreadable:
        log.error(
            "%d stored secret value(s) cannot be decrypted with FERELD_MASTER_KEY or FERELD_MASTER_KEY_PREVIOUS; "
            "they were left unchanged and reads of them will fail until the original key is configured",
            unreadable,
        )
    return {"hashed_api_keys": len(legacy), "reencrypted": reencrypted, "unreadable": unreadable}


def _begin_serialized_write(conn, key: int):
    """Serialize read/modify/write transactions across database connections."""
    if config.database_backend() == "postgresql":
        conn.execute("SELECT pg_advisory_xact_lock(?)", (key,))
    else:
        conn.execute("BEGIN IMMEDIATE")


def init_db():
    """Initializes persistent database schema (PostgreSQL or SQLite) and runs versioned migrations."""
    conn = get_db()
    if not conn.is_postgres:
        cursor = conn.cursor()
        try:
            cursor.execute("PRAGMA journal_mode=WAL;")
            cursor.execute("PRAGMA synchronous=NORMAL;")
            conn.commit()
        except Exception:
            pass
        cursor.close()
    conn.close()

    run_migrations()

    # Seed Default Organization, Root Admin Key, and Default Wallet idempotently
    with db_transaction(immediate=True) as (conn, cursor):
        now = time.time()
        cursor.execute("DELETE FROM api_keys WHERE token IN ('dev-secret-key', 'cluster-secret-token')")
        cursor.execute(
            """
            INSERT INTO organizations (org_id, name, created_at)
            VALUES (?, ?, ?)
            ON CONFLICT (org_id) DO NOTHING
            """,
            ("default-org", "Default Organization", now),
        )

        if config.ADMIN_API_KEY and config.ADMIN_API_KEY not in config.INSECURE_DEFAULT_KEYS:
            cursor.execute(
                """
                INSERT INTO api_keys (key_id, org_id, name, token, role, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (key_id) DO UPDATE SET token = EXCLUDED.token
                """,
                ("key-root", "default-org", "root-admin", _api_key_digest(config.ADMIN_API_KEY), "admin", now),
            )

        cursor.execute(
            """
            INSERT INTO billing_wallets (
                org_id, balance_usd, total_spent_usd, auto_recharge,
                created_at, updated_at, balance_cents, total_spent_cents
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (org_id) DO NOTHING
            """,
            ("default-org", 50.0, 0.0, 0, now, now, 5000, 0),
        )
        _upgrade_stored_credentials(cursor)


# Database helper functions
class Database:
    @staticmethod
    def save_task(task: dict):
        conn = get_db()
        cursor = conn.cursor()
        gpu_val = task.get("gpu")
        if isinstance(gpu_val, bool):
            gpu_str = "1" if gpu_val else "0"
        elif gpu_val:
            gpu_str = str(gpu_val)
        else:
            gpu_str = "0"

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
        conn.commit()
        conn.close()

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

    @staticmethod
    def _hydrate_task_row(r) -> dict:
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
            "env": Database._decrypt_task_column(r, keys, "env_json", decrypt_task_env, {}),
            "secrets": Database._decrypt_task_column(r, keys, "secrets_json", decrypt_task_secrets, []),
            "payload_b64": r["payload_b64"] if "payload_b64" in keys else None,
            "invocation": _jload("invocation_json", None),
            "region": r["region"] if "region" in keys else None,
            "sandbox": (r["sandbox"] or "docker") if "sandbox" in keys else "docker",
            "gpu": Database._decode_gpu_val(r["gpu"]),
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

    @staticmethod
    def get_all_tasks(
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
        tasks = [Database._hydrate_task_row(r) for r in rows]
        conn.close()
        return tasks

    @staticmethod
    def get_active_tasks() -> List[dict]:
        from contextlib import closing
        with closing(get_db()) as conn:
            rows = conn.execute("SELECT * FROM tasks WHERE status IN ('QUEUED', 'RUNNING') ORDER BY created_at ASC, task_id ASC").fetchall()
            return [Database._hydrate_task_row(row) for row in rows]

    @staticmethod
    def get_task_by_idempotency_key(org_id: str, idempotency_key: str) -> Optional[dict]:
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
        return Database._hydrate_task_row(row) if row else None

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

    @staticmethod
    def prepare_startup_recovery(respect_active_leases: bool = True) -> dict:
        """
        Explicit control-plane restart recovery:
        - Preserves QUEUED tasks (with persisted payload_b64) so they are re-enqueued once workers join.
        - Respects active unexpired worker leases (`lease_expires_at > now`) so starting a second replica
          NEVER hijacks or requeues tasks legitimately running on another replica.
        - Re-queues interrupted RUNNING tasks without an active unexpired lease that still have recovery budget
          AND persisted payload_b64.
        - Marks exhausted or unrecoverable RUNNING/QUEUED tasks (missing payload_b64) as FAILED explicitly.
        """
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute("SELECT * FROM tasks WHERE status IN ('RUNNING', 'QUEUED') ORDER BY created_at ASC")
        rows = cursor.fetchall()
        requeued = 0
        failed = 0
        skipped_active_leases = 0
        for r in rows:
            t = Database._hydrate_task_row(r)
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

            if is_sync_request:
                # The HTTP/WebSocket caller waiting on this request is gone; never re-run it.
                cursor.execute(
                    "UPDATE tasks SET status = 'FAILED', worker_id = NULL, lease_owner = NULL, lease_expires_at = NULL, "
                    "completed_at = ?, error = ? WHERE task_id = ?",
                    (now, "Control plane restarted while this web request was in flight", t["task_id"]),
                )
                cursor.execute(
                    "UPDATE gpu_devices SET allocated_task_id = NULL, updated_at = ? WHERE allocated_task_id = ?",
                    (now, t["task_id"]),
                )
                failed += 1
                continue

            has_payload = bool(t.get("payload_b64"))
            if not has_payload:
                cursor.execute(
                    "UPDATE tasks SET status = 'FAILED', completed_at = COALESCE(completed_at, ?), "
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
                # attempt_count is incremented by the next claim, not here.
                cursor.execute(
                    "UPDATE tasks SET status = 'QUEUED', worker_id = NULL, lease_owner = NULL, lease_expires_at = NULL, "
                    "started_at = NULL, worker_recovery_count = ?, "
                    "error = NULL WHERE task_id = ?",
                    (rec_count + 1, t["task_id"]),
                )
                if t.get("attempt_id"):
                    cursor.execute(
                        "UPDATE task_attempts SET status = 'LEASE_EXPIRED', completed_at = ?, "
                        "error = 'Control plane restarted while this attempt ran' WHERE attempt_id = ? AND status = 'RUNNING'",
                        (now, t["attempt_id"]),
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
        conn.commit()
        conn.close()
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

    @staticmethod
    def save_endpoint(ep: dict):
        conn = get_db()
        cursor = conn.cursor()
        org = ep.get("org_id") or "default-org"
        cursor.execute("""
        INSERT INTO web_endpoints (
            endpoint_key, org_id, app_name, function_name, method, image, image_recipe,
            volumes, gpu, gpu_spec, timeout, keep_warm, auth, is_asgi, invocation_meta_json, secrets_json, payload_b64, registered_at, total_invocations
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (endpoint_key) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            app_name = EXCLUDED.app_name,
            function_name = EXCLUDED.function_name,
            method = EXCLUDED.method,
            image = EXCLUDED.image,
            image_recipe = EXCLUDED.image_recipe,
            volumes = EXCLUDED.volumes,
            gpu = EXCLUDED.gpu,
            gpu_spec = EXCLUDED.gpu_spec,
            timeout = EXCLUDED.timeout,
            keep_warm = EXCLUDED.keep_warm,
            auth = EXCLUDED.auth,
            is_asgi = EXCLUDED.is_asgi,
            invocation_meta_json = EXCLUDED.invocation_meta_json,
            secrets_json = EXCLUDED.secrets_json,
            payload_b64 = EXCLUDED.payload_b64,
            registered_at = EXCLUDED.registered_at,
            total_invocations = EXCLUDED.total_invocations
        """, (
            f"{org}/{ep['app_name']}/{ep['function_name']}",
            org,
            ep["app_name"], ep["function_name"],
            ep["method"], ep["image"], json.dumps(ep.get("image_recipe")),
            json.dumps(ep.get("volumes")), 1 if ep.get("gpu") else 0,
            ep.get("gpu") if isinstance(ep.get("gpu"), str) else None, ep.get("timeout", 300),
            ep.get("keep_warm", 0), 1 if ep.get("auth") else 0, 1 if ep.get("is_asgi") else 0,
            json.dumps(ep.get("invocation_meta") or {}),
            encrypt_secret_payload({"secrets": ep.get("secrets") or []}),
            ep["payload_b64"], ep.get("registered_at", time.time()), ep.get("total_invocations", 0)
        ))
        conn.commit()
        conn.close()

    @staticmethod
    def load_endpoints(org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT * FROM web_endpoints WHERE org_id = ?", (org_id,))
        else:
            cursor.execute("SELECT * FROM web_endpoints")
        rows = cursor.fetchall()
        eps = []
        for r in rows:
            keys = r.keys()
            meta_raw = r["invocation_meta_json"] if "invocation_meta_json" in keys else "{}"
            try:
                meta_val = json.loads(meta_raw) if meta_raw else {}
            except Exception:
                meta_val = {}
            secrets_val = []
            if "secrets_json" in keys and r["secrets_json"]:
                try:
                    secrets_val = list(decrypt_secret_payload(r["secrets_json"]).get("secrets") or [])
                except Exception:
                    log.warning("Could not decrypt secrets of web endpoint %s/%s", r["app_name"], r["function_name"], exc_info=True)
            eps.append({
                "org_id": (r["org_id"] if "org_id" in keys and r["org_id"] else "default-org"),
                "app_name": r["app_name"],
                "function_name": r["function_name"],
                "method": r["method"],
                "image": r["image"],
                "image_recipe": json.loads(r["image_recipe"]) if r["image_recipe"] else None,
                "volumes": json.loads(r["volumes"]) if r["volumes"] else {},
                "gpu": (r["gpu_spec"] if "gpu_spec" in keys and r["gpu_spec"] else bool(r["gpu"])),
                "timeout": r["timeout"],
                "keep_warm": r["keep_warm"] if "keep_warm" in keys else 0,
                "auth": bool(r["auth"]) if "auth" in keys else False,
                "is_asgi": bool(r["is_asgi"]) if "is_asgi" in keys else False,
                "invocation_meta": meta_val,
                "secrets": secrets_val,
                "payload_b64": r["payload_b64"],
                "registered_at": r["registered_at"],
                "total_invocations": r["total_invocations"]
            })
        conn.close()
        return eps

    @staticmethod
    def increment_endpoint_invocations(app_name: str, function_name: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        UPDATE web_endpoints SET total_invocations = total_invocations + 1
        WHERE endpoint_key = ?
        """, (f"{app_name}/{function_name}",))
        conn.commit()
        conn.close()

    # Control-plane-owned provider resources
    @staticmethod
    def save_provider_resource(provider: str, resource_id: str, org_id: str, metadata: dict) -> None:
        with db_transaction() as (_, cursor):
            cursor.execute("""
                INSERT INTO provider_resources (provider, resource_id, org_id, metadata_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (provider, resource_id) DO UPDATE SET metadata_json = EXCLUDED.metadata_json
                WHERE provider_resources.org_id = EXCLUDED.org_id
            """, (provider, resource_id, org_id, json.dumps(metadata)))
            if cursor.rowcount != 1:
                raise PermissionError("Provider resource already belongs to another organization")

    @staticmethod
    def get_provider_resource(provider: str, resource_id: str, org_id: str) -> Optional[dict]:
        with closing(get_db()) as conn:
            row = conn.execute("""
                SELECT metadata_json FROM provider_resources
                WHERE provider = ? AND resource_id = ? AND org_id = ?
            """, (provider, resource_id, org_id)).fetchone()
            return json.loads(row["metadata_json"]) if row else None

    # KV Store (fereld.Dict)
    @staticmethod
    def kv_set(dict_name: str, key: str, value: Any, org_id: str = "default-org"):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO kv_stores (org_id, dict_name, key_name, value_json, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (org_id, dict_name, key_name) DO UPDATE SET
            value_json = EXCLUDED.value_json,
            updated_at = EXCLUDED.updated_at
        """, (org_id or "default-org", dict_name, key, json.dumps(value), time.time()))
        conn.commit()
        conn.close()

    @staticmethod
    def kv_get(dict_name: str, key: str, org_id: str = "default-org") -> Optional[Any]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        SELECT value_json FROM kv_stores WHERE org_id = ? AND dict_name = ? AND key_name = ?
        """, (org_id or "default-org", dict_name, key))
        row = cursor.fetchone()
        conn.close()
        if row:
            return json.loads(row["value_json"])
        return None

    @staticmethod
    def kv_get_all(dict_name: str, org_id: str = "default-org") -> Dict[str, Any]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        SELECT key_name, value_json FROM kv_stores WHERE org_id = ? AND dict_name = ?
        """, (org_id or "default-org", dict_name))
        rows = cursor.fetchall()
        conn.close()
        return {r["key_name"]: json.loads(r["value_json"]) for r in rows}

    @staticmethod
    def kv_delete(dict_name: str, key: str, org_id: str = "default-org") -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM kv_stores WHERE org_id = ? AND dict_name = ? AND key_name = ?", (org_id or "default-org", dict_name, key))
        affected = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return affected

    # Queues (fereld.Queue)
    @staticmethod
    def queue_put(queue_name: str, item: Any, org_id: str = "default-org"):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO queues (org_id, queue_name, item_json, created_at) VALUES (?, ?, ?, ?)
        """, (org_id or "default-org", queue_name, json.dumps(item), time.time()))
        conn.commit()
        conn.close()

    @staticmethod
    def queue_pop(queue_name: str, org_id: str = "default-org") -> Optional[Any]:
        with closing(get_db()) as conn, conn:
            _begin_serialized_write(conn, 761003)
            row = conn.execute("""
                SELECT id, item_json FROM queues WHERE org_id = ? AND queue_name = ? ORDER BY id ASC LIMIT 1
            """, (org_id or "default-org", queue_name)).fetchone()
            if not row:
                return None
            conn.execute("DELETE FROM queues WHERE id = ?", (row["id"],))
            return json.loads(row["item_json"])

    @staticmethod
    def queue_size(queue_name: str, org_id: str = "default-org") -> int:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) as cnt FROM queues WHERE org_id = ? AND queue_name = ?", (org_id or "default-org", queue_name))
        row = cursor.fetchone()
        count = row["cnt"] if row else 0
        conn.close()
        return count

    # Cron / Scheduled Jobs
    @staticmethod
    def save_cron_job(job: dict):
        conn = get_db()
        cursor = conn.cursor()
        org = job.get("org_id") or "default-org"
        cursor.execute("""
        INSERT INTO cron_jobs (
            job_key, org_id, app_name, function_name, schedule_type, schedule_expr,
            image, image_recipe, volumes, gpu, gpu_spec, timeout, payload_b64,
            last_run_at, next_run_at, total_runs, is_active
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (job_key) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            app_name = EXCLUDED.app_name,
            function_name = EXCLUDED.function_name,
            schedule_type = EXCLUDED.schedule_type,
            schedule_expr = EXCLUDED.schedule_expr,
            image = EXCLUDED.image,
            image_recipe = EXCLUDED.image_recipe,
            volumes = EXCLUDED.volumes,
            gpu = EXCLUDED.gpu,
            gpu_spec = EXCLUDED.gpu_spec,
            timeout = EXCLUDED.timeout,
            payload_b64 = EXCLUDED.payload_b64,
            last_run_at = EXCLUDED.last_run_at,
            next_run_at = EXCLUDED.next_run_at,
            total_runs = EXCLUDED.total_runs,
            is_active = EXCLUDED.is_active
        """, (
            f"{org}/{job['app_name']}/{job['function_name']}", org,
            job["app_name"], job["function_name"],
            job["schedule_type"], job["schedule_expr"], job["image"], json.dumps(job.get("image_recipe")),
            json.dumps(job.get("volumes")), 1 if job.get("gpu") else 0,
            str(job["gpu"]) if isinstance(job.get("gpu"), (str, int)) and not isinstance(job.get("gpu"), bool) else None,
            job.get("timeout", 300),
            job["payload_b64"], job.get("last_run_at"), job.get("next_run_at", time.time()),
            job.get("total_runs", 0), 1 if job.get("is_active", True) else 0
        ))
        conn.commit()
        conn.close()

    @staticmethod
    def load_cron_jobs(org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT * FROM cron_jobs WHERE org_id = ?", (org_id,))
        else:
            cursor.execute("SELECT * FROM cron_jobs")
        rows = cursor.fetchall()
        jobs = []
        for r in rows:
            keys = r.keys()
            jobs.append({
                "job_key": r["job_key"],
                "org_id": (r["org_id"] if "org_id" in keys and r["org_id"] else "default-org"),
                "app_name": r["app_name"],
                "function_name": r["function_name"],
                "schedule_type": r["schedule_type"],
                "schedule_expr": r["schedule_expr"],
                "image": r["image"],
                "image_recipe": json.loads(r["image_recipe"]) if r["image_recipe"] else None,
                "volumes": (json.loads(r["volumes"]) if r["volumes"] else None) or {},
                "gpu": (r["gpu_spec"] if "gpu_spec" in keys and r["gpu_spec"] else bool(r["gpu"])),
                "timeout": r["timeout"] if r["timeout"] is not None else 300,
                "payload_b64": r["payload_b64"],
                "last_run_at": r["last_run_at"],
                "next_run_at": r["next_run_at"],
                "total_runs": r["total_runs"],
                "is_active": bool(r["is_active"])
            })
        conn.close()
        return jobs

    @staticmethod
    def get_cron_job(job_key: str) -> Optional[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM cron_jobs WHERE job_key = ?", (job_key,))
        r = cursor.fetchone()
        if not r and "/" in job_key:
            parts = job_key.split("/", 2)
            if len(parts) == 2:
                cursor.execute("SELECT * FROM cron_jobs WHERE app_name = ? AND function_name = ? LIMIT 1", (parts[0], parts[1]))
                r = cursor.fetchone()
        conn.close()
        if not r:
            return None
        keys = r.keys()
        return {
            "job_key": r["job_key"],
            "org_id": (r["org_id"] if "org_id" in keys and r["org_id"] else "default-org"),
            "app_name": r["app_name"],
            "function_name": r["function_name"],
        }

    @staticmethod
    def update_cron_run(job_key: str, last_run: float, next_run: float, expected_next_run: Optional[float] = None) -> bool:
        """Records a cron run. With expected_next_run it is a compare-and-set claim: only the
        caller that still sees the due time it read wins, so a stale scheduler leader (or a
        second control plane) cannot fire the same scheduled run twice."""
        conn = get_db()
        cursor = conn.cursor()
        if expected_next_run is None:
            cursor.execute("""
            UPDATE cron_jobs SET last_run_at = ?, next_run_at = ?, total_runs = total_runs + 1
            WHERE job_key = ?
            """, (last_run, next_run, job_key))
        else:
            cursor.execute("""
            UPDATE cron_jobs SET last_run_at = ?, next_run_at = ?, total_runs = total_runs + 1
            WHERE job_key = ? AND next_run_at = ?
            """, (last_run, next_run, job_key, expected_next_run))
        claimed = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return claimed

    @staticmethod
    def delete_cron_job(job_key: str) -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM cron_jobs WHERE job_key = ?", (job_key,))
        changed = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return changed

    # Secrets Management (fereld.Secret)
    @staticmethod
    def save_secret(name: str, env_vars: Dict[str, str], org_id: str = "default-org"):
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        org = org_id or "default-org"
        encrypted_blob = encrypt_secret_payload(env_vars)
        cursor.execute("""
        INSERT INTO secrets (org_id, secret_name, env_vars_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (org_id, secret_name) DO UPDATE SET
            env_vars_json = EXCLUDED.env_vars_json,
            updated_at = EXCLUDED.updated_at
        """, (org, name, encrypted_blob, now, now))
        conn.commit()
        conn.close()

    @staticmethod
    def get_secret(name: str, org_id: str = "default-org") -> Optional[Dict[str, str]]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT env_vars_json FROM secrets WHERE org_id = ? AND secret_name = ?", (org_id or "default-org", name))
        row = cursor.fetchone()
        conn.close()
        if row:
            return decrypt_secret_payload(row["env_vars_json"])
        return None

    @staticmethod
    def list_secrets(org_id: Optional[str] = "default-org") -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute(
                "SELECT org_id, secret_name, env_vars_json, created_at, updated_at FROM secrets WHERE org_id = ? ORDER BY secret_name ASC",
                (org_id,),
            )
        else:
            cursor.execute("SELECT org_id, secret_name, env_vars_json, created_at, updated_at FROM secrets ORDER BY secret_name ASC")
        rows = cursor.fetchall()
        res = []
        for r in rows:
            item = {"org_id": r["org_id"], "secret_name": r["secret_name"]}
            try:
                item["keys"] = list(decrypt_secret_payload(r["env_vars_json"]).keys())
            except SecretDecryptionError:
                # Listed, but flagged: the configured master key cannot read this value.
                item["keys"] = None
                item["error"] = "undecryptable with the configured master key"
            item["created_at"] = r["created_at"]
            item["updated_at"] = r["updated_at"]
            res.append(item)
        conn.close()
        return res

    @staticmethod
    def delete_secret(name: str, org_id: str = "default-org") -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM secrets WHERE org_id = ? AND secret_name = ?", (org_id or "default-org", name))
        affected = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return affected

    # Volume Ownership Tracking
    @staticmethod
    def get_volume_owner(volume_name: str) -> Optional[str]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT org_id FROM volumes WHERE volume_name = ?", (volume_name,))
        row = cursor.fetchone()
        conn.close()
        return row["org_id"] if row else None

    @staticmethod
    def claim_volume(volume_name: str, org_id: str = "default-org") -> str:
        org = org_id or "default-org"
        with db_transaction(immediate=True) as (conn, cursor):
            cursor.execute(
                "INSERT INTO volumes (volume_name, org_id, created_at) VALUES (?, ?, ?) ON CONFLICT (volume_name) DO NOTHING",
                (volume_name, org, time.time()),
            )
            cursor.execute("SELECT org_id FROM volumes WHERE volume_name = ?", (volume_name,))
            row = cursor.fetchone()
            return (row["org_id"] if row else org) or "default-org"

    # App Lifecycle Management
    @staticmethod
    def delete_app(app_name: str, org_id: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("DELETE FROM web_endpoints WHERE app_name = ? AND org_id = ?", (app_name, org_id))
            cursor.execute("DELETE FROM cron_jobs WHERE app_name = ? AND org_id = ?", (app_name, org_id))
        else:
            cursor.execute("DELETE FROM web_endpoints WHERE app_name = ?", (app_name,))
            cursor.execute("DELETE FROM cron_jobs WHERE app_name = ?", (app_name,))
        conn.commit()
        conn.close()

    # Multi-Tenant Organizations & RBAC
    @staticmethod
    def create_organization(name: str) -> dict:
        import uuid
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT org_id, name, created_at FROM organizations WHERE name = ?", (name,))
        row = cursor.fetchone()
        if row:
            res = {"org_id": row["org_id"], "name": row["name"], "created_at": row["created_at"]}
            conn.close()
            return res

        org_id = f"org-{uuid.uuid4().hex[:8]}"
        now = time.time()
        cursor.execute("INSERT INTO organizations (org_id, name, created_at) VALUES (?, ?, ?)", (org_id, name, now))
        conn.commit()
        conn.close()
        return {"org_id": org_id, "name": name, "created_at": now}

    @staticmethod
    def list_organizations() -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT org_id, name, created_at FROM organizations ORDER BY created_at ASC")
        rows = [{"org_id": r["org_id"], "name": r["name"], "created_at": r["created_at"]} for r in cursor.fetchall()]
        conn.close()
        return rows

    @staticmethod
    def create_api_key(name: str, org_id: str = "default-org", role: str = "member") -> dict:
        import uuid
        import secrets
        conn = get_db()
        cursor = conn.cursor()
        key_id = f"key-{uuid.uuid4().hex[:8]}"
        token = f"om-{secrets.token_hex(16)}"
        now = time.time()
        cursor.execute("""
        INSERT INTO api_keys (key_id, org_id, name, token, role, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """, (key_id, org_id, name, _api_key_digest(token), role, now))
        conn.commit()
        conn.close()
        return {
            "key_id": key_id,
            "org_id": org_id,
            "name": name,
            "token": token,
            "role": role,
            "created_at": now
        }

    @staticmethod
    def list_api_keys(org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT key_id, org_id, name, token, role, created_at FROM api_keys WHERE org_id = ? ORDER BY created_at ASC", (org_id,))
        else:
            cursor.execute("SELECT key_id, org_id, name, token, role, created_at FROM api_keys ORDER BY created_at ASC")
        rows = []
        for r in cursor.fetchall():
            masked = "***"  # Raw tokens are returned only on creation.
            rows.append({
                "key_id": r["key_id"],
                "org_id": r["org_id"],
                "name": r["name"],
                "token_masked": masked,
                "role": r["role"],
                "created_at": r["created_at"]
            })
        conn.close()
        return rows

    @staticmethod
    def revoke_api_key(key_id: str) -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM api_keys WHERE key_id != 'key-root' AND (key_id = ? OR token = ?)", (key_id, _api_key_digest(key_id)))
        affected = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return affected

    @staticmethod
    def validate_token(token: str) -> Optional[dict]:
        if not token:
            return None
        admin_key = config.ADMIN_API_KEY or ""
        if admin_key and hmac.compare_digest(token.encode("utf-8"), admin_key.encode("utf-8")):
            return {"key_id": "key-root", "org_id": "default-org", "name": "root-admin", "role": "admin"}
        conn = get_db()
        cursor = conn.cursor()
        digest = _api_key_digest(token)
        cursor.execute("SELECT key_id, org_id, name, role FROM api_keys WHERE token = ? AND key_id != 'key-root'", (digest,))
        row = cursor.fetchone()
        if not row and not token.startswith("sha256:"):
            cursor.execute("SELECT key_id, org_id, name, role, token FROM api_keys WHERE token = ? AND key_id != 'key-root'", (token,))
            row = cursor.fetchone()
            if row and not str(row["token"]).startswith("sha256:"):
                cursor.execute("UPDATE api_keys SET token = ? WHERE key_id = ?", (digest, row["key_id"]))
                conn.commit()
            else:
                row = None
        conn.close()
        if row:
            return {"key_id": row["key_id"], "org_id": row["org_id"], "name": row["name"], "role": row["role"]}
        return None

    get_api_key_by_token = validate_token

    # Compute Telemetry & Cost Metering
    @staticmethod
    def record_compute_telemetry(task: dict):
        conn = get_db()
        cursor = conn.cursor()
        created_at = task.get("created_at") or time.time()
        completed_at = task.get("completed_at") or time.time()
        started_at = task.get("started_at") or created_at
        duration = max(0.01, round(completed_at - started_at, 3))

        cpu = float(task.get("cpu") or 1.0)
        gpu = task.get("gpu")
        gpu_str = str(gpu) if gpu and gpu != "0" and gpu != "false" else ""

        # Rates: CPU $0.00004/core-sec, GPU $0.0008/gpu-sec
        cpu_cost = duration * cpu * 0.00004
        gpu_cost = duration * (0.0008 if gpu_str else 0.0)
        total_cost = round(cpu_cost + gpu_cost, 6)

        try:
            cursor.execute("""
            INSERT INTO compute_telemetry (
                task_id, org_id, app_name, function_name, worker_id,
                duration_seconds, cpu_cores, gpu_device, estimated_cost_usd, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT (task_id) DO UPDATE SET
                org_id = EXCLUDED.org_id,
                app_name = EXCLUDED.app_name,
                function_name = EXCLUDED.function_name,
                worker_id = EXCLUDED.worker_id,
                duration_seconds = EXCLUDED.duration_seconds,
                cpu_cores = EXCLUDED.cpu_cores,
                gpu_device = EXCLUDED.gpu_device,
                estimated_cost_usd = EXCLUDED.estimated_cost_usd,
                created_at = EXCLUDED.created_at
            """, (
                task["task_id"], task.get("org_id") or "default-org",
                task.get("app_name", "default"), task.get("function_name", "fn"),
                task.get("worker_id", "local"), duration, cpu, gpu_str, total_cost, completed_at
            ))
            conn.commit()
        except Exception:
            log.warning("Could not record compute telemetry for task %s", str(task.get("task_id"))[:8], exc_info=True)
        finally:
            conn.close()

    @staticmethod
    def get_compute_summary(org_id: Optional[str] = None) -> dict:
        conn = get_db()
        cursor = conn.cursor()
        where_clause = " WHERE org_id = ?" if org_id else ""
        params = (org_id,) if org_id else ()
        cursor.execute(f"""
        SELECT
            COUNT(*) as total_tasks,
            SUM(duration_seconds) as total_duration,
            SUM(duration_seconds * cpu_cores) as total_cpu_seconds,
            SUM(CASE WHEN gpu_device != '' THEN duration_seconds ELSE 0 END) as total_gpu_seconds,
            SUM(estimated_cost_usd) as total_estimated_cost
        FROM compute_telemetry{where_clause}
        """, params)
        row = cursor.fetchone()
        tot_tasks = row["total_tasks"] or 0
        tot_duration = round(row["total_duration"] or 0, 2)
        tot_cpu_sec = round(row["total_cpu_seconds"] or 0, 2)
        tot_gpu_sec = round(row["total_gpu_seconds"] or 0, 2)
        tot_cost = round(row["total_estimated_cost"] or 0, 4)

        cursor.execute(f"""
        SELECT
            app_name,
            COUNT(*) as task_count,
            SUM(duration_seconds) as duration,
            SUM(estimated_cost_usd) as cost
        FROM compute_telemetry{where_clause}
        GROUP BY app_name
        ORDER BY cost DESC
        LIMIT 10
        """, params)
        apps_breakdown = [
            {
                "app_name": r["app_name"],
                "task_count": r["task_count"],
                "duration": round(r["duration"] or 0, 2),
                "cost": round(r["cost"] or 0, 4)
            }
            for r in cursor.fetchall()
        ]

        conn.close()
        return {
            "total_tasks": tot_tasks,
            "total_duration_seconds": tot_duration,
            "total_cpu_seconds": tot_cpu_sec,
            "total_gpu_seconds": tot_gpu_sec,
            "total_estimated_cost_usd": tot_cost,
            "apps": apps_breakdown
        }

    @staticmethod
    def save_workflow(wf: dict):
        with db_transaction(immediate=True) as (_, cursor):
            cursor.execute("""
                INSERT INTO workflows (workflow_id, org_id, name, app_name, status, created_at, completed_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (workflow_id) DO NOTHING
            """, (
                wf["workflow_id"],
                wf.get("org_id") or "default-org",
                wf.get("name", "workflow"),
                wf.get("app_name", "default"),
                wf.get("status", "RUNNING"),
                wf.get("created_at", time.time()),
                wf.get("completed_at"),
            ))
            if cursor.rowcount != 1:
                raise ValueError("Workflow ID already exists")

    @staticmethod
    def finish_workflow(workflow_id: str, org_id: str, status: str, completed_at: float) -> None:
        with db_transaction(immediate=True) as (_, cursor):
            cursor.execute("""
                UPDATE workflows SET status = ?, completed_at = ?
                WHERE workflow_id = ? AND org_id = ? AND status = 'RUNNING'
                    AND EXISTS (SELECT 1 FROM workflow_steps WHERE workflow_id = ?
                                AND status = CASE WHEN ? = 'COMPLETED' THEN 'COMPLETED' ELSE 'FAILED' END)
                    AND (? = 'FAILED' OR NOT EXISTS (
                        SELECT 1 FROM workflow_steps WHERE workflow_id = ? AND status <> 'COMPLETED'
                    ))
            """, (status, completed_at, workflow_id, org_id, workflow_id, status, status, workflow_id))
            if cursor.rowcount != 1:
                raise ValueError("Workflow has no matching terminal step state")

    @staticmethod
    def update_workflow_step(workflow_id: str, step_name: str, task_id: Optional[str], status: str, duration_seconds: float = 0.0, result_json: str = "", error: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM workflow_steps WHERE workflow_id = ? AND step_name = ?", (workflow_id, step_name))
        existing = cursor.fetchone()
        now = time.time()
        # A run marked INTERRUPTED by a control-plane restart whose orchestrator is still alive
        # and reporting steps has resumed: put it back to RUNNING so it can finish normally.
        cursor.execute("UPDATE workflows SET status = 'RUNNING' WHERE workflow_id = ? AND status = 'INTERRUPTED'", (workflow_id,))
        if existing:
            cursor.execute("""
            UPDATE workflow_steps
            SET task_id = COALESCE(?, task_id), status = ?, duration_seconds = ?, result_json = ?, error = ?, updated_at = ?
            WHERE workflow_id = ? AND step_name = ?
            """, (task_id, status, duration_seconds, result_json, error, now, workflow_id, step_name))
        else:
            cursor.execute("""
            INSERT INTO workflow_steps (workflow_id, step_name, task_id, status, duration_seconds, result_json, error, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """, (workflow_id, step_name, task_id, status, duration_seconds, result_json, error, now))
        conn.commit()
        conn.close()

    @staticmethod
    def get_workflow(workflow_id: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM workflows WHERE workflow_id = ?", (workflow_id,))
        wf_row = cursor.fetchone()
        if not wf_row:
            conn.close()
            return None
        exact_id = wf_row["workflow_id"]
        cursor.execute("SELECT * FROM workflow_steps WHERE workflow_id = ? ORDER BY id ASC", (exact_id,))
        steps = [dict(r) for r in cursor.fetchall()]
        conn.close()
        res = dict(wf_row)
        res["steps"] = steps
        return res

    @staticmethod
    def list_workflows(limit: int = 50, org_id: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT * FROM workflows WHERE org_id = ? ORDER BY created_at DESC LIMIT ?", (org_id, limit))
        else:
            cursor.execute("SELECT * FROM workflows ORDER BY created_at DESC LIMIT ?", (limit,))
        workflows = [dict(r) for r in cursor.fetchall()]
        for wf in workflows:
            cursor.execute("SELECT step_name, status, duration_seconds FROM workflow_steps WHERE workflow_id = ?", (wf["workflow_id"],))
            wf["steps"] = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return workflows

    @staticmethod
    def recover_workflow(workflow_id: str) -> Optional[dict]:
        """Resets failed/interrupted steps of a workflow back to PENDING for server-side recovery."""
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM workflows WHERE workflow_id = ?", (workflow_id,))
        wf_row = cursor.fetchone()
        if not wf_row:
            conn.close()
            return None
        exact_id = wf_row["workflow_id"]
        now = time.time()
        cursor.execute(
            "UPDATE workflows SET status = 'RUNNING', completed_at = NULL WHERE workflow_id = ?",
            (exact_id,),
        )
        cursor.execute(
            """
            UPDATE workflow_steps
            SET status = 'PENDING', error = NULL, updated_at = ?
            WHERE workflow_id = ? AND status IN ('FAILED', 'RUNNING', 'INTERRUPTED')
            """,
            (now, exact_id),
        )
        reset_count = cursor.rowcount
        conn.commit()
        cursor.execute("SELECT * FROM workflows WHERE workflow_id = ?", (exact_id,))
        wf = dict(cursor.fetchone())
        cursor.execute("SELECT * FROM workflow_steps WHERE workflow_id = ? ORDER BY id ASC", (exact_id,))
        wf["steps"] = [dict(r) for r in cursor.fetchall()]
        wf["steps_reset"] = reset_count
        conn.close()
        return wf

    # ---------------- Artifact Registry Methods ----------------
    @staticmethod
    def save_artifact(name: str, version: str, manifest: dict, total_bytes: int, org_id: str = "default-org"):
        """Publishes an immutable artifact version.

        Returns "created" for the first writer, "unchanged" when the same manifest is registered
        again, and "conflict" when the version already exists with a different manifest.
        """
        org_id = org_id or "default-org"
        with db_transaction(immediate=True) as (_, cursor):
            cursor.execute("""
            INSERT INTO artifacts (org_id, name, version, manifest, total_bytes, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT (org_id, name, version) DO NOTHING
            """, (org_id, name, version, json.dumps(manifest), total_bytes, time.time()))
            if cursor.rowcount == 1:
                return "created"
            cursor.execute(
                "SELECT manifest, total_bytes FROM artifacts WHERE org_id = ? AND name = ? AND version = ?",
                (org_id, name, version),
            )
            row = cursor.fetchone()
        if row is None:
            return "conflict"
        stored = json.loads(row["manifest"]) if row["manifest"] else {}
        return "unchanged" if stored == manifest and row["total_bytes"] == total_bytes else "conflict"

    @staticmethod
    def get_artifact(name: str, version: Optional[str] = None, org_id: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
        if version and version != "latest":
            if org_id:
                cursor.execute("SELECT * FROM artifacts WHERE name = ? AND version = ? AND org_id = ?", (name, version, org_id))
            else:
                cursor.execute("SELECT * FROM artifacts WHERE name = ? AND version = ?", (name, version))
            row = cursor.fetchone()
        else:
            # Get latest version by created_at
            if org_id:
                cursor.execute("SELECT * FROM artifacts WHERE name = ? AND org_id = ? ORDER BY created_at DESC LIMIT 1", (name, org_id))
            else:
                cursor.execute("SELECT * FROM artifacts WHERE name = ? ORDER BY created_at DESC LIMIT 1", (name,))
            row = cursor.fetchone()
        conn.close()
        if not row:
            return None
        res = dict(row)
        res["org_id"] = res.get("org_id") or "default-org"
        res["manifest"] = json.loads(res["manifest"]) if res["manifest"] else {}
        return res

    @staticmethod
    def list_artifacts(org_id: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT name, version, org_id, total_bytes, created_at FROM artifacts WHERE org_id = ? ORDER BY name ASC, created_at DESC", (org_id,))
        else:
            cursor.execute("SELECT name, version, org_id, total_bytes, created_at FROM artifacts ORDER BY name ASC, created_at DESC")
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    @staticmethod
    def delete_artifact(name: str, version: Optional[str] = None, org_id: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
        if version and org_id:
            cursor.execute("DELETE FROM artifacts WHERE name = ? AND version = ? AND org_id = ?", (name, version, org_id))
        elif version:
            cursor.execute("DELETE FROM artifacts WHERE name = ? AND version = ?", (name, version))
        elif org_id:
            cursor.execute("DELETE FROM artifacts WHERE name = ? AND org_id = ?", (name, org_id))
        else:
            cursor.execute("DELETE FROM artifacts WHERE name = ?", (name,))
        conn.commit()
        conn.close()

    @staticmethod
    def save_artifact_blob(sha256: str, size_bytes: int, path: str, org_id: str):
        with db_transaction(immediate=True) as (_, cursor):
            cursor.execute("""
                INSERT INTO artifact_blobs (sha256, size_bytes, path, created_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (sha256) DO UPDATE SET
                    size_bytes = EXCLUDED.size_bytes,
                    path = EXCLUDED.path
            """, (sha256, size_bytes, path, time.time()))
            cursor.execute("""
                INSERT INTO artifact_blob_owners (sha256, org_id) VALUES (?, ?)
                ON CONFLICT (sha256, org_id) DO NOTHING
            """, (sha256, org_id))

    @staticmethod
    def get_artifact_blob(sha256: str, org_id: str):
        with closing(get_db()) as conn:
            row = conn.execute("""
                SELECT blob.* FROM artifact_blobs AS blob
                JOIN artifact_blob_owners AS owner ON owner.sha256 = blob.sha256
                WHERE blob.sha256 = ? AND owner.org_id = ?
            """, (sha256, org_id)).fetchone()
            return dict(row) if row else None

    # ---------------- HA Cluster Membership Methods ----------------
    # `ha_cluster_nodes` is a membership registry only (who is alive and where it can be reached).
    # Leadership is decided solely by the `scheduler_leader` lease in `scheduler_leases`
    # (see HACoordinator); the `role` reported for each node is derived from that lease.
    @staticmethod
    def register_ha_node(node_id: str, host: str, port: int, role: str = "FOLLOWER"):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO ha_cluster_nodes (node_id, host, port, role, last_heartbeat, is_active)
        VALUES (?, ?, ?, ?, ?, 1)
        ON CONFLICT (node_id) DO UPDATE SET
            host = EXCLUDED.host,
            port = EXCLUDED.port,
            role = EXCLUDED.role,
            last_heartbeat = EXCLUDED.last_heartbeat,
            is_active = 1
        """, (node_id, host, port, role, time.time()))
        conn.commit()
        conn.close()

    @staticmethod
    def heartbeat_ha_node(node_id: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE ha_cluster_nodes SET last_heartbeat = ?, is_active = 1 WHERE node_id = ?", (time.time(), node_id))
        conn.commit()
        conn.close()

    @staticmethod
    def deactivate_ha_node(node_id: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE ha_cluster_nodes SET is_active = 0, role = 'FOLLOWER' WHERE node_id = ?", (node_id,))
        conn.commit()
        conn.close()

    @staticmethod
    def expire_stale_ha_nodes(ttl_seconds: float = 15.0) -> dict:
        """Marks nodes without a heartbeat in `ttl_seconds` inactive. Never changes leadership."""
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute(
            "UPDATE ha_cluster_nodes SET is_active = 0 WHERE is_active = 1 AND (? - last_heartbeat) > ?",
            (now, ttl_seconds),
        )
        expired_count = cursor.rowcount
        conn.commit()
        conn.close()
        return {"expired_count": expired_count}

    @staticmethod
    def list_ha_nodes(ttl_seconds: float = 15.0, lease_name: str = "scheduler_leader"):
        """Lists registered nodes; `role` is LEADER only for the node holding an unexpired lease."""
        Database.expire_stale_ha_nodes(ttl_seconds=ttl_seconds)
        now = time.time()
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT holder_id, expires_at FROM scheduler_leases WHERE lease_name = ?", (lease_name,))
        lease = cursor.fetchone()
        holder = lease["holder_id"] if lease and lease["holder_id"] and float(lease["expires_at"]) >= now else None
        cursor.execute("SELECT * FROM ha_cluster_nodes ORDER BY last_heartbeat DESC")
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        for r in rows:
            r["role"] = "LEADER" if holder and r["node_id"] == holder else "FOLLOWER"
        rows.sort(key=lambda r: 0 if r["role"] == "LEADER" else 1)
        return rows

    @staticmethod
    def get_ha_node(node_id: str, ttl_seconds: float = 15.0):
        for n in Database.list_ha_nodes(ttl_seconds=ttl_seconds):
            if n["node_id"] == node_id:
                return n
        return None

    # ---------------- Billing & Micro-Metering Methods ----------------
    @staticmethod
    def _usd_to_cents(amount_usd: float) -> int:
        from decimal import Decimal, ROUND_HALF_UP
        return int((Decimal(str(amount_usd)) * Decimal("100")).quantize(Decimal("1"), rounding=ROUND_HALF_UP))

    @staticmethod
    def _ensure_org_and_wallet(cursor, org_id: str, initial_cents: int = 0) -> None:
        now = time.time()
        cursor.execute(
            "INSERT INTO organizations (org_id, name, created_at) VALUES (?, ?, ?) ON CONFLICT (org_id) DO NOTHING",
            (org_id, org_id, now),
        )
        cursor.execute(
            """
            INSERT INTO billing_wallets (
                org_id, balance_usd, total_spent_usd, auto_recharge,
                created_at, updated_at, balance_cents, total_spent_cents
            )
            VALUES (?, ?, ?, 0, ?, ?, ?, 0)
            ON CONFLICT (org_id) DO NOTHING
            """,
            (org_id, initial_cents / 100.0, 0.0, now, now, initial_cents),
        )

    @staticmethod
    def _lock_wallet(cursor, org_id: str) -> int:
        """Returns the wallet balance, holding the wallet row lock until the transaction ends.

        On PostgreSQL this serializes every adjustment of one wallet across control-plane processes,
        so an idempotency-key check sees adjustments committed by a concurrent request. SQLite already
        serializes writers with BEGIN IMMEDIATE.
        """
        suffix = " FOR UPDATE" if is_postgres() else ""
        cursor.execute(f"SELECT balance_cents FROM billing_wallets WHERE org_id = ?{suffix}", (org_id,))
        row = cursor.fetchone()
        return int(row["balance_cents"] or 0) if row else 0

    @staticmethod
    def get_wallet(org_id: str = "default-org") -> dict:
        with db_transaction(immediate=True) as (conn, cursor):
            init_cents = 5000 if org_id == "default-org" else 0
            Database._ensure_org_and_wallet(cursor, org_id, initial_cents=init_cents)
            cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
            row = cursor.fetchone()
            return dict(row) if row else {"org_id": org_id, "balance_usd": 0.0, "balance_cents": 0, "total_spent_usd": 0.0, "total_spent_cents": 0}

    @staticmethod
    def topup_wallet(org_id: str, amount_usd: float, description: str = "Wallet Top-Up", idempotency_key: Optional[str] = None) -> dict:
        import math
        import uuid
        if not math.isfinite(amount_usd) or amount_usd <= 0:
            raise ValueError("Credit amount must be finite and positive")
        cents = Database._usd_to_cents(amount_usd)
        if cents <= 0:
            raise ValueError("Top-up amount must be positive")
        now = time.time()
        with db_transaction(immediate=True) as (conn, cursor):
            Database._ensure_org_and_wallet(cursor, org_id, initial_cents=0)
            Database._lock_wallet(cursor, org_id)
            if idempotency_key:
                cursor.execute(
                    "SELECT transaction_id FROM billing_transactions WHERE org_id = ? AND idempotency_key = ?",
                    (org_id, idempotency_key),
                )
                if cursor.fetchone():
                    cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                    return dict(cursor.fetchone())

            cursor.execute(
                """
                UPDATE billing_wallets
                SET balance_cents = balance_cents + ?,
                    balance_usd = (balance_cents + ?) / 100.0,
                    updated_at = ?
                WHERE org_id = ?
                """,
                (cents, cents, now, org_id),
            )
            tx_id = f"tx_{uuid.uuid4().hex[:12]}"
            cursor.execute(
                """
                INSERT INTO billing_transactions (
                    transaction_id, org_id, amount_usd, amount_cents, type, description, task_id, idempotency_key, created_at
                )
                VALUES (?, ?, ?, ?, 'TOPUP', ?, NULL, ?, ?)
                """,
                (tx_id, org_id, cents / 100.0, cents, description, idempotency_key, now),
            )
            cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
            return dict(cursor.fetchone())

    @staticmethod
    def deduct_wallet(org_id: str, amount_usd: float, task_id: Optional[str] = None, description: str = "Compute Usage") -> bool:
        import math
        import uuid
        if not math.isfinite(amount_usd) or amount_usd <= 0:
            raise ValueError("Debit amount must be finite and positive")
        cents = Database._usd_to_cents(amount_usd)
        if cents == 0:
            return True
        now = time.time()
        with db_transaction(immediate=True) as (conn, cursor):
            init_cents = 5000 if org_id == "default-org" else 0
            Database._ensure_org_and_wallet(cursor, org_id, initial_cents=init_cents)
            Database._lock_wallet(cursor, org_id)
            if task_id is not None:
                cursor.execute(
                    "SELECT amount_cents, amount_usd FROM billing_transactions WHERE org_id = ? AND task_id = ? AND type = 'TASK_DEDUCTION'",
                    (org_id, task_id),
                )
                prior = cursor.fetchone()
                if prior is not None:
                    prior_cents = int(prior["amount_cents"]) if prior["amount_cents"] else Database._usd_to_cents(prior["amount_usd"])
                    if prior_cents != cents:
                        raise ValueError("Conflicting amount for previously charged task")
                    return True
            cursor.execute(
                """
                UPDATE billing_wallets
                SET balance_cents = balance_cents - ?,
                    total_spent_cents = total_spent_cents + ?,
                    balance_usd = (balance_cents - ?) / 100.0,
                    total_spent_usd = (total_spent_cents + ?) / 100.0,
                    updated_at = ?
                WHERE org_id = ? AND balance_cents >= ?
                """,
                (cents, cents, cents, cents, now, org_id, cents),
            )
            if cursor.rowcount == 0:
                return False
            tx_id = f"tx_{uuid.uuid4().hex[:12]}"
            cursor.execute(
                """
                INSERT INTO billing_transactions (
                    transaction_id, org_id, amount_usd, amount_cents, type, description, task_id, created_at
                )
                VALUES (?, ?, ?, ?, 'TASK_DEDUCTION', ?, ?, ?)
                """,
                (tx_id, org_id, cents / 100.0, cents, description, task_id, now),
            )
            return True

    @staticmethod
    def reconcile_refund_or_chargeback(
        org_id: str,
        amount_usd: float,
        *,
        kind: str = "REFUND",
        idempotency_key: Optional[str] = None,
        description: str = "Billing reconciliation",
    ) -> dict:
        import uuid
        cents = Database._usd_to_cents(amount_usd)
        if cents <= 0:
            raise ValueError("Amount must be positive")
        tx_type = kind.upper().strip()
        if tx_type not in ("REFUND", "CHARGEBACK"):
            raise ValueError("kind must be REFUND or CHARGEBACK")
        now = time.time()
        with db_transaction(immediate=True) as (conn, cursor):
            Database._ensure_org_and_wallet(cursor, org_id, initial_cents=0)
            balance_cents = Database._lock_wallet(cursor, org_id)
            if idempotency_key:
                cursor.execute(
                    "SELECT transaction_id FROM billing_transactions WHERE org_id = ? AND idempotency_key = ?",
                    (org_id, idempotency_key),
                )
                if cursor.fetchone():
                    cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                    return dict(cursor.fetchone())

            # REFUND credits back wallet; CHARGEBACK debits wallet (clamped at 0)
            if tx_type == "REFUND":
                cursor.execute(
                    """
                    UPDATE billing_wallets
                    SET balance_cents = balance_cents + ?,
                        balance_usd = (balance_cents + ?) / 100.0,
                        updated_at = ?
                    WHERE org_id = ?
                    """,
                    (cents, cents, now, org_id),
                )
            else:
                # The balance never goes below zero, so the ledger records the amount actually debited.
                if cents > balance_cents:
                    description = f"{description} (requested {cents} cents, debited {balance_cents})"
                cents = min(cents, balance_cents)
                cursor.execute(
                    """
                    UPDATE billing_wallets
                    SET balance_cents = balance_cents - ?,
                        balance_usd = (balance_cents - ?) / 100.0,
                        updated_at = ?
                    WHERE org_id = ?
                    """,
                    (cents, cents, now, org_id),
                )

            tx_id = f"tx_{uuid.uuid4().hex[:12]}"
            cursor.execute(
                """
                INSERT INTO billing_transactions (
                    transaction_id, org_id, amount_usd, amount_cents, type, description, task_id, idempotency_key, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (tx_id, org_id, cents / 100.0, cents, tx_type, description, idempotency_key, now),
            )
            cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
            return dict(cursor.fetchone())

    @staticmethod
    def set_org_budget(org_id: str, monthly_limit_usd: float, alert_threshold_pct: int = 80) -> dict:
        cents = Database._usd_to_cents(monthly_limit_usd)
        if cents <= 0:
            raise ValueError("Budget limit must be positive")
        now = time.time()
        with db_transaction(immediate=True) as (conn, cursor):
            Database._ensure_org_and_wallet(cursor, org_id, initial_cents=0)
            cursor.execute(
                """
                INSERT INTO org_budgets (org_id, monthly_limit_cents, alert_threshold_pct, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (org_id) DO UPDATE SET
                    monthly_limit_cents = EXCLUDED.monthly_limit_cents,
                    alert_threshold_pct = EXCLUDED.alert_threshold_pct,
                    updated_at = EXCLUDED.updated_at
                """,
                (org_id, cents, int(alert_threshold_pct), now),
            )
            cursor.execute("SELECT * FROM org_budgets WHERE org_id = ?", (org_id,))
            return dict(cursor.fetchone())

    @staticmethod
    def check_budget_allowed(org_id: str) -> dict:
        conn = get_db()
        cursor = conn.cursor()
        try:
            cursor.execute("SELECT monthly_limit_cents, alert_threshold_pct FROM org_budgets WHERE org_id = ?", (org_id,))
            b = cursor.fetchone()
            if not b:
                return {"allowed": True, "has_budget": False}
            cursor.execute("SELECT total_spent_cents FROM billing_wallets WHERE org_id = ?", (org_id,))
            w = cursor.fetchone()
            spent = int(w["total_spent_cents"]) if w and w["total_spent_cents"] is not None else 0
            limit_c = int(b["monthly_limit_cents"])
            pct = (spent / limit_c * 100.0) if limit_c > 0 else 0.0
            return {
                "allowed": spent < limit_c,
                "has_budget": True,
                "spent_cents": spent,
                "monthly_limit_cents": limit_c,
                "alert_triggered": pct >= int(b["alert_threshold_pct"]),
            }
        finally:
            cursor.close()
            conn.close()

    @staticmethod
    def record_project_cost(org_id: str, project_id: str, app_name: str, amount_usd: float) -> None:
        cents = Database._usd_to_cents(amount_usd)
        with db_transaction(immediate=True) as (conn, cursor):
            cursor.execute(
                """
                INSERT INTO project_cost_allocation (org_id, project_id, app_name, cost_cents, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (org_id, project_id, app_name, cents, time.time()),
            )

    @staticmethod
    def get_project_cost_allocation(org_id: str) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        try:
            cursor.execute(
                """
                SELECT project_id, app_name, COALESCE(SUM(cost_cents), 0) AS total_cost_cents
                FROM project_cost_allocation
                WHERE org_id = ?
                GROUP BY project_id, app_name
                ORDER BY total_cost_cents DESC
                """,
                (org_id,),
            )
            return [dict(r) for r in cursor.fetchall()]
        finally:
            cursor.close()
            conn.close()

    @staticmethod
    def list_transactions(org_id: str = "default-org", limit: int = 50) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM billing_transactions WHERE org_id = ? ORDER BY created_at DESC LIMIT ?", (org_id, limit))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    # ---------------- Registered LLM Engines Methods ----------------
    @staticmethod
    def _decode_gpu_val(raw):
        if raw in (None, "", "0", 0, False, "False", "false"):
            return False
        if raw in ("1", 1, True, "True", "true"):
            return True
        return str(raw)

    @staticmethod
    def save_registered_llm(
        model_id: str,
        app_name: str,
        function_name: str,
        engine: str = "vllm",
        context_length: int = 8192,
        payload_b64: str = "",
        image: str = "python:3.10-slim",
        image_recipe: Optional[dict] = None,
        gpu: Any = False,
        keep_warm: int = 0,
        timeout: int = 300,
        org_id: str = "default-org",
        invocation_meta: Optional[dict] = None,
    ):
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        if isinstance(gpu, bool):
            gpu_str = "1" if gpu else "0"
        elif gpu:
            gpu_str = str(gpu)
        else:
            gpu_str = "0"
        cursor.execute("""
        INSERT INTO registered_llms (
            model_id, org_id, app_name, function_name, engine, context_length, created_at,
            payload_b64, image, image_recipe, gpu, keep_warm, timeout, invocation_meta_json
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (model_id) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            app_name = EXCLUDED.app_name,
            function_name = EXCLUDED.function_name,
            engine = EXCLUDED.engine,
            context_length = EXCLUDED.context_length,
            created_at = EXCLUDED.created_at,
            payload_b64 = EXCLUDED.payload_b64,
            image = EXCLUDED.image,
            image_recipe = EXCLUDED.image_recipe,
            gpu = EXCLUDED.gpu,
            keep_warm = EXCLUDED.keep_warm,
            timeout = EXCLUDED.timeout,
            invocation_meta_json = EXCLUDED.invocation_meta_json
        """, (
            model_id, org_id or "default-org", app_name, function_name, engine, context_length, now,
            payload_b64 or "", image or "python:3.10-slim",
            json.dumps(image_recipe) if image_recipe else None,
            gpu_str, int(keep_warm or 0), int(timeout or 300),
            json.dumps(invocation_meta or {}),
        ))
        conn.commit()
        conn.close()

    @staticmethod
    def _hydrate_llm_row(row) -> dict:
        d = dict(row)
        d["org_id"] = d.get("org_id") or "default-org"
        d["gpu"] = Database._decode_gpu_val(d.get("gpu"))
        recipe_raw = d.get("image_recipe")
        try:
            d["image_recipe"] = json.loads(recipe_raw) if recipe_raw else None
        except Exception:
            d["image_recipe"] = None
        meta_raw = d.get("invocation_meta_json")
        try:
            d["invocation_meta"] = json.loads(meta_raw) if meta_raw else {}
        except Exception:
            d["invocation_meta"] = {}
        return d

    @staticmethod
    def list_registered_llms(org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT * FROM registered_llms WHERE org_id = ? ORDER BY created_at DESC", (org_id,))
        else:
            cursor.execute("SELECT * FROM registered_llms ORDER BY created_at DESC")
        rows = [Database._hydrate_llm_row(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    @staticmethod
    def get_registered_llm(model_id: str) -> Optional[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM registered_llms WHERE model_id = ?", (model_id,))
        row = cursor.fetchone()
        conn.close()
        return Database._hydrate_llm_row(row) if row else None

    # ---------------- Programmatic Sandboxes Methods ----------------
    @staticmethod
    def save_sandbox(sandbox_id: str, app_name: str, worker_id: str, image: str, status: str = "RUNNING", timeout: int = 600, cpu: float = 1.0, memory: str = "2GiB", org_id: str = "default-org", runtime: str = "docker") -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        org = org_id or "default-org"
        cursor.execute("""
        INSERT INTO sandboxes (sandbox_id, org_id, runtime, app_name, worker_id, image, status, timeout, cpu, memory, created_at, terminated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        ON CONFLICT (sandbox_id) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            runtime = EXCLUDED.runtime,
            app_name = EXCLUDED.app_name,
            worker_id = EXCLUDED.worker_id,
            image = EXCLUDED.image,
            status = EXCLUDED.status,
            timeout = EXCLUDED.timeout,
            cpu = EXCLUDED.cpu,
            memory = EXCLUDED.memory,
            created_at = EXCLUDED.created_at,
            terminated_at = NULL
        """, (sandbox_id, org, runtime or "docker", app_name, worker_id, image, status, timeout, cpu, memory, now))
        conn.commit()
        conn.close()
        return {
            "sandbox_id": sandbox_id,
            "runtime": runtime,
            "org_id": org,
            "app_name": app_name,
            "worker_id": worker_id,
            "image": image,
            "status": status,
            "timeout": timeout,
            "cpu": cpu,
            "memory": memory,
            "created_at": now
        }

    @staticmethod
    def get_sandbox(sandbox_id: str) -> Optional[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM sandboxes WHERE sandbox_id = ?", (sandbox_id,))
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None

    @staticmethod
    def update_sandbox_status(sandbox_id: str, status: str, terminated: bool = False):
        conn = get_db()
        cursor = conn.cursor()
        now = time.time() if terminated else None
        if terminated:
            cursor.execute("UPDATE sandboxes SET status = ?, terminated_at = ? WHERE sandbox_id = ?", (status, now, sandbox_id))
        else:
            cursor.execute("UPDATE sandboxes SET status = ? WHERE sandbox_id = ?", (status, sandbox_id))
        conn.commit()
        conn.close()

    @staticmethod
    def list_sandboxes(app_name: Optional[str] = None, status: Optional[str] = None, org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        query = "SELECT * FROM sandboxes WHERE 1=1"
        params = []
        if org_id:
            query += " AND org_id = ?"
            params.append(org_id)
        if app_name:
            query += " AND app_name = ?"
            params.append(app_name)
        if status:
            query += " AND status = ?"
            params.append(status)
        query += " ORDER BY created_at DESC"
        cursor.execute(query, tuple(params))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    @staticmethod
    def list_expired_running_sandboxes(now: Optional[float] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        ts = now if now is not None else time.time()
        cursor.execute(
            "SELECT * FROM sandboxes WHERE status = 'RUNNING' AND timeout > 0 AND (created_at + timeout) <= ?",
            (ts,),
        )
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    # ---------------- Dynamic LoRA Adapters Methods ----------------
    @staticmethod
    def save_lora_adapter(adapter_id: str, base_model: str, app_name: str, adapter_path: str = "", config_json: str = "{}", payload_b64: str = "", org_id: str = "default-org") -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        org = org_id or "default-org"
        cursor.execute("""
        INSERT INTO lora_adapters (adapter_id, org_id, base_model, app_name, adapter_path, config_json, created_at, payload_b64)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (adapter_id) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            base_model = EXCLUDED.base_model,
            app_name = EXCLUDED.app_name,
            adapter_path = EXCLUDED.adapter_path,
            config_json = EXCLUDED.config_json,
            created_at = EXCLUDED.created_at,
            payload_b64 = EXCLUDED.payload_b64
        """, (adapter_id, org, base_model, app_name, adapter_path, config_json, now, payload_b64 or ""))
        conn.commit()
        conn.close()
        return {
            "adapter_id": adapter_id,
            "org_id": org,
            "base_model": base_model,
            "app_name": app_name,
            "adapter_path": adapter_path,
            "created_at": now
        }

    @staticmethod
    def get_lora_adapter(adapter_id: str) -> Optional[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM lora_adapters WHERE adapter_id = ?", (adapter_id,))
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None

    @staticmethod
    def list_lora_adapters(base_model: Optional[str] = None, org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        query = "SELECT * FROM lora_adapters WHERE 1=1"
        params = []
        if org_id:
            query += " AND org_id = ?"
            params.append(org_id)
        if base_model:
            query += " AND base_model = ?"
            params.append(base_model)
        query += " ORDER BY created_at DESC"
        cursor.execute(query, tuple(params))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    # ---------------- Custom Vanity Domains Methods ----------------
    @staticmethod
    def add_custom_domain(
        domain: str,
        app_name: str,
        endpoint_name: str,
        ssl_status: str = "ACTIVE",
        cert_path: Optional[str] = None,
        key_path: Optional[str] = None,
        cert_fingerprint: Optional[str] = None,
        cert_expires_at: Optional[float] = None,
        org_id: str = "default-org",
    ) -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        expires_at = cert_expires_at if cert_expires_at is not None else (now + 90 * 86400)
        dom_clean = domain.lower().strip()
        org = org_id or "default-org"
        cursor.execute("""
        INSERT INTO custom_domains (
            domain, org_id, app_name, endpoint_name, ssl_status, cert_expires_at, created_at,
            cert_path, key_path, cert_fingerprint
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (domain) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            app_name = EXCLUDED.app_name,
            endpoint_name = EXCLUDED.endpoint_name,
            ssl_status = EXCLUDED.ssl_status,
            cert_expires_at = EXCLUDED.cert_expires_at,
            created_at = EXCLUDED.created_at,
            cert_path = EXCLUDED.cert_path,
            key_path = EXCLUDED.key_path,
            cert_fingerprint = EXCLUDED.cert_fingerprint
        """, (dom_clean, org, app_name, endpoint_name, ssl_status, expires_at, now, cert_path, key_path, cert_fingerprint))
        conn.commit()
        conn.close()
        return {
            "domain": dom_clean,
            "org_id": org,
            "app_name": app_name,
            "endpoint_name": endpoint_name,
            "ssl_status": ssl_status,
            "cert_path": cert_path,
            "key_path": key_path,
            "cert_fingerprint": cert_fingerprint,
            "cert_expires_at": expires_at,
            "created_at": now
        }

    @staticmethod
    def save_acme_challenge(token: str, domain: str, key_authorization: str) -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute(
            """
            INSERT INTO acme_challenges (token, domain, key_authorization, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (token) DO UPDATE SET
                domain = EXCLUDED.domain,
                key_authorization = EXCLUDED.key_authorization,
                created_at = EXCLUDED.created_at
            """,
            (token, domain.lower().strip(), key_authorization, now),
        )
        conn.commit()
        conn.close()
        return {"token": token, "domain": domain.lower().strip(), "key_authorization": key_authorization, "created_at": now}

    @staticmethod
    def get_acme_challenge(token: str) -> Optional[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM acme_challenges WHERE token = ?", (token,))
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None

    @staticmethod
    def get_custom_domain(domain: str) -> Optional[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM custom_domains WHERE domain = ?", (domain.lower().strip(),))
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None

    @staticmethod
    def list_custom_domains(app_name: Optional[str] = None, org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        query = "SELECT * FROM custom_domains WHERE 1=1"
        params = []
        if org_id:
            query += " AND org_id = ?"
            params.append(org_id)
        if app_name:
            query += " AND app_name = ?"
            params.append(app_name)
        query += " ORDER BY created_at DESC"
        cursor.execute(query, tuple(params))
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    @staticmethod
    def delete_custom_domain(domain: str) -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM custom_domains WHERE domain = ?", (domain.lower().strip(),))
        changed = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return changed

    @staticmethod
    def create_payment_binding(org_id: str, amount_usd: float, currency: str = "usd", binding_id: Optional[str] = None) -> dict:
        import uuid
        cents = Database._usd_to_cents(amount_usd)
        if cents <= 0:
            raise ValueError("Payment binding amount must be positive")
        bid = binding_id or f"cs_srv_{uuid.uuid4().hex[:16]}"
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            Database._ensure_org_and_wallet(cur, org_id, initial_cents=0)
            cur.execute(
                """
                INSERT INTO payment_bindings (binding_id, org_id, amount_cents, currency, status, refunded_cents, created_at)
                VALUES (?, ?, ?, ?, 'PENDING', 0, ?)
                """,
                (bid, org_id, cents, currency.lower().strip(), now),
            )
            cur.execute("SELECT * FROM payment_bindings WHERE binding_id = ?", (bid,))
            return dict(cur.fetchone())

    @staticmethod
    def reconcile_stripe_payment(
        event_id: str,
        event_type: str,
        binding_id: str,
        amount_cents: int,
        currency: str,
        refunded_total_cents: int = 0,
        payment_intent_id: Optional[str] = None,
        charge_id: Optional[str] = None,
    ) -> dict:
        import uuid
        now = time.time()
        idem_key = f"stripe:{event_id}"
        with db_transaction(immediate=True) as (conn, cur):
            lock_suffix = " FOR UPDATE" if conn.is_postgres else ""
            binding = None
            if binding_id:
                cur.execute(f"SELECT * FROM payment_bindings WHERE binding_id = ?{lock_suffix}", (binding_id,))
                binding = cur.fetchone()
            if not binding and payment_intent_id:
                cur.execute(f"SELECT * FROM payment_bindings WHERE payment_intent_id = ?{lock_suffix}", (payment_intent_id,))
                binding = cur.fetchone()
            if not binding and charge_id:
                cur.execute(f"SELECT * FROM payment_bindings WHERE charge_id = ?{lock_suffix}", (charge_id,))
                binding = cur.fetchone()
            if not binding:
                raise KeyError(f"Server-created payment binding not found (binding={binding_id}, pi={payment_intent_id}, ch={charge_id})")
            resolved_binding_id = binding["binding_id"]
            org_id = binding["org_id"]
            if str(binding["currency"]).lower() != currency.lower():
                raise ValueError("Currency mismatch against server-created payment binding")

            if event_type == "checkout.session.completed":
                if int(binding["amount_cents"]) != int(amount_cents):
                    raise ValueError("Amount mismatch against server-created payment binding")
                cur.execute(
                    "SELECT transaction_id FROM billing_transactions WHERE org_id = ? AND idempotency_key = ?",
                    (org_id, idem_key),
                )
                if cur.fetchone():
                    cur.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                    return {"status": "ALREADY_SETTLED", "org_id": org_id, "wallet": dict(cur.fetchone())}

                # Payment-level atomic deduplication: only PENDING -> SETTLED transitions may credit!
                cur.execute(
                    """
                    UPDATE payment_bindings
                    SET status = 'SETTLED',
                        settled_at = ?,
                        payment_intent_id = COALESCE(?, payment_intent_id),
                        charge_id = COALESCE(?, charge_id)
                    WHERE binding_id = ? AND status = 'PENDING'
                    """,
                    (now, payment_intent_id, charge_id, resolved_binding_id),
                )
                if cur.rowcount == 1:
                    Database._ensure_org_and_wallet(cur, org_id, initial_cents=0)
                    cur.execute(
                        """
                        UPDATE billing_wallets
                        SET balance_cents = balance_cents + ?,
                            balance_usd = (balance_cents + ?) / 100.0,
                            updated_at = ?
                        WHERE org_id = ?
                        """,
                        (amount_cents, amount_cents, now, org_id),
                    )
                    cur.execute(
                        """
                        INSERT INTO billing_transactions
                            (transaction_id, org_id, amount_usd, amount_cents, type, description, idempotency_key, created_at)
                        VALUES (?, ?, ?, ?, 'CREDIT', ?, ?, ?)
                        """,
                        (f"tx_{uuid.uuid4().hex[:12]}", org_id, amount_cents / 100.0, amount_cents, f"Stripe {event_id}", idem_key, now),
                    )
                    status_label = "RECONCILED_CREDIT"
                else:
                    status_label = "ALREADY_SETTLED"
                cur.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                return {"status": status_label, "org_id": org_id, "wallet": dict(cur.fetchone())}

            if event_type in ("charge.refunded", "charge.dispute.created"):
                already_refunded = int(binding["refunded_cents"] or 0)
                capped_total = min(int(refunded_total_cents), int(binding["amount_cents"]))
                delta_cents = max(0, capped_total - already_refunded)
                cur.execute(
                    "SELECT transaction_id FROM billing_transactions WHERE org_id = ? AND idempotency_key = ?",
                    (org_id, idem_key),
                )
                if delta_cents > 0 and not cur.fetchone():
                    cur.execute(
                        "UPDATE payment_bindings SET refunded_cents = ?, status = 'REFUNDED' WHERE binding_id = ? AND refunded_cents = ?",
                        (already_refunded + delta_cents, resolved_binding_id, already_refunded),
                    )
                    if cur.rowcount == 1:
                        # The wallet never goes below zero, so the ledger records the amount actually debited.
                        Database._ensure_org_and_wallet(cur, org_id, initial_cents=0)
                        debit_cents = min(delta_cents, Database._lock_wallet(cur, org_id))
                        cur.execute(
                            """
                            UPDATE billing_wallets
                            SET balance_cents = balance_cents - ?,
                                balance_usd = (balance_cents - ?) / 100.0,
                                updated_at = ?
                            WHERE org_id = ?
                            """,
                            (debit_cents, debit_cents, now, org_id),
                        )
                        kind = "REFUND" if event_type == "charge.refunded" else "CHARGEBACK"
                        desc = f"Stripe {event_type} {event_id}"
                        if debit_cents != delta_cents:
                            desc += f" (refunded {delta_cents} cents, debited {debit_cents})"
                        cur.execute(
                            """
                            INSERT INTO billing_transactions
                                (transaction_id, org_id, amount_usd, amount_cents, type, description, idempotency_key, created_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (f"tx_{uuid.uuid4().hex[:12]}", org_id, -(debit_cents / 100.0), -debit_cents, kind, desc, idem_key, now),
                        )
                cur.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
                return {"status": "RECONCILED_REFUND", "delta_cents": delta_cents, "org_id": org_id, "wallet": dict(cur.fetchone())}

            return {"status": "IGNORED_EVENT", "org_id": org_id}

