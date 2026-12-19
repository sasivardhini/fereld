"""
High Availability (HA) Coordinator for Fereld Control Plane Replicas.

Provides:
- Atomic scheduler leadership leases (`scheduler_leases`) preventing split-brain scheduling
- Automatic leader failover with monotonic fencing tokens
- Cross-replica worker message routing (`replica_messages`)
- Graceful shutdown & workload draining
"""

from __future__ import annotations

import json
import os
import socket
import time
from typing import Any, Dict, List, Optional

from .db_backend import db_transaction, get_db

CURRENT_NODE_ID = os.getenv("FERELD_NODE_ID", f"cp-{socket.gethostname()[:8]}-{os.getpid()}")


class HACoordinator:
    """Manages control-plane leadership leases, draining, and cross-replica worker routing."""

    _draining_local: bool = False
    # Fencing token this process last acquired per (lease_name, holder_id). A lease is renewed only
    # by the process that holds that token, so a paused process and its replacement started with the
    # same FERELD_NODE_ID can never both renew one lease and both act as leader.
    _held_tokens: Dict[tuple, int] = {}

    @classmethod
    def get_node_id(cls) -> str:
        return os.getenv("FERELD_NODE_ID", CURRENT_NODE_ID)

    @classmethod
    def is_draining(cls) -> bool:
        return cls._draining_local

    @classmethod
    def set_draining(cls, draining: bool = True, node_id: Optional[str] = None) -> None:
        cls._draining_local = draining
        nid = node_id or cls.get_node_id()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE ha_cluster_nodes SET draining = ? WHERE node_id = ?",
                (1 if draining else 0, nid),
            )

    @staticmethod
    def try_acquire_or_renew_lease(
        lease_name: str = "scheduler_leader",
        holder_id: Optional[str] = None,
        ttl_seconds: float = 15.0,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Atomically acquires or renews the leadership lease in PostgreSQL/SQLite.
        Prevents split-brain: at most one holder can own `lease_name` for any `now <= expires_at`.
        """
        nid = holder_id or HACoordinator.get_node_id()
        ts = now if now is not None else time.time()
        expires_at = ts + ttl_seconds

        with db_transaction(immediate=True) as (conn, cur):
            transfer_to = HACoordinator._active_transfer_target(cur, lease_name, ts)
            if transfer_to and transfer_to != nid:
                # A leadership transfer to another node is pending: the current holder steps down
                # here (between scheduler iterations, never mid-iteration) and no other node may take
                # the lease. The row and fencing token are kept, so the target's token is strictly higher.
                cur.execute(
                    "UPDATE scheduler_leases SET holder_id = '', expires_at = 0 WHERE lease_name = ? AND holder_id = ?",
                    (lease_name, nid),
                )
                stepped_down = cur.rowcount > 0
                cur.execute("SELECT * FROM scheduler_leases WHERE lease_name = ?", (lease_name,))
                row = cur.fetchone()
                row = dict(row) if row else {"holder_id": "", "fencing_token": 0, "acquired_at": 0.0, "expires_at": 0.0}
                return {
                    "lease_name": lease_name,
                    "is_leader": False,
                    "holder_id": row["holder_id"],
                    "fencing_token": int(row["fencing_token"]),
                    "acquired_at": float(row["acquired_at"]),
                    "expires_at": float(row["expires_at"]),
                    "transfer_pending_to": transfer_to,
                    "stepped_down": stepped_down,
                }
            my_token = HACoordinator._held_tokens.get((lease_name, nid), -1)
            # Renewal: same holder, same token, not yet expired -> keep the token. Anything else that
            # takes the lease (another node, or this node id after expiry or from a new process)
            # gets a strictly higher token.
            cur.execute(
                """
                INSERT INTO scheduler_leases (lease_name, holder_id, fencing_token, acquired_at, expires_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT (lease_name) DO UPDATE SET
                    fencing_token = CASE
                        WHEN scheduler_leases.holder_id = EXCLUDED.holder_id
                             AND scheduler_leases.fencing_token = ?
                             AND scheduler_leases.expires_at >= ?
                        THEN scheduler_leases.fencing_token
                        ELSE scheduler_leases.fencing_token + 1
                    END,
                    acquired_at = CASE
                        WHEN scheduler_leases.holder_id = EXCLUDED.holder_id
                             AND scheduler_leases.fencing_token = ?
                             AND scheduler_leases.expires_at >= ?
                        THEN scheduler_leases.acquired_at
                        ELSE EXCLUDED.acquired_at
                    END,
                    holder_id = EXCLUDED.holder_id,
                    expires_at = EXCLUDED.expires_at
                WHERE (scheduler_leases.holder_id = ? AND scheduler_leases.fencing_token = ?)
                   OR scheduler_leases.expires_at < ?
                """,
                (lease_name, nid, ts, expires_at, my_token, ts, my_token, ts, nid, my_token, ts),
            )
            cur.execute("SELECT * FROM scheduler_leases WHERE lease_name = ?", (lease_name,))
            row = dict(cur.fetchone())
            is_leader = row["holder_id"] == nid and float(row["expires_at"]) >= ts
            if is_leader and (int(row["fencing_token"]) == my_token or float(row["acquired_at"]) == ts):
                HACoordinator._held_tokens[(lease_name, nid)] = int(row["fencing_token"])
            else:
                # Held by this node id but under a token another process acquired: not ours.
                is_leader = False
                HACoordinator._held_tokens.pop((lease_name, nid), None)
            if transfer_to == nid and is_leader:
                # The transfer target now holds the lease: the request is fulfilled.
                cur.execute("DELETE FROM scheduler_leases WHERE lease_name = ?", (HACoordinator.transfer_lease_name(lease_name),))
            return {
                "lease_name": lease_name,
                "is_leader": is_leader,
                "holder_id": row["holder_id"],
                "fencing_token": int(row["fencing_token"]),
                "acquired_at": float(row["acquired_at"]),
                "expires_at": float(row["expires_at"]),
            }

    @staticmethod
    def still_leader(
        fencing_token: int,
        lease_name: str = "scheduler_leader",
        holder_id: Optional[str] = None,
        now: Optional[float] = None,
    ) -> bool:
        """True only if this node still holds `lease_name` with the same fencing token and the lease
        has not expired. Leader-only work checks this between steps, so a leader that was paused past
        its TTL (and replaced) stops instead of finishing the iteration."""
        nid = holder_id or HACoordinator.get_node_id()
        ts = now if now is not None else time.time()
        with db_transaction() as (conn, cur):
            cur.execute(
                "SELECT holder_id, fencing_token, expires_at FROM scheduler_leases WHERE lease_name = ?",
                (lease_name,),
            )
            row = cur.fetchone()
        if not row:
            return False
        row = dict(row)
        return row["holder_id"] == nid and int(row["fencing_token"]) == int(fencing_token) and float(row["expires_at"]) >= ts

    # ---------------- Leadership transfer ----------------
    # A transfer request is stored as a companion row `<lease_name>:transfer` in `scheduler_leases`
    # whose holder_id is the target node and whose expires_at is the request deadline. It never grants
    # leadership by itself: the target still has to win the normal atomic lease upsert, so there is at
    # most one holder at any instant and the fencing token still increases on every change of holder.

    @staticmethod
    def transfer_lease_name(lease_name: str) -> str:
        return f"{lease_name}:transfer"

    @staticmethod
    def _active_transfer_target(cur, lease_name: str, ts: float) -> Optional[str]:
        cur.execute(
            "SELECT holder_id, expires_at FROM scheduler_leases WHERE lease_name = ?",
            (HACoordinator.transfer_lease_name(lease_name),),
        )
        row = cur.fetchone()
        if not row or not row["holder_id"] or float(row["expires_at"]) < ts:
            return None
        return row["holder_id"]

    @staticmethod
    def request_lease_transfer(
        target_id: str,
        lease_name: str = "scheduler_leader",
        timeout_seconds: float = 30.0,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """
        Asks the current holder of `lease_name` to step down in favour of `target_id`.

        Until the request expires (`timeout_seconds`), the holder releases the lease on its next renewal
        and only `target_id` may acquire it. Returns the lease state at request time.
        """
        if not target_id:
            raise ValueError("target_id is required")
        ts = now if now is not None else time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT * FROM scheduler_leases WHERE lease_name = ?", (lease_name,))
            row = cur.fetchone()
            current = dict(row) if row else None
            if current and current["holder_id"] == target_id and float(current["expires_at"]) >= ts:
                cur.execute("DELETE FROM scheduler_leases WHERE lease_name = ?", (HACoordinator.transfer_lease_name(lease_name),))
                return {"requested": False, "already_leader": True, "lease": current}
            cur.execute(
                """
                INSERT INTO scheduler_leases (lease_name, holder_id, fencing_token, acquired_at, expires_at)
                VALUES (?, ?, 1, ?, ?)
                ON CONFLICT (lease_name) DO UPDATE SET
                    holder_id = EXCLUDED.holder_id,
                    acquired_at = EXCLUDED.acquired_at,
                    expires_at = EXCLUDED.expires_at
                """,
                (HACoordinator.transfer_lease_name(lease_name), target_id, ts, ts + timeout_seconds),
            )
            return {"requested": True, "already_leader": False, "lease": current}

    @staticmethod
    def cancel_lease_transfer(lease_name: str = "scheduler_leader", target_id: Optional[str] = None) -> bool:
        """Withdraws a pending transfer (optionally only if it still targets `target_id`)."""
        with db_transaction(immediate=True) as (conn, cur):
            if target_id is None:
                cur.execute("DELETE FROM scheduler_leases WHERE lease_name = ?", (HACoordinator.transfer_lease_name(lease_name),))
            else:
                cur.execute(
                    "DELETE FROM scheduler_leases WHERE lease_name = ? AND holder_id = ?",
                    (HACoordinator.transfer_lease_name(lease_name), target_id),
                )
            return cur.rowcount > 0

    @staticmethod
    def get_pending_transfer(lease_name: str = "scheduler_leader", now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        ts = now if now is not None else time.time()
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT holder_id, acquired_at, expires_at FROM scheduler_leases WHERE lease_name = ?",
                (HACoordinator.transfer_lease_name(lease_name),),
            )
            row = cur.fetchone()
            if not row or not row["holder_id"] or float(row["expires_at"]) < ts:
                return None
            return {"target_id": row["holder_id"], "requested_at": float(row["acquired_at"]), "deadline": float(row["expires_at"])}
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def release_lease(lease_name: str = "scheduler_leader", holder_id: Optional[str] = None) -> bool:
        """Releases leadership while preserving the row & fencing_token so tokens never reset."""
        nid = holder_id or HACoordinator.get_node_id()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE scheduler_leases SET holder_id = '', expires_at = 0 WHERE lease_name = ? AND holder_id = ?",
                (lease_name, nid),
            )
            return cur.rowcount > 0

    @staticmethod
    def get_lease_status(lease_name: str = "scheduler_leader", now: Optional[float] = None) -> Optional[Dict[str, Any]]:
        ts = now if now is not None else time.time()
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM scheduler_leases WHERE lease_name = ?", (lease_name,))
            row = cur.fetchone()
            if not row:
                return None
            d = dict(row)
            d["is_active"] = float(d["expires_at"]) >= ts
            return d
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def set_worker_owner_node(worker_id: str, node_id: Optional[str] = None) -> None:
        nid = node_id or HACoordinator.get_node_id()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE workers_state SET control_plane_node_id = ? WHERE worker_id = ?",
                (nid, worker_id),
            )

    @staticmethod
    def get_worker_owner_node(worker_id: str) -> Optional[str]:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT control_plane_node_id FROM workers_state WHERE worker_id = ? AND status = 'ONLINE'",
                (worker_id,),
            )
            row = cur.fetchone()
            return row["control_plane_node_id"] if row else None
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def enqueue_replica_message(target_node_id: str, worker_id: str, payload: Dict[str, Any]) -> int:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO replica_messages (target_node_id, worker_id, payload_json, status, created_at)
                VALUES (?, ?, ?, 'PENDING', ?)
                RETURNING id
                """,
                (target_node_id, worker_id, json.dumps(payload), now),
            )
            row = cur.fetchone()
            return int(row["id"]) if row else 0

    @staticmethod
    def fetch_pending_replica_messages(node_id: Optional[str] = None, limit: int = 50, now: Optional[float] = None) -> List[Dict[str, Any]]:
        """Claims PENDING replica messages as IN_FLIGHT with timestamp; caller must call `ack_replica_message` after WebSocket delivery."""
        nid = node_id or HACoordinator.get_node_id()
        ts = now if now is not None else time.time()
        messages: List[Dict[str, Any]] = []
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                SELECT id, worker_id, payload_json
                FROM replica_messages
                WHERE target_node_id = ? AND status = 'PENDING'
                ORDER BY id ASC
                LIMIT ?
                """,
                (nid, limit),
            )
            rows = cur.fetchall()
            for r in rows:
                cur.execute(
                    "UPDATE replica_messages SET status = 'IN_FLIGHT', delivered_at = ? WHERE id = ? AND status = 'PENDING'",
                    (ts, r["id"]),
                )
                if cur.rowcount == 1:
                    try:
                        payload = json.loads(r["payload_json"])
                    except Exception:
                        payload = {}
                    messages.append({"id": r["id"], "worker_id": r["worker_id"], "payload": payload, "in_flight_ts": ts})
        return messages

    @staticmethod
    def reclaim_stale_in_flight_messages(ttl_seconds: float = 30.0, now: Optional[float] = None) -> int:
        """Returns stale IN_FLIGHT replica messages (e.g. after replica crash) back to PENDING for retry."""
        ts = now if now is not None else time.time()
        cutoff = ts - ttl_seconds
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE replica_messages SET status = 'PENDING', delivered_at = NULL WHERE status = 'IN_FLIGHT' AND (delivered_at IS NULL OR delivered_at <= ?)",
                (cutoff,),
            )
            return cur.rowcount

    @staticmethod
    def reroute_dead_replica_messages() -> int:
        """
        Reroutes PENDING/IN_FLIGHT replica messages addressed to a crashed/old replica
        whenever the target worker has reconnected to a live `control_plane_node_id`.
        """
        rerouted = 0
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                SELECT m.id, m.target_node_id, w.control_plane_node_id AS current_node_id
                FROM replica_messages m
                JOIN workers_state w ON m.worker_id = w.worker_id
                WHERE m.status IN ('PENDING', 'IN_FLIGHT')
                  AND w.status = 'ONLINE'
                  AND w.control_plane_node_id IS NOT NULL
                  AND w.control_plane_node_id != ''
                  AND m.target_node_id != w.control_plane_node_id
                """
            )
            for row in cur.fetchall():
                cur.execute(
                    "UPDATE replica_messages SET target_node_id = ?, status = 'PENDING', delivered_at = NULL WHERE id = ?",
                    (row["current_node_id"], row["id"]),
                )
                rerouted += cur.rowcount
        return rerouted

    @staticmethod
    def ack_replica_message(message_id: int, in_flight_ts: Optional[float] = None) -> bool:
        """Fenced ack: only transitions IN_FLIGHT -> DELIVERED if the delivery attempt matches."""
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            if in_flight_ts is not None:
                cur.execute(
                    "UPDATE replica_messages SET status = 'DELIVERED', delivered_at = ? WHERE id = ? AND status = 'IN_FLIGHT' AND delivered_at = ?",
                    (now, message_id, in_flight_ts),
                )
            else:
                cur.execute(
                    "UPDATE replica_messages SET status = 'DELIVERED', delivered_at = ? WHERE id = ? AND status = 'IN_FLIGHT'",
                    (now, message_id),
                )
            return cur.rowcount == 1

    @staticmethod
    def nack_replica_message(message_id: int, in_flight_ts: Optional[float] = None) -> bool:
        """Fenced nack: only returns IN_FLIGHT -> PENDING if the delivery attempt matches."""
        with db_transaction(immediate=True) as (conn, cur):
            if in_flight_ts is not None:
                cur.execute(
                    "UPDATE replica_messages SET status = 'PENDING', delivered_at = NULL WHERE id = ? AND status = 'IN_FLIGHT' AND delivered_at = ?",
                    (message_id, in_flight_ts),
                )
            else:
                cur.execute(
                    "UPDATE replica_messages SET status = 'PENDING', delivered_at = NULL WHERE id = ? AND status = 'IN_FLIGHT'",
                    (message_id,),
                )
            return cur.rowcount == 1

    @staticmethod
    def drain_replica_messages(node_id: Optional[str] = None, limit: int = 50) -> List[Dict[str, Any]]:
        msgs = HACoordinator.fetch_pending_replica_messages(node_id=node_id, limit=limit)
        for m in msgs:
            HACoordinator.ack_replica_message(m["id"])
        return msgs
