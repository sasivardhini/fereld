"""Database setup and the `Database` facade over the stores in db_*.py."""

import logging
import time

from . import config
from .db_accounts import AccountStore, _api_key_digest
from .db_backend import get_db
from .db_billing import BillingStore
from .db_registry import RegistryStore
from .db_runs import RunStore
from .db_tasks import (
    SYNC_REQUEST_LEASE_GRACE_S,
    WEB_REQUEST_INVOCATION_MODES,
    TaskStore,
    stamp_sync_request,
    sync_request_owner_alive,
)
from .migrations import apply_migrations, schema_transaction

__all__ = [
    "SYNC_REQUEST_LEASE_GRACE_S",
    "WEB_REQUEST_INVOCATION_MODES",
    "Database",
    "get_db",
    "init_db",
    "stamp_sync_request",
    "sync_request_owner_alive",
]

log = logging.getLogger("fereld.database")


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
            log.warning("Could not enable SQLite WAL mode; writers will block readers", exc_info=True)
        cursor.close()
    conn.close()

    # Keep the schema lock through seeding so concurrent starters see a complete database.
    with schema_transaction() as (conn, cursor):
        apply_migrations(conn, cursor)
        now = time.time()
        cursor.execute("DELETE FROM api_keys WHERE token IN ('dev-secret-key', 'cluster-secret-token')")
        cursor.execute("SELECT key_id, token FROM api_keys WHERE token NOT LIKE 'sha256:%'")
        for key in cursor.fetchall():
            cursor.execute("UPDATE api_keys SET token = ? WHERE key_id = ?",
                           (_api_key_digest(key["token"]), key["key_id"]))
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


class Database(TaskStore, RegistryStore, AccountStore, RunStore, BillingStore):
    """Every persisted record of the control plane."""
