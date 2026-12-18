"""
Phase 4 Security & Isolation Services for Fereld:
- Authenticated encryption at rest for secrets (`enc_v1:...`)
- Tamper-resistant hash-chained audit logs (`audit_logs`)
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


def _derive_master_key(raw: str) -> bytes:
    return hashlib.sha256(f"fereld-secrets-v1:{raw}".encode("utf-8")).digest()


def _master_key_bytes() -> bytes:
    raw = (
        os.getenv("FERELD_MASTER_KEY", "").strip()
        or getattr(config, "ADMIN_API_KEY", "")
        or getattr(config, "CLUSTER_TOKEN", "")
        or "fereld-ephemeral-master-key"
    )
    return _derive_master_key(raw)


def _previous_master_keys() -> List[bytes]:
    """Retired keys from FERELD_MASTER_KEY_PREVIOUS (comma-separated), accepted for decryption only."""
    raw = os.getenv("FERELD_MASTER_KEY_PREVIOUS", "")
    return [_derive_master_key(k.strip()) for k in raw.split(",") if k.strip()]


class SecretDecryptionError(ValueError):
    """Stored encrypted data cannot be read with the configured master key(s)."""


def _keystream(key: bytes, nonce: bytes, length: int) -> bytes:
    blocks: List[bytes] = []
    counter = 0
    while sum(len(b) for b in blocks) < length:
        ctr_bytes = counter.to_bytes(4, "big")
        blocks.append(hmac.new(key, nonce + ctr_bytes, hashlib.sha256).digest())
        counter += 1
    return b"".join(blocks)[:length]


def encrypt_secret_payload(data: Dict[str, str]) -> str:
    """Encrypts a secret dict using authenticated encryption (`enc_v1:<nonce>.<ct>.<tag>`)."""
    key = _master_key_bytes()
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


def _decrypt_with_key(key: bytes, nonce: bytes, ciphertext: bytes, tag: bytes) -> Optional[Dict[str, str]]:
    enc_key = hashlib.sha256(key + b":enc").digest()
    mac_key = hashlib.sha256(key + b":mac").digest()
    expected_tag = hmac.new(mac_key, b"enc_v1:" + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        return None
    stream = _keystream(enc_key, nonce, len(ciphertext))
    plaintext = bytes(a ^ b for a, b in zip(ciphertext, stream))
    return json.loads(plaintext.decode("utf-8"))


def decrypt_secret_payload(raw: str) -> Dict[str, str]:
    """Decrypts an `enc_v1:...` payload or parses legacy plaintext JSON.

    The current master key is tried first, then each key in FERELD_MASTER_KEY_PREVIOUS.
    Raises SecretDecryptionError when no configured key authenticates the payload.
    """
    if not raw:
        return {}
    if not raw.startswith("enc_v1:"):
        return json.loads(raw)

    body = raw[len("enc_v1:"):]
    parts = body.split(".", 2)
    if len(parts) != 3:
        raise SecretDecryptionError("Malformed encrypted secret envelope")

    nonce = base64.urlsafe_b64decode(parts[0])
    ciphertext = base64.urlsafe_b64decode(parts[1])
    tag = base64.urlsafe_b64decode(parts[2])

    for key in [_master_key_bytes(), *_previous_master_keys()]:
        data = _decrypt_with_key(key, nonce, ciphertext, tag)
        if data is not None:
            return data
    raise SecretDecryptionError(
        "Secret integrity verification failed (MAC mismatch): the stored value was encrypted with a "
        "master key that is not configured. Set FERELD_MASTER_KEY to the key in use when it was written, "
        "or list it in FERELD_MASTER_KEY_PREVIOUS."
    )


def needs_reencryption(raw: Optional[str]) -> bool:
    """True when `raw` is legacy plaintext or readable only with a retired master key."""
    if not raw:
        return False
    if not raw.startswith("enc_v1:"):
        return True
    parts = raw[len("enc_v1:"):].split(".", 2)
    if len(parts) != 3:
        return False
    nonce, ciphertext, tag = (base64.urlsafe_b64decode(p) for p in parts)
    return _decrypt_with_key(_master_key_bytes(), nonce, ciphertext, tag) is None


class AuditLog:
    """Tamper-resistant hash-chained audit logging."""

    @staticmethod
    def _compute_entry_hash(prev_hash: str, org_id: str, actor_id: str, action: str, resource_type: str, resource_id: str, status: str, created_at: float) -> str:
        payload = f"{prev_hash}|{org_id}|{actor_id}|{action}|{resource_type}|{resource_id}|{status}|{created_at:.6f}"
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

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
        now = round(time.time(), 6)
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT entry_hash FROM audit_logs ORDER BY id DESC LIMIT 1")
            last = cur.fetchone()
            prev_hash = last["entry_hash"] if last else ("0" * 64)
            entry_hash = AuditLog._compute_entry_hash(
                prev_hash, org_id or "default-org", actor_id, action, resource_type, resource_id or "", status, now
            )
            cur.execute(
                """
                INSERT INTO audit_logs (
                    org_id, actor_id, actor_role, action, resource_type, resource_id,
                    status, ip_address, details_json, prev_hash, entry_hash, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    org_id or "default-org",
                    actor_id,
                    actor_role,
                    action,
                    resource_type,
                    resource_id or "",
                    status,
                    ip_address or "",
                    json.dumps(details or {}),
                    prev_hash,
                    entry_hash,
                    now,
                ),
            )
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
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM audit_logs ORDER BY id ASC")
            rows = [dict(r) for r in cur.fetchall()]
            expected_prev = "0" * 64
            for r in rows:
                if r["prev_hash"] != expected_prev:
                    return {"valid": False, "broken_id": r["id"], "reason": "prev_hash_mismatch", "checked": len(rows)}
                recomputed = AuditLog._compute_entry_hash(
                    r["prev_hash"],
                    r["org_id"],
                    r["actor_id"],
                    r["action"],
                    r["resource_type"],
                    r["resource_id"] or "",
                    r["status"],
                    float(r["created_at"]),
                )
                if not hmac.compare_digest(recomputed, r["entry_hash"]):
                    return {"valid": False, "broken_id": r["id"], "reason": "entry_hash_mismatch", "checked": len(rows)}
                expected_prev = r["entry_hash"]
            return {"valid": True, "checked": len(rows)}
        finally:
            cur.close()
            conn.close()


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
        return {"enrollment_token": raw, "token_id": tok_hash, "org_id": org_id or "default-org", "expires_at": expires_at, "max_uses": max_uses}

    @staticmethod
    def revoke_enrollment_token(token_id: str) -> bool:
        """Exhausts an unused enrollment token (by its `token_id`) so no replica will accept it again."""
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE worker_enrollment_tokens SET max_uses = uses_count WHERE token_hash = ?",
                (token_id or "",),
            )
            return cur.rowcount > 0

    @staticmethod
    def enroll_worker(enrollment_token: str, worker_id: str, cert_fingerprint: Optional[str] = None) -> Optional[Dict[str, Any]]:
        tok_hash = WorkerIdentityManager._hash_token(enrollment_token)
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM worker_enrollment_tokens WHERE token_hash = ?",
                (tok_hash,),
            )
            row = cur.fetchone()
            if not row or row["created_by"] != "root-admin":
                return None
            if float(row["expires_at"]) < now or int(row["uses_count"]) >= int(row["max_uses"]):
                return None

            cur.execute(
                "UPDATE worker_enrollment_tokens SET uses_count = uses_count + 1 WHERE token_hash = ? AND uses_count < max_uses",
                (tok_hash,),
            )
            if cur.rowcount == 0:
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
    def revoked_among(worker_ids: List[str]) -> List[str]:
        """Returns the subset of `worker_ids` whose identity is REVOKED (one query for the sweep)."""
        ids = [w for w in worker_ids if w]
        if not ids:
            return []
        conn = get_db()
        cur = conn.cursor()
        try:
            marks = ",".join("?" for _ in ids)
            cur.execute(f"SELECT worker_id FROM worker_identities WHERE status = 'REVOKED' AND worker_id IN ({marks})", tuple(ids))
            return [r["worker_id"] for r in cur.fetchall()]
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


