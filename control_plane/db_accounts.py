"""Organizations and API keys."""

from __future__ import annotations

import hashlib
import hmac
import time
from typing import List, Optional

from . import config
from .db_backend import get_db


def _api_key_digest(token: str) -> str:
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


class AccountStore:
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
        import secrets
        import uuid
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
