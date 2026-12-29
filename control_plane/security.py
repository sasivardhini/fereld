"""
Security helpers:
- Authenticated encryption at rest for secrets (`enc_v1:...`)
- Hash-chained audit logs that show edits and deletions (`audit_logs`, `audit_head`)
- Short-lived worker enrollment credentials & per-worker identity/revocation
- Scoped service accounts
- SSRF & path-traversal validation helpers
- Sliding-window rate limiter
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
import urllib.parse
from collections import defaultdict, deque
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

from . import config
from .db_backend import db_transaction, get_db


def _master_key_bytes(raw: Optional[str] = None) -> bytes:
    raw = raw if raw is not None else (
        os.getenv("FERELD_MASTER_KEY", "").strip()
        or getattr(config, "ADMIN_API_KEY", "")
        or getattr(config, "CLUSTER_TOKEN", "")
        or "fereld-ephemeral-master-key"
    )
    return hashlib.sha256(f"fereld-secrets-v1:{raw}".encode("utf-8")).digest()


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    blocks: List[bytes] = []
    counter = 0
    while sum(len(b) for b in blocks) < length:
        ctr_bytes = counter.to_bytes(4, "big")
        blocks.append(hmac.new(key, nonce + ctr_bytes, hashlib.sha256).digest())
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_secret_payload(data: Dict[str, str], *, master_key: Optional[str] = None) -> str:
    """Encrypts a secret dict using authenticated encryption (`enc_v1:<nonce>.<ct>.<tag>`)."""
    key = _master_key_bytes(master_key)
    enc_key = hashlib.sha256(key + b":enc").digest()
    mac_key = hashlib.sha256(key + b":mac").digest()

    plaintext = json.dumps(data, sort_keys=True).encode("utf-8")
    nonce = secrets.token_bytes(16)
    stream = _keystream(enc_key, nonce, len(plaintext))
    ciphertext = bytes(a ^ b for a, b in zip(plaintext, stream))
    tag = hmac.new(mac_key, b"enc_v1:" + nonce + ciphertext, hashlib.sha256).digest()

    return (
        "enc_v1:"
        + base64.urlsafe_b64encode(nonce).decode("ascii")
        + "."
        + base64.urlsafe_b64encode(ciphertext).decode("ascii")
        + "."
        + base64.urlsafe_b64encode(tag).decode("ascii")
    )


def decrypt_secret_payload(raw: str) -> Dict[str, str]:
    """Decrypts an `enc_v1:...` payload or parses legacy plaintext JSON."""
    if not raw:
        return {}
    if not raw.startswith("enc_v1:"):
        return json.loads(raw)

    body = raw[len("enc_v1:"):]
    parts = body.split(".", 2)
    if len(parts) != 3:
        raise ValueError("Malformed encrypted secret envelope")

    nonce = base64.urlsafe_b64decode(parts[0])
    ciphertext = base64.urlsafe_b64decode(parts[1])
    tag = base64.urlsafe_b64decode(parts[2])

    key = _master_key_bytes()
    enc_key = hashlib.sha256(key + b":enc").digest()
    mac_key = hashlib.sha256(key + b":mac").digest()

    expected_tag = hmac.new(mac_key, b"enc_v1:" + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("Secret integrity verification failed (MAC mismatch)")

    stream = _keystream(enc_key, nonce, len(ciphertext))
    plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
    return json.loads(plaintext.decode("utf-8"))


class AuditLog:
    """Hash-chained audit log that shows edits and deletions.

    Every entry is authenticated with the master key and covers all of its fields. A signed head records how
    many entries exist and the last hash, so deleting the newest entries is noticed too. Someone who has both the
    database and the master key can still rewrite the log. Someone who saved an older copy of the head can put it
    back, so keep the head returned by verify_chain() somewhere else and compare it.
    """

    _FIELDS = ("org_id", "actor_id", "actor_role", "action", "resource_type", "resource_id",
               "status", "ip_address", "details_json")

    @staticmethod
    def _mac(purpose: str, payload: Any) -> str:
        key = hashlib.sha256(_master_key_bytes() + b":audit").digest()
        return hmac.new(key, f"{purpose}:{json.dumps(payload)}".encode("utf-8"), hashlib.sha256).hexdigest()

    @staticmethod
    def _entry_hash(row: Dict[str, Any], prev_hash: str) -> str:
        fields = [row[name] or "" for name in AuditLog._FIELDS]
        return AuditLog._mac("entry", [prev_hash, *fields, f"{float(row['created_at']):.6f}"])

    @staticmethod
    def _legacy_entry_hash(row: Dict[str, Any], prev_hash: str) -> str:
        """Hash used before 1.13.0. It has no key and leaves out the role, address and details."""
        fields = [row["org_id"], row["actor_id"], row["action"], row["resource_type"], row["resource_id"] or "", row["status"]]
        payload = "|".join([prev_hash, *fields, f"{float(row['created_at']):.6f}"])
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    @staticmethod
    def _legacy_digest(rows: List[Dict[str, Any]]) -> str:
        """Seal older entries as they are at the first write after upgrading."""
        return AuditLog._mac("legacy", [[row["entry_hash"], *(row[name] or "" for name in AuditLog._FIELDS)] for row in rows])

    @staticmethod
    def _head_mac(head: Dict[str, Any]) -> str:
        return AuditLog._mac("head", [int(head["entries"]), head["last_hash"], int(head["legacy_entries"]), head["legacy_digest"]])

    @staticmethod
    def _lock(conn, cur) -> None:
        # Serializes writers and gives verify_chain() one consistent view.
        # SQLite already holds BEGIN IMMEDIATE. PostgreSQL readers may continue.
        if conn.is_postgres:
            cur.execute("LOCK TABLE audit_logs IN SHARE ROW EXCLUSIVE MODE")

    @staticmethod
    def _read_head(cur) -> Optional[Dict[str, Any]]:
        cur.execute("SELECT * FROM audit_head WHERE id = 1")
        row = cur.fetchone()
        return dict(row) if row else None

    @staticmethod
    def record(
        *,
        org_id: str = "default-org",
        actor_id: str,
        actor_role: str,
        action: str,
        resource_type: str,
        resource_id: str = "",
        status: str = "ALLOWED",
        ip_address: str = "",
        details: Optional[Dict[str, Any]] = None,
    ) -> str:
        row = {
            "org_id": org_id or "default-org", "actor_id": actor_id, "actor_role": actor_role, "action": action,
            "resource_type": resource_type, "resource_id": resource_id or "", "status": status,
            "ip_address": ip_address or "", "details_json": json.dumps(details or {}), "created_at": round(time.time(), 6),
        }
        with db_transaction(immediate=True) as (conn, cur):
            AuditLog._lock(conn, cur)
            head = AuditLog._read_head(cur)
            cur.execute("SELECT entry_hash FROM audit_logs ORDER BY id DESC LIMIT 1")
            last = cur.fetchone()
            prev_hash = last["entry_hash"] if last else ("0" * 64)
            if head is None:
                cur.execute("SELECT * FROM audit_logs ORDER BY id ASC")
                rows = [dict(r) for r in cur.fetchall()]
                # A log with newer entries always has a head. Do not hide that it was removed.
                removed = any(int(r["hash_version"]) != 1 for r in rows)
                head = {"entries": len(rows), "last_hash": prev_hash, "legacy_entries": len(rows),
                        "legacy_digest": "head-removed" if removed else AuditLog._legacy_digest(rows)}
                cur.execute(
                    "INSERT INTO audit_head (id, entries, last_hash, legacy_entries, legacy_digest, mac) VALUES (1, ?, ?, ?, ?, ?)",
                    (head["entries"], head["last_hash"], head["legacy_entries"], head["legacy_digest"], AuditLog._head_mac(head)),
                )
            elif not hmac.compare_digest(AuditLog._head_mac(head), head["mac"]):
                head = None  # Signing it again would hide the change that verify_chain() must report.
            entry_hash = AuditLog._entry_hash(row, prev_hash)
            names = (*AuditLog._FIELDS, "created_at")
            cur.execute(
                f"INSERT INTO audit_logs ({', '.join(names)}, prev_hash, entry_hash, hash_version) "
                f"VALUES ({', '.join('?' * (len(names) + 2))}, 2)",
                (*(row[name] for name in names), prev_hash, entry_hash),
            )
            if head is not None:
                # Counts up from the signed value, so earlier deletions stay visible.
                head = {**head, "entries": int(head["entries"]) + 1, "last_hash": entry_hash}
                cur.execute("UPDATE audit_head SET entries = ?, last_hash = ?, mac = ? WHERE id = 1",
                            (head["entries"], entry_hash, AuditLog._head_mac(head)))
            return entry_hash

    @staticmethod
    def list_logs(org_id: Optional[str] = None, limit: int = 100) -> List[Dict[str, Any]]:
        conn = get_db()
        cur = conn.cursor()
        try:
            if org_id:
                cur.execute("SELECT * FROM audit_logs WHERE org_id = ? ORDER BY id DESC LIMIT ?", (org_id, limit))
            else:
                cur.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,))
            return [dict(r) for r in cur.fetchall()]
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def verify_chain() -> Dict[str, Any]:
        with db_transaction(immediate=True) as (conn, cur):
            AuditLog._lock(conn, cur)
            cur.execute("SELECT * FROM audit_logs ORDER BY id ASC")
            rows = [dict(r) for r in cur.fetchall()]
            head = AuditLog._read_head(cur)

        def broken(reason: str, broken_id: Optional[int] = None) -> Dict[str, Any]:
            return {"valid": False, "broken_id": broken_id, "reason": reason, "checked": len(rows)}

        # A changed or removed master key gives the same result as an edited head.
        if head and not hmac.compare_digest(AuditLog._head_mac(head), head["mac"]):
            return broken("head_mac_mismatch")
        expected_prev = "0" * 64
        legacy = [r for r in rows if int(r["hash_version"]) == 1]
        for index, row in enumerate(rows):
            if row["prev_hash"] != expected_prev:
                return broken("prev_hash_mismatch", row["id"])
            old = int(row["hash_version"]) == 1
            if old and index >= len(legacy):
                return broken("entry_hash_mismatch", row["id"])
            expected = (AuditLog._legacy_entry_hash if old else AuditLog._entry_hash)(row, expected_prev)
            if not hmac.compare_digest(expected, row["entry_hash"]):
                return broken("entry_hash_mismatch", row["id"])
            expected_prev = row["entry_hash"]
        if head is None:
            if len(legacy) != len(rows):
                return broken("head_missing")
            return {"valid": True, "checked": len(rows), "sealed": not rows}
        if head["legacy_digest"] == "head-removed":
            return broken("head_missing")
        if int(head["legacy_entries"]) != len(legacy) or not hmac.compare_digest(head["legacy_digest"], AuditLog._legacy_digest(legacy)):
            return broken("legacy_entries_changed")
        if int(head["entries"]) != len(rows) or head["last_hash"] != expected_prev:
            return broken("entries_missing")
        return {"valid": True, "checked": len(rows), "sealed": True,
                "head": {"entries": len(rows), "last_hash": expected_prev}}


class WorkerIdentityManager:
    """Short-lived enrollment tokens & per-worker identity/revocation."""

    @staticmethod
    def _hash_token(raw: str) -> str:
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def mint_enrollment_token(org_id: str = "default-org", created_by: str = "root-admin", ttl_seconds: float = 300.0, max_uses: int = 1) -> Dict[str, Any]:
        raw = f"fereld_enroll_{secrets.token_urlsafe(24)}"
        tok_hash = WorkerIdentityManager._hash_token(raw)
        now = time.time()
        expires_at = now + max(10.0, float(ttl_seconds))
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO worker_enrollment_tokens (token_hash, org_id, created_by, max_uses, uses_count, expires_at, created_at)
                VALUES (?, ?, ?, ?, 0, ?, ?)
                """,
                (tok_hash, org_id or "default-org", created_by, int(max_uses), expires_at, now),
            )
        return {"invitation_id": tok_hash, "enrollment_token": raw, "org_id": org_id or "default-org", "expires_at": expires_at, "max_uses": max_uses}

    @staticmethod
    def revoke_invitation(invitation_id: str, org_id: str) -> bool:
        with db_transaction(immediate=True) as (_, cur):
            cur.execute(
                "DELETE FROM worker_enrollment_tokens WHERE token_hash = ? AND org_id = ? AND created_by = 'root-admin'",
                (invitation_id, org_id),
            )
            return cur.rowcount == 1

    @staticmethod
    def enroll_worker(enrollment_token: str, worker_id: str, cert_fingerprint: Optional[str] = None) -> Optional[Dict[str, Any]]:
        tok_hash = WorkerIdentityManager._hash_token(enrollment_token)
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM worker_enrollment_tokens WHERE token_hash = ?" + (" FOR UPDATE" if conn.is_postgres else ""),
                (tok_hash,),
            )
            row = cur.fetchone()
            if not row or row["created_by"] != "root-admin":
                return None
            now = time.time()
            if float(row["expires_at"]) <= now or int(row["uses_count"]) >= int(row["max_uses"]):
                return None

            worker_cred = f"fereld_wrk_{secrets.token_urlsafe(24)}"
            cred_hash = WorkerIdentityManager._hash_token(worker_cred)
            org_id = row["org_id"]
            cur.execute(
                """
                INSERT INTO worker_identities (worker_id, org_id, credential_hash, cert_fingerprint, status, enrolled_at, revoked_at, issuer_key_id)
                VALUES (?, ?, ?, ?, 'ACTIVE', ?, NULL, ?)
                ON CONFLICT (worker_id) DO NOTHING
                """,
                (worker_id, org_id, cred_hash, cert_fingerprint, now, row["created_by"]),
            )
            if cur.rowcount == 0:
                return None
            cur.execute(
                "UPDATE worker_enrollment_tokens SET uses_count = uses_count + 1 WHERE token_hash = ?",
                (tok_hash,),
            )
            return {"worker_id": worker_id, "org_id": org_id, "worker_credential": worker_cred, "enrolled_at": now}

    @staticmethod
    def verify_worker_credential(worker_id: Optional[str], token: str) -> Optional[Dict[str, Any]]:
        if not token or not token.startswith("fereld_wrk_"):
            return None
        cred_hash = WorkerIdentityManager._hash_token(token)
        conn = get_db()
        cur = conn.cursor()
        try:
            if worker_id:
                cur.execute(
                    "SELECT * FROM worker_identities WHERE worker_id = ? AND credential_hash = ? AND status = 'ACTIVE' AND issuer_key_id = 'root-admin'",
                    (worker_id, cred_hash),
                )
            else:
                cur.execute(
                    "SELECT * FROM worker_identities WHERE credential_hash = ? AND status = 'ACTIVE' AND issuer_key_id = 'root-admin'",
                    (cred_hash,),
                )
            row = cur.fetchone()
            return dict(row) if row else None
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def is_worker_revoked(worker_id: str) -> bool:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT status FROM worker_identities WHERE worker_id = ?", (worker_id,))
            row = cur.fetchone()
            return bool(row and row["status"] == "REVOKED")
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def revoke_worker(worker_id: str) -> bool:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE worker_identities SET status = 'REVOKED', revoked_at = ? WHERE worker_id = ?",
                (now, worker_id),
            )
            return cur.rowcount > 0