class RequestBodyLimitMiddleware:
    """ASGI middleware capping request bodies, including chunked bodies with no Content-Length.

    A declared Content-Length over the limit is refused before the body is read. Otherwise bytes are
    counted as the app reads them; once the limit is passed the app sees a client disconnect and the
    caller gets 413 (unless the app already started its response).
    """

    def __init__(self, app, max_bytes: int):
        self.app = app
        self.max_bytes = int(max_bytes)

    async def _reject(self, send) -> None:
        body = b'{"detail":"Request payload too large"}'
        await send({"type": "http.response.start", "status": 413, "headers": [
            (b"content-type", b"application/json"), (b"content-length", str(len(body)).encode()), (b"connection", b"close"),
        ]})
        await send({"type": "http.response.body", "body": body})

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            return await self.app(scope, receive, send)
        for name, value in scope.get("headers") or []:
            if name == b"content-length":
                try:
                    if int(value) > self.max_bytes:
                        return await self._reject(send)
                except ValueError:
                    pass
        received = 0
        exceeded = False
        response_started = False

        async def limited_receive():
            nonlocal received, exceeded, response_started
            if exceeded:
                return {"type": "http.disconnect"}
            message = await receive()
            if message.get("type") == "http.request":
                received += len(message.get("body") or b"")
                if received > self.max_bytes:
                    exceeded = True
                    if not response_started:
                        response_started = True
                        await self._reject(send)
                    return {"type": "http.disconnect"}
            return message

        async def guarded_send(message):
            nonlocal response_started
            if exceeded:
                return  # the 413 (or the app's earlier response) already owns the connection
            if message.get("type") == "http.response.start":
                response_started = True
            await send(message)

        await self.app(scope, limited_receive, guarded_send)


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
