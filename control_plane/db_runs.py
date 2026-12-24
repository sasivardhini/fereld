"""Workflows, artifacts, sandboxes and control-plane nodes."""

from __future__ import annotations

import json
import time
from contextlib import closing
from typing import List, Optional

from .db_backend import db_transaction, get_db


class RunStore:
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
                cursor.execute("SELECT status, completed_at FROM workflows WHERE workflow_id = ? AND org_id = ?",
                               (workflow_id, org_id))
                row = cursor.fetchone()
                if not row or row["status"] != status or row["completed_at"] != completed_at:
                    raise ValueError("Workflow has no matching terminal step state")

    @staticmethod
    def update_workflow_step(workflow_id: str, step_name: str, task_id: Optional[str], status: str, duration_seconds: float = 0.0, result_json: str = "", error: Optional[str] = None):
        with db_transaction(immediate=True) as (_, cursor):
            # Serialize the step update against completion, including duplicate deliveries.
            cursor.execute("UPDATE workflows SET status = CASE WHEN status = 'INTERRUPTED' THEN 'RUNNING' "
                           "ELSE status END WHERE workflow_id = ? AND status <> 'COMPLETED'", (workflow_id,))
            if cursor.rowcount != 1:
                raise ValueError("Workflow no longer accepts steps")
            cursor.execute("SELECT id FROM workflow_steps WHERE workflow_id = ? AND step_name = ?", (workflow_id, step_name))
            existing = cursor.fetchone()
            now = time.time()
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

    @staticmethod
    def save_artifact(name: str, version: str, manifest: dict, total_bytes: int, org_id: str = "default-org"):
        """Create an immutable version. Only an identical retry may reuse the key."""
        org_id = org_id or "default-org"
        with db_transaction(immediate=True) as (conn, cursor):
            cursor.execute("""
                INSERT INTO artifacts (org_id, name, version, manifest, total_bytes, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT (org_id, name, version) DO NOTHING
            """, (org_id, name, version, json.dumps(manifest), total_bytes, time.time()))
            if cursor.rowcount == 1:
                return True
            cursor.execute(
                "SELECT manifest, total_bytes FROM artifacts WHERE org_id = ? AND name = ? AND version = ?"
                + (" FOR UPDATE" if conn.is_postgres else ""),
                (org_id, name, version),
            )
            existing = cursor.fetchone()
            return (existing is not None and existing["total_bytes"] == total_bytes
                    and json.loads(existing["manifest"]) == manifest)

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

    @classmethod
    def list_ha_nodes(cls, ttl_seconds: float = 15.0, lease_name: str = "scheduler_leader"):
        """Lists registered nodes; `role` is LEADER only for the node holding an unexpired lease."""
        cls.expire_stale_ha_nodes(ttl_seconds=ttl_seconds)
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

    @classmethod
    def get_ha_node(cls, node_id: str, ttl_seconds: float = 15.0):
        for n in cls.list_ha_nodes(ttl_seconds=ttl_seconds):
            if n["node_id"] == node_id:
                return n
        return None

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