def validate_outbound_url(url: str, *, allow_private: bool = False) -> str:
    """Validates an outbound URL to prevent SSRF against metadata services & internal networks."""
    parsed = urllib.parse.urlparse((url or "").strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported URL scheme '{parsed.scheme}'; only http/https allowed")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("URL must contain a valid hostname")
    if not allow_private:
        if host in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "169.254.169.254", "metadata.google.internal"):
            raise ValueError(f"Blocked SSRF target host: {host}")
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_reserved:
                raise ValueError(f"Blocked private/link-local IP address: {host}")
        except ValueError as e:
            if "Blocked" in str(e):
                raise
    return url


def safe_join_path(base_dir: str, user_path: str) -> Path:
    """Resolves `user_path` strictly inside `base_dir`, blocking `..` traversal & symlink escapes."""
    base = Path(base_dir).resolve()
    rel = (user_path or "").lstrip("/")
    target = (base / rel).resolve()
    if target != base and base not in target.parents:
        raise ValueError(f"Path traversal blocked: '{user_path}' escapes '{base}'")
    return target


class SlidingWindowRateLimiter:
    """Thread-safe sliding-window rate limiter for API routes."""

    def __init__(self, max_requests: int = 300, window_seconds: float = 60.0):
        self.max_requests = max_requests
        self.window_seconds = window_seconds
        self._buckets: Dict[str, Deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def allow(self, key: str) -> Tuple[bool, int]:
        now = time.time()
        cutoff = now - self.window_seconds
        with self._lock:
            q = self._buckets[key]
            while q and q[0] < cutoff:
                q.popleft()
            if len(q) >= self.max_requests:
                return False, 0
            q.append(now)
            return True, self.max_requests - len(q)


def encrypt_task_env(env: Optional[Dict[str, str]]) -> str:
    """Encrypts a task's environment (it can hold resolved secret values) for the tasks table."""
    return encrypt_secret_payload({"env": dict(env or {})}) if env else "{}"


def decrypt_task_env(raw: Optional[str]) -> Dict[str, str]:
    """Reads an encrypted task env, or legacy plaintext JSON written by older releases."""
    if not raw:
        return {}
    data = decrypt_secret_payload(raw)
    if raw.startswith("enc_v1:"):
        return dict(data.get("env") or {})
    return dict(data or {})


def encrypt_task_secrets(items) -> str:
    """Encrypts a task's secret references (inline entries carry values) for the tasks table."""
    return encrypt_secret_payload({"secrets": list(items or [])}) if items else "[]"


def decrypt_task_secrets(raw: Optional[str]) -> list:
    if not raw:
        return []
    if raw.startswith("enc_v1:"):
        return list(decrypt_secret_payload(raw).get("secrets") or [])
    parsed = json.loads(raw)
    return list(parsed) if isinstance(parsed, list) else []
