"""
Versioned, transactional schema migrations for Fereld (PostgreSQL & SQLite).
"""

from __future__ import annotations

import hashlib
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Callable, Iterator, List, Optional

from .db_backend import UnifiedConnection, UnifiedCursor, db_transaction, get_db


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    up: Callable[[UnifiedConnection, UnifiedCursor], None]
    down: Optional[Callable[[UnifiedConnection, UnifiedCursor], None]] = None

    @property
    def checksum(self) -> str:
        return hashlib.sha256(f"{self.version}:{self.name}".encode("utf-8")).hexdigest()[:16]


def _ensure_column(
    conn: UnifiedConnection,
    cur: UnifiedCursor,
    table: str,
    col: str,
    col_type_sqlite: str,
    col_type_pg: Optional[str] = None,
) -> None:
    pg_type = col_type_pg or col_type_sqlite
    if conn.is_postgres:
        cur.execute(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {col} {pg_type}")
    else:
        cur.execute(f"PRAGMA table_info({table})")
        existing = {row["name"] for row in cur.fetchall()}
        if col not in existing:
            cur.execute(f"ALTER TABLE {table} ADD COLUMN {col} {col_type_sqlite}")


def _migration_0001_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    auto_pk = "BIGSERIAL PRIMARY KEY" if conn.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"

    statements = [
        f"""
        CREATE TABLE IF NOT EXISTS tasks (
            task_id TEXT PRIMARY KEY,
            org_id TEXT DEFAULT 'default-org',
            idempotency_key TEXT,
            app_name TEXT,
            function_name TEXT,
            image TEXT,
            image_recipe TEXT,
            volumes TEXT,
            mounts_json TEXT DEFAULT '[]',
            ports_json TEXT DEFAULT '[]',
            env_json TEXT DEFAULT '{{}}',
            secrets_json TEXT DEFAULT '[]',
            payload_b64 TEXT,
            invocation_json TEXT,
            gpu TEXT,
            timeout INTEGER,
            keep_warm INTEGER DEFAULT 0,
            cpu {real_t},
            memory TEXT,
            retries INTEGER DEFAULT 0,
            retry_count INTEGER DEFAULT 0,
            retries_remaining INTEGER DEFAULT 0,
            retry_backoff {real_t} DEFAULT 1.0,
            concurrency_limit INTEGER,
            max_worker_recoveries INTEGER DEFAULT 2,
            worker_recovery_count INTEGER DEFAULT 0,
            attempt_count INTEGER DEFAULT 1,
            status TEXT,
            worker_id TEXT,
            created_at {real_t},
            started_at {real_t},
            completed_at {real_t},
            logs TEXT,
            result_b64 TEXT,
            result_json TEXT,
            error TEXT,
            debug_context TEXT
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS acme_challenges (
            token TEXT PRIMARY KEY,
            domain TEXT,
            key_authorization TEXT,
            created_at {real_t}
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS web_endpoints (
            endpoint_key TEXT PRIMARY KEY,
            app_name TEXT,
            function_name TEXT,
            method TEXT,
            image TEXT,
            image_recipe TEXT,
            volumes TEXT,
            gpu INTEGER,
            timeout INTEGER,
            keep_warm INTEGER DEFAULT 0,
            auth INTEGER DEFAULT 0,
            is_asgi INTEGER DEFAULT 0,
            org_id TEXT DEFAULT 'default-org',
            invocation_meta_json TEXT DEFAULT '{{}}',
            payload_b64 TEXT,
            registered_at {real_t},
            total_invocations INTEGER DEFAULT 0
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS cron_jobs (
            job_key TEXT PRIMARY KEY,
            app_name TEXT,
            function_name TEXT,
            schedule_type TEXT,
            schedule_expr TEXT,
            image TEXT,
            image_recipe TEXT,
            volumes TEXT,
            gpu INTEGER,
            timeout INTEGER,
            payload_b64 TEXT,
            last_run_at {real_t},
            next_run_at {real_t},
            total_runs INTEGER DEFAULT 0,
            is_active INTEGER DEFAULT 1,
            org_id TEXT DEFAULT 'default-org'
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS kv_stores (
            org_id TEXT NOT NULL DEFAULT 'default-org',
            dict_name TEXT NOT NULL,
            key_name TEXT NOT NULL,
            value_json TEXT,
            updated_at {real_t},
            PRIMARY KEY (org_id, dict_name, key_name)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS queues (
            id {auto_pk},
            org_id TEXT DEFAULT 'default-org',
            queue_name TEXT,
            item_json TEXT,
            created_at {real_t}
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS secrets (
            org_id TEXT NOT NULL DEFAULT 'default-org',
            secret_name TEXT NOT NULL,
            env_vars_json TEXT,
            created_at {real_t},
            updated_at {real_t},
            PRIMARY KEY (org_id, secret_name)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS organizations (
            org_id TEXT PRIMARY KEY,
            name TEXT UNIQUE,
            created_at {real_t}
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS api_keys (
            key_id TEXT PRIMARY KEY,
            org_id TEXT,
            name TEXT,
            token TEXT UNIQUE,
            role TEXT DEFAULT 'member',
            created_at {real_t},
            FOREIGN KEY (org_id) REFERENCES organizations(org_id)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS compute_telemetry (
            id {auto_pk},
            task_id TEXT UNIQUE,
            app_name TEXT,
            function_name TEXT,
            worker_id TEXT,
            duration_seconds {real_t},
            cpu_cores {real_t},
            gpu_device TEXT,
            estimated_cost_usd {real_t},
            created_at {real_t},
            org_id TEXT DEFAULT 'default-org'
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS workflows (
            workflow_id TEXT PRIMARY KEY,
            name TEXT,
            app_name TEXT,
            status TEXT,
            created_at {real_t},
            completed_at {real_t},
            org_id TEXT DEFAULT 'default-org'
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS workflow_steps (
            id {auto_pk},
            workflow_id TEXT,
            step_name TEXT,
            task_id TEXT,
            status TEXT,
            duration_seconds {real_t},
            result_json TEXT,
            error TEXT,
            updated_at {real_t},
            FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS artifacts (
            name TEXT,
            version TEXT,
            manifest TEXT,
            total_bytes BIGINT,
            created_at {real_t},
            org_id TEXT DEFAULT 'default-org',
            PRIMARY KEY (name, version)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS artifact_blobs (
            sha256 TEXT PRIMARY KEY,
            size_bytes BIGINT,
            path TEXT,
            created_at {real_t}
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS ha_cluster_nodes (
            node_id TEXT PRIMARY KEY,
            host TEXT,
            port INTEGER,
            role TEXT,
            last_heartbeat {real_t},
            is_active INTEGER DEFAULT 1
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS billing_wallets (
            org_id TEXT PRIMARY KEY,
            balance_usd {real_t} DEFAULT 50.0,
            total_spent_usd {real_t} DEFAULT 0.0,
            auto_recharge INTEGER DEFAULT 0,
            created_at {real_t},
            updated_at {real_t},
            FOREIGN KEY (org_id) REFERENCES organizations(org_id)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS billing_transactions (
            id {auto_pk},
            transaction_id TEXT UNIQUE,
            org_id TEXT,
            amount_usd {real_t},
            type TEXT,
            description TEXT,
            task_id TEXT,
            created_at {real_t},
            FOREIGN KEY (org_id) REFERENCES organizations(org_id)
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS registered_llms (
            model_id TEXT PRIMARY KEY,
            app_name TEXT,
            function_name TEXT,
            engine TEXT,
            context_length INTEGER,
            created_at {real_t},
            org_id TEXT DEFAULT 'default-org',
            invocation_meta_json TEXT DEFAULT '{{}}',
            payload_b64 TEXT,
            image TEXT,
            image_recipe TEXT,
            gpu TEXT DEFAULT '0',
            keep_warm INTEGER DEFAULT 0,
            timeout INTEGER DEFAULT 300
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS sandboxes (
            sandbox_id TEXT PRIMARY KEY,
            app_name TEXT,
            worker_id TEXT,
            image TEXT,
            status TEXT,
            timeout INTEGER,
            cpu {real_t},
            memory TEXT,
            created_at {real_t},
            terminated_at {real_t},
            org_id TEXT DEFAULT 'default-org'
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS lora_adapters (
            adapter_id TEXT PRIMARY KEY,
            base_model TEXT,
            app_name TEXT,
            adapter_path TEXT,
            config_json TEXT,
            created_at {real_t},
            org_id TEXT DEFAULT 'default-org',
            payload_b64 TEXT
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS custom_domains (
            domain TEXT PRIMARY KEY,
            app_name TEXT,
            endpoint_name TEXT,
            ssl_status TEXT,
            cert_expires_at {real_t},
            created_at {real_t},
            org_id TEXT DEFAULT 'default-org',
            cert_path TEXT,
            key_path TEXT,
            cert_fingerprint TEXT
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS volumes (
            volume_name TEXT PRIMARY KEY,
            org_id TEXT DEFAULT 'default-org',
            created_at {real_t}
        )
        """,
    ]
    for stmt in statements:
        cur.execute(stmt)

    # Backward-compatible column upgrades on pre-existing unversioned SQLite DBs
    upgrade_cols = [
        ("tasks", "debug_context", "TEXT", None),
        ("tasks", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("tasks", "idempotency_key", "TEXT", None),
        ("tasks", "payload_b64", "TEXT", None),
        ("tasks", "invocation_json", "TEXT", None),
        ("tasks", "mounts_json", "TEXT DEFAULT '[]'", None),
        ("tasks", "ports_json", "TEXT DEFAULT '[]'", None),
        ("tasks", "env_json", "TEXT DEFAULT '{}'", None),
        ("tasks", "secrets_json", "TEXT DEFAULT '[]'", None),
        ("tasks", "retries_remaining", "INTEGER DEFAULT 0", None),
        ("tasks", "retry_backoff", "REAL DEFAULT 1.0", "DOUBLE PRECISION DEFAULT 1.0"),
        ("tasks", "max_worker_recoveries", "INTEGER DEFAULT 2", None),
        ("tasks", "worker_recovery_count", "INTEGER DEFAULT 0", None),
        ("tasks", "attempt_count", "INTEGER DEFAULT 1", None),
        ("tasks", "result_json", "TEXT", None),
        ("tasks", "keep_warm", "INTEGER DEFAULT 0", None),
        ("tasks", "cpu", "REAL", "DOUBLE PRECISION"),
        ("tasks", "memory", "TEXT", None),
        ("tasks", "retries", "INTEGER DEFAULT 0", None),
        ("tasks", "retry_count", "INTEGER DEFAULT 0", None),
        ("tasks", "concurrency_limit", "INTEGER", None),
        ("web_endpoints", "keep_warm", "INTEGER DEFAULT 0", None),
        ("web_endpoints", "auth", "INTEGER DEFAULT 0", None),
        ("web_endpoints", "is_asgi", "INTEGER DEFAULT 0", None),
        ("web_endpoints", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("web_endpoints", "invocation_meta_json", "TEXT DEFAULT '{}'", None),
        ("cron_jobs", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("queues", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("compute_telemetry", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("workflows", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("artifacts", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("sandboxes", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("sandboxes", "runtime", "TEXT DEFAULT 'docker'", None),
        ("registered_llms", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("registered_llms", "invocation_meta_json", "TEXT DEFAULT '{}'", None),
        ("registered_llms", "payload_b64", "TEXT", None),
        ("registered_llms", "image", "TEXT", None),
        ("registered_llms", "image_recipe", "TEXT", None),
        ("registered_llms", "gpu", "TEXT DEFAULT '0'", None),
        ("registered_llms", "keep_warm", "INTEGER DEFAULT 0", None),
        ("registered_llms", "timeout", "INTEGER DEFAULT 300", None),
        ("lora_adapters", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("lora_adapters", "payload_b64", "TEXT", None),
        ("custom_domains", "org_id", "TEXT DEFAULT 'default-org'", None),
        ("custom_domains", "cert_path", "TEXT", None),
        ("custom_domains", "key_path", "TEXT", None),
        ("custom_domains", "cert_fingerprint", "TEXT", None),
    ]
    for tbl, col, sq_t, pg_t in upgrade_cols:
        _ensure_column(conn, cur, tbl, col, sq_t, pg_t)


def _migration_0002_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    auto_pk = "BIGSERIAL PRIMARY KEY" if conn.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"

    durable_task_cols = [
        ("attempt_id", "TEXT", None),
        ("fencing_token", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0"),
        ("lease_owner", "TEXT", None),
        ("lease_expires_at", "REAL", "DOUBLE PRECISION"),
        ("heartbeat_at", "REAL", "DOUBLE PRECISION"),
        ("next_retry_at", "REAL", "DOUBLE PRECISION"),
        ("priority", "INTEGER NOT NULL DEFAULT 0", None),
        ("deadline_at", "REAL", "DOUBLE PRECISION"),
        ("cpu_reserved", "REAL DEFAULT 0.0", "DOUBLE PRECISION DEFAULT 0.0"),
        ("ram_reserved_gb", "REAL DEFAULT 0.0", "DOUBLE PRECISION DEFAULT 0.0"),
        ("gpu_reserved", "INTEGER DEFAULT 0", None),
        ("vram_reserved_gb", "REAL DEFAULT 0.0", "DOUBLE PRECISION DEFAULT 0.0"),
        ("dead_lettered", "INTEGER NOT NULL DEFAULT 0", None),
        ("dead_letter_reason", "TEXT", None),
        ("region", "TEXT", None),
        ("sandbox", "TEXT DEFAULT 'docker'", None),
    ]
    for col, sq_t, pg_t in durable_task_cols:
        _ensure_column(conn, cur, "tasks", col, sq_t, pg_t)

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS task_attempts (
            attempt_id TEXT PRIMARY KEY,
            task_id TEXT NOT NULL,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            worker_id TEXT NOT NULL,
            fencing_token BIGINT NOT NULL,
            status TEXT NOT NULL DEFAULT 'RUNNING',
            claimed_at {real_t} NOT NULL,
            lease_expires_at {real_t} NOT NULL,
            heartbeat_at {real_t} NOT NULL,
            completed_at {real_t},
            error TEXT
        )
        """
    )

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS task_outbox (
            id {auto_pk},
            task_id TEXT NOT NULL,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            event_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            attempts INTEGER NOT NULL DEFAULT 0,
            created_at {real_t} NOT NULL,
            delivered_at {real_t}
        )
        """
    )

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS dead_letter_tasks (
            task_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            app_name TEXT,
            function_name TEXT,
            last_worker_id TEXT,
            last_attempt_id TEXT,
            fencing_token BIGINT DEFAULT 0,
            reason TEXT NOT NULL,
            payload_b64 TEXT,
            failed_at {real_t} NOT NULL,
            requeued_count INTEGER NOT NULL DEFAULT 0
        )
        """
    )

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS workers_state (
            worker_id TEXT PRIMARY KEY,
            hostname TEXT NOT NULL,
            region TEXT NOT NULL DEFAULT 'local',
            gpus_json TEXT NOT NULL DEFAULT '[]',
            cpu_count INTEGER NOT NULL DEFAULT 1,
            ram_gb {real_t} NOT NULL DEFAULT 1.0,
            max_containers INTEGER NOT NULL DEFAULT 4,
            active_tasks INTEGER NOT NULL DEFAULT 0,
            cpu_used {real_t} NOT NULL DEFAULT 0.0,
            ram_used_gb {real_t} NOT NULL DEFAULT 0.0,
            gpu_used INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'ONLINE',
            ping_ms {real_t} NOT NULL DEFAULT 1.0,
            connected_at {real_t} NOT NULL,
            last_heartbeat {real_t} NOT NULL
        )
        """
    )

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS org_quotas (
            org_id TEXT PRIMARY KEY,
            max_concurrent_tasks INTEGER NOT NULL DEFAULT 100,
            max_queued_tasks INTEGER NOT NULL DEFAULT 1000,
            max_cpu {real_t} NOT NULL DEFAULT 256.0,
            max_ram_gb {real_t} NOT NULL DEFAULT 1024.0,
            max_gpus INTEGER NOT NULL DEFAULT 32,
            updated_at {real_t} NOT NULL
        )
        """
    )

    # Exact integer cent accounting columns alongside float USD for backward compatibility
    _ensure_column(conn, cur, "billing_wallets", "balance_cents", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0")
    _ensure_column(conn, cur, "billing_wallets", "total_spent_cents", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0")
    _ensure_column(conn, cur, "billing_transactions", "amount_cents", "INTEGER NOT NULL DEFAULT 0", "BIGINT NOT NULL DEFAULT 0")
    _ensure_column(conn, cur, "billing_transactions", "idempotency_key", "TEXT", None)

    cur.execute(
        "UPDATE billing_wallets SET balance_cents = CAST(ROUND(balance_usd * 100) AS BIGINT) "
        "WHERE balance_cents = 0 AND balance_usd != 0"
    )
    cur.execute(
        "UPDATE billing_wallets SET total_spent_cents = CAST(ROUND(total_spent_usd * 100) AS BIGINT) "
        "WHERE total_spent_cents = 0 AND total_spent_usd != 0"
    )
    cur.execute(
        "UPDATE billing_transactions SET amount_cents = CAST(ROUND(amount_usd * 100) AS BIGINT) "
        "WHERE amount_cents = 0 AND amount_usd != 0"
    )

    # Deduplicate any legacy idempotency keys before creating unique index
    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_tasks_sched_queue ON tasks (status, priority DESC, created_at ASC)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_lease_expiry ON tasks (status, lease_expires_at)",
        "CREATE INDEX IF NOT EXISTS idx_tasks_org_status ON tasks (org_id, status, created_at DESC)",
        "CREATE INDEX IF NOT EXISTS idx_task_attempts_task_fence ON task_attempts (task_id, fencing_token DESC)",
        "CREATE INDEX IF NOT EXISTS idx_task_outbox_pending ON task_outbox (status, created_at ASC)",
        "CREATE INDEX IF NOT EXISTS idx_workers_state_status ON workers_state (status, last_heartbeat)",
    ]
    for idx in indexes:
        cur.execute(idx)

    # Unique idempotency index (create safely even if legacy rows had duplicates)
    try:
        cur.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_tasks_org_idempotency "
            "ON tasks (org_id, idempotency_key) WHERE idempotency_key IS NOT NULL"
        )
    except Exception:
        cur.execute("CREATE INDEX IF NOT EXISTS idx_tasks_org_idempotency_nonuniq ON tasks (org_id, idempotency_key)")


def _migration_0002_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    for tbl in ("task_attempts", "task_outbox", "dead_letter_tasks", "workers_state", "org_quotas"):
        cur.execute(f"DROP TABLE IF EXISTS {tbl}")


def _migration_0003_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS backup_history (
            backup_id TEXT PRIMARY KEY,
            backend TEXT NOT NULL,
            path TEXT NOT NULL,
            size_bytes BIGINT NOT NULL DEFAULT 0,
            verified INTEGER NOT NULL DEFAULT 0,
            created_at {real_t} NOT NULL
        )
        """
    )

    indexes = [
        "CREATE INDEX IF NOT EXISTS idx_web_endpoints_org ON web_endpoints (org_id, app_name, function_name)",
        "CREATE INDEX IF NOT EXISTS idx_cron_jobs_org_active ON cron_jobs (org_id, is_active, next_run_at)",
        "CREATE INDEX IF NOT EXISTS idx_sandboxes_org_status ON sandboxes (org_id, status)",
        "CREATE INDEX IF NOT EXISTS idx_artifacts_org_name ON artifacts (org_id, name, version)",
        "CREATE UNIQUE INDEX IF NOT EXISTS idx_billing_tx_idempotency ON billing_transactions (org_id, idempotency_key) WHERE idempotency_key IS NOT NULL",
    ]
    for idx in indexes:
        cur.execute(idx)


def _migration_0003_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS backup_history")


def _migration_0004_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    auto_pk = "BIGSERIAL PRIMARY KEY" if conn.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"

    # 1. Real scheduler leadership lease table (prevents split-brain scheduling)
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS scheduler_leases (
            lease_name TEXT PRIMARY KEY,
            holder_id TEXT NOT NULL,
            fencing_token BIGINT NOT NULL DEFAULT 1,
            acquired_at {real_t} NOT NULL,
            expires_at {real_t} NOT NULL
        )
        """
    )

    # 2. Cross-replica worker message routing table
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS replica_messages (
            id {auto_pk},
            target_node_id TEXT NOT NULL,
            worker_id TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING',
            created_at {real_t} NOT NULL,
            delivered_at {real_t}
        )
        """
    )
    cur.execute(
        "CREATE INDEX IF NOT EXISTS idx_replica_messages_target ON replica_messages (target_node_id, status, id ASC)"
    )

    # 3. Track which control-plane replica owns each worker socket & draining state
    _ensure_column(conn, cur, "workers_state", "control_plane_node_id", "TEXT", None)
    _ensure_column(conn, cur, "ha_cluster_nodes", "draining", "INTEGER NOT NULL DEFAULT 0", None)

    # 4. Fix cross-tenant namespace collision on artifacts: PRIMARY KEY (org_id, name, version)
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS artifacts_v2 (
            org_id TEXT NOT NULL DEFAULT 'default-org',
            name TEXT NOT NULL,
            version TEXT NOT NULL,
            manifest TEXT,
            total_bytes BIGINT,
            created_at {real_t},
            PRIMARY KEY (org_id, name, version)
        )
        """
    )
    cur.execute(
        """
        INSERT INTO artifacts_v2 (org_id, name, version, manifest, total_bytes, created_at)
        SELECT COALESCE(org_id, 'default-org'), name, version, manifest, total_bytes, created_at
        FROM artifacts
        WHERE 1=1
        ON CONFLICT (org_id, name, version) DO NOTHING
        """
    )
    cur.execute("DROP TABLE artifacts")
    cur.execute("ALTER TABLE artifacts_v2 RENAME TO artifacts")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_artifacts_org_name ON artifacts (org_id, name, version)")


def _migration_0004_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS replica_messages")
    cur.execute("DROP TABLE IF EXISTS scheduler_leases")


def _migration_0005_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    auto_pk = "BIGSERIAL PRIMARY KEY" if conn.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"

    # 1. Individual worker identities & short-lived enrollment tokens
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS worker_enrollment_tokens (
            token_hash TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            created_by TEXT,
            max_uses INTEGER NOT NULL DEFAULT 1,
            uses_count INTEGER NOT NULL DEFAULT 0,
            expires_at {real_t} NOT NULL,
            created_at {real_t} NOT NULL
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS worker_identities (
            worker_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            credential_hash TEXT NOT NULL,
            cert_fingerprint TEXT,
            status TEXT NOT NULL DEFAULT 'ACTIVE',
            enrolled_at {real_t} NOT NULL,
            revoked_at {real_t}
        )
        """
    )

    # 2. Scoped service accounts & API key metadata (keep api_keys at 6 columns for legacy positional INSERT compatibility)
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS api_key_metadata (
            key_id TEXT PRIMARY KEY,
            scopes_json TEXT DEFAULT '["*"]',
            expires_at {real_t}
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS service_accounts (
            sa_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            name TEXT NOT NULL,
            role TEXT NOT NULL DEFAULT 'member',
            scopes_json TEXT NOT NULL DEFAULT '[]',
            is_active INTEGER NOT NULL DEFAULT 1,
            created_at {real_t} NOT NULL,
            revoked_at {real_t}
        )
        """
    )

    # 3. Tamper-resistant hash-chained audit logs
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS audit_logs (
            id {auto_pk},
            org_id TEXT NOT NULL DEFAULT 'default-org',
            actor_id TEXT NOT NULL,
            actor_role TEXT NOT NULL,
            action TEXT NOT NULL,
            resource_type TEXT NOT NULL,
            resource_id TEXT,
            status TEXT NOT NULL DEFAULT 'ALLOWED',
            ip_address TEXT,
            details_json TEXT,
            prev_hash TEXT NOT NULL,
            entry_hash TEXT NOT NULL,
            created_at {real_t} NOT NULL
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_audit_logs_org ON audit_logs (org_id, id DESC)")


def _migration_0005_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    for tbl in ("audit_logs", "service_accounts", "worker_identities", "worker_enrollment_tokens"):
        cur.execute(f"DROP TABLE IF EXISTS {tbl}")


def _migration_0006_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"
    tables = [
        f"""
        CREATE TABLE IF NOT EXISTS projects (
            project_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            name TEXT NOT NULL,
            description TEXT DEFAULT '',
            created_at {real_t} NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS environments (
            env_id TEXT PRIMARY KEY,
            project_id TEXT NOT NULL,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            name TEXT NOT NULL,
            variables_enc TEXT DEFAULT '',
            created_at {real_t} NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS hosted_apps (
            app_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            project_id TEXT NOT NULL,
            env_id TEXT NOT NULL,
            name TEXT NOT NULL,
            git_url TEXT DEFAULT '',
            git_branch TEXT DEFAULT 'main',
            build_type TEXT DEFAULT 'dockerfile',
            dockerfile_path TEXT DEFAULT 'Dockerfile',
            port INTEGER DEFAULT 8080,
            custom_domain TEXT,
            active_deployment_id TEXT,
            active_image_digest TEXT,
            status TEXT DEFAULT 'CREATED',
            healthcheck_path TEXT DEFAULT '/health',
            replicas INTEGER DEFAULT 1,
            created_at {real_t} NOT NULL,
            updated_at {real_t} NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS app_deployments (
            deployment_id TEXT PRIMARY KEY,
            app_id TEXT NOT NULL,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            commit_sha TEXT,
            branch TEXT,
            image_tag TEXT,
            image_digest TEXT,
            status TEXT NOT NULL DEFAULT 'BUILDING',
            build_logs TEXT DEFAULT '',
            rollback_from_id TEXT,
            is_preview INTEGER DEFAULT 0,
            pr_number INTEGER,
            created_at {real_t} NOT NULL,
            completed_at {real_t}
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS app_volumes (
            volume_id TEXT PRIMARY KEY,
            app_id TEXT NOT NULL,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            name TEXT NOT NULL,
            mount_path TEXT NOT NULL,
            size_mb INTEGER DEFAULT 1024,
            created_at {real_t} NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS managed_services (
            service_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            project_id TEXT NOT NULL,
            env_id TEXT NOT NULL,
            template_type TEXT NOT NULL,
            name TEXT NOT NULL,
            image TEXT NOT NULL,
            status TEXT DEFAULT 'RUNNING',
            connection_uri_enc TEXT NOT NULL,
            port INTEGER NOT NULL,
            internal_host TEXT NOT NULL,
            created_at {real_t} NOT NULL
        )
        """,
        f"""
        CREATE TABLE IF NOT EXISTS webhook_deliveries (
            delivery_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            event_type TEXT NOT NULL,
            processed_at {real_t} NOT NULL
        )
        """,
    ]
    for stmt in tables:
        cur.execute(stmt)

    cur.execute("CREATE INDEX IF NOT EXISTS idx_hosted_apps_org ON hosted_apps (org_id, project_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_app_deployments_app ON app_deployments (app_id, created_at DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_managed_services_org ON managed_services (org_id, name)")


def _migration_0006_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    for tbl in ("webhook_deliveries", "managed_services", "app_volumes", "app_deployments", "hosted_apps", "environments", "projects"):
        cur.execute(f"DROP TABLE IF EXISTS {tbl}")


def _migration_0007_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    auto_pk = "BIGSERIAL PRIMARY KEY" if conn.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"

    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS gpu_devices (
            device_uuid TEXT PRIMARY KEY,
            worker_id TEXT NOT NULL,
            name TEXT NOT NULL,
            vram_total_mb INTEGER NOT NULL DEFAULT 0,
            vram_free_mb INTEGER NOT NULL DEFAULT 0,
            mig_profile TEXT,
            utilization_pct {real_t} DEFAULT 0.0,
            temp_c {real_t} DEFAULT 0.0,
            allocated_task_id TEXT,
            updated_at {real_t} NOT NULL
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS cloud_provision_jobs (
            job_id TEXT PRIMARY KEY,
            provider TEXT NOT NULL,
            region TEXT NOT NULL,
            gpu_type TEXT NOT NULL,
            count INTEGER NOT NULL DEFAULT 1,
            max_hourly_usd {real_t} NOT NULL,
            spot INTEGER NOT NULL DEFAULT 1,
            status TEXT NOT NULL DEFAULT 'PLANNED',
            created_at {real_t} NOT NULL
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS token_usage_logs (
            id {auto_pk},
            org_id TEXT NOT NULL DEFAULT 'default-org',
            model_id TEXT NOT NULL,
            prompt_tokens INTEGER NOT NULL DEFAULT 0,
            completion_tokens INTEGER NOT NULL DEFAULT 0,
            total_tokens INTEGER NOT NULL DEFAULT 0,
            ttft_ms {real_t} DEFAULT 0.0,
            created_at {real_t} NOT NULL
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS agent_workspaces (
            workspace_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            sandbox_id TEXT,
            status TEXT NOT NULL DEFAULT 'RUNNING',
            checkpoint_json TEXT NOT NULL DEFAULT '{{}}',
            expires_at {real_t},
            created_at {real_t} NOT NULL,
            updated_at {real_t} NOT NULL
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS approval_gates (
            gate_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            workspace_id TEXT,
            task_id TEXT,
            action_name TEXT NOT NULL,
            payload_json TEXT NOT NULL DEFAULT '{{}}',
            status TEXT NOT NULL DEFAULT 'PENDING',
            approved_by TEXT,
            created_at {real_t} NOT NULL,
            resolved_at {real_t}
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_gpu_devices_worker ON gpu_devices (worker_id, allocated_task_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_token_usage_org ON token_usage_logs (org_id, created_at DESC)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_approval_gates_org ON approval_gates (org_id, status)")


def _migration_0007_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    for tbl in ("approval_gates", "agent_workspaces", "token_usage_logs", "cloud_provision_jobs", "gpu_devices"):
        cur.execute(f"DROP TABLE IF EXISTS {tbl}")


def _migration_0008_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    auto_pk = "BIGSERIAL PRIMARY KEY" if conn.is_postgres else "INTEGER PRIMARY KEY AUTOINCREMENT"
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS org_budgets (
            org_id TEXT PRIMARY KEY,
            monthly_limit_cents BIGINT NOT NULL,
            alert_threshold_pct INTEGER NOT NULL DEFAULT 80,
            updated_at {real_t} NOT NULL
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS project_cost_allocation (
            id {auto_pk},
            org_id TEXT NOT NULL DEFAULT 'default-org',
            project_id TEXT NOT NULL,
            app_name TEXT NOT NULL,
            cost_cents BIGINT NOT NULL DEFAULT 0,
            created_at {real_t} NOT NULL
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_cost_alloc_org ON project_cost_allocation (org_id, project_id)")


def _migration_0008_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS project_cost_allocation")
    cur.execute("DROP TABLE IF EXISTS org_budgets")


def _migration_0009_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS dag_workflow_runs (
            run_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            workflow_name TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'RUNNING',
            payload_json TEXT NOT NULL DEFAULT '{{}}',
            error TEXT,
            created_at {real_t} NOT NULL,
            updated_at {real_t} NOT NULL,
            completed_at {real_t}
        )
        """
    )
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS dag_workflow_steps (
            run_id TEXT NOT NULL,
            step_id TEXT NOT NULL,
            org_id TEXT NOT NULL DEFAULT 'default-org',
            action TEXT NOT NULL,
            depends_on_json TEXT NOT NULL DEFAULT '[]',
            payload_json TEXT NOT NULL DEFAULT '{{}}',
            output_json TEXT,
            status TEXT NOT NULL DEFAULT 'PENDING',
            worker_id TEXT,
            attempt INTEGER NOT NULL DEFAULT 0,
            max_retries INTEGER NOT NULL DEFAULT 2,
            error TEXT,
            started_at {real_t},
            completed_at {real_t},
            PRIMARY KEY (run_id, step_id)
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_dag_wf_runs_org_status ON dag_workflow_runs (org_id, status)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_dag_wf_steps_run_status ON dag_workflow_steps (run_id, status)")


def _migration_0009_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS dag_workflow_steps")
    cur.execute("DROP TABLE IF EXISTS dag_workflow_runs")


def _migration_0010_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS payment_bindings (
            binding_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL,
            amount_cents BIGINT NOT NULL,
            currency TEXT NOT NULL DEFAULT 'usd',
            status TEXT NOT NULL DEFAULT 'PENDING',
            refunded_cents BIGINT NOT NULL DEFAULT 0,
            created_at {real_t} NOT NULL,
            settled_at {real_t}
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_payment_bindings_org ON payment_bindings (org_id, status)")


def _migration_0010_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS payment_bindings")


def _migration_0011_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    if conn.is_postgres:
        cur.execute("ALTER TABLE payment_bindings ADD COLUMN IF NOT EXISTS payment_intent_id TEXT")
        cur.execute("ALTER TABLE payment_bindings ADD COLUMN IF NOT EXISTS charge_id TEXT")
    else:
        cur.execute("PRAGMA table_info(payment_bindings)")
        cols = {r["name"] for r in cur.fetchall()}
        for col in ("payment_intent_id", "charge_id"):
            if col not in cols:
                cur.execute(f"ALTER TABLE payment_bindings ADD COLUMN {col} TEXT")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_payment_bindings_pi ON payment_bindings (payment_intent_id)")
    cur.execute("CREATE INDEX IF NOT EXISTS idx_payment_bindings_ch ON payment_bindings (charge_id)")


def _migration_0011_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP INDEX IF EXISTS idx_payment_bindings_ch")
    cur.execute("DROP INDEX IF EXISTS idx_payment_bindings_pi")


def _migration_0012_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS provider_resources (
            provider TEXT NOT NULL,
            resource_id TEXT NOT NULL,
            org_id TEXT NOT NULL,
            metadata_json TEXT NOT NULL,
            PRIMARY KEY (provider, resource_id)
        )
    """)


def _migration_0012_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS provider_resources")


def _migration_0013_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    _ensure_column(conn, cur, "worker_identities", "issuer_key_id", "TEXT")
    # Preserve the authorization of keys recognized as agents before explicit roles.
    cur.execute("UPDATE api_keys SET role = 'agent' WHERE LOWER(SUBSTR(name, 1, 5)) = 'agent'")


def _migration_0013_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    # Agent roles stay restricted even if the worker issuer column is rolled back.
    cur.execute("ALTER TABLE worker_identities DROP COLUMN issuer_key_id")


def _migration_0014_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("""
        CREATE TABLE IF NOT EXISTS artifact_blob_owners (
            sha256 TEXT NOT NULL REFERENCES artifact_blobs(sha256),
            org_id TEXT NOT NULL,
            PRIMARY KEY (sha256, org_id)
        )
    """)


def _migration_0014_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS artifact_blob_owners")


def _migration_0015_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS manifest_deployments (
            org_id TEXT NOT NULL,
            name TEXT NOT NULL,
            project_id TEXT NOT NULL,
            env_id TEXT NOT NULL,
            spec_hash TEXT NOT NULL,
            policies_json TEXT NOT NULL,
            services_json TEXT NOT NULL,
            order_json TEXT NOT NULL,
            status TEXT NOT NULL,
            updated_at {real_t} NOT NULL,
            PRIMARY KEY (org_id, name)
        )
    """)
    cur.execute(f"""
        CREATE TABLE IF NOT EXISTS manifest_revisions (
            revision_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL,
            name TEXT NOT NULL,
            spec_hash TEXT NOT NULL,
            services_json TEXT NOT NULL,
            order_json TEXT NOT NULL,
            created_at {real_t} NOT NULL
        )
    """)
    cur.execute("CREATE INDEX IF NOT EXISTS idx_manifest_rev_org_name ON manifest_revisions(org_id, name, created_at DESC)")


def _migration_0015_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS manifest_revisions")
    cur.execute("DROP TABLE IF EXISTS manifest_deployments")


def _migration_0016_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    _ensure_column(conn, cur, "manifest_deployments", "fencing_token", "INTEGER NOT NULL DEFAULT 0")


def _migration_0016_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    if conn.is_postgres:
        cur.execute("ALTER TABLE manifest_deployments DROP COLUMN IF EXISTS fencing_token")
    else:
        cur.execute("PRAGMA table_info(manifest_deployments)")
        if "fencing_token" in {row["name"] for row in cur.fetchall()}:
            cur.execute("ALTER TABLE manifest_deployments DROP COLUMN fencing_token")


def _migration_0017_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    # Web endpoints keep the GPU model string (e.g. "A100:2") and their attached secrets.
    _ensure_column(conn, cur, "web_endpoints", "gpu_spec", "TEXT")
    _ensure_column(conn, cur, "web_endpoints", "secrets_json", "TEXT")


def _migration_0017_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    for col in ("secrets_json", "gpu_spec"):
        if conn.is_postgres:
            cur.execute(f"ALTER TABLE web_endpoints DROP COLUMN IF EXISTS {col}")
        else:
            cur.execute("PRAGMA table_info(web_endpoints)")
            if col in {row["name"] for row in cur.fetchall()}:
                cur.execute(f"ALTER TABLE web_endpoints DROP COLUMN {col}")


def _migration_0018_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    # Cron jobs keep the GPU model string (e.g. "A100:2") instead of a yes/no flag.
    _ensure_column(conn, cur, "cron_jobs", "gpu_spec", "TEXT")


def _migration_0018_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    if conn.is_postgres:
        cur.execute("ALTER TABLE cron_jobs DROP COLUMN IF EXISTS gpu_spec")
    else:
        cur.execute("PRAGMA table_info(cron_jobs)")
        if "gpu_spec" in {row["name"] for row in cur.fetchall()}:
            cur.execute("ALTER TABLE cron_jobs DROP COLUMN gpu_spec")


def _migration_0019_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    # Entries written before this release hash fewer fields. They keep version 1.
    _ensure_column(conn, cur, "audit_logs", "hash_version", "INTEGER NOT NULL DEFAULT 1")
    cur.execute(
        """
        CREATE TABLE IF NOT EXISTS audit_head (
            id INTEGER PRIMARY KEY,
            entries BIGINT NOT NULL,
            last_hash TEXT NOT NULL,
            legacy_entries BIGINT NOT NULL,
            legacy_digest TEXT NOT NULL,
            mac TEXT NOT NULL
        )
        """
    )


def _migration_0019_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS audit_head")
    if conn.is_postgres:
        cur.execute("ALTER TABLE audit_logs DROP COLUMN IF EXISTS hash_version")
    else:
        cur.execute("PRAGMA table_info(audit_logs)")
        if "hash_version" in {row["name"] for row in cur.fetchall()}:
            cur.execute("ALTER TABLE audit_logs DROP COLUMN hash_version")


def _migration_0020_up(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS ai_check_runs (
            run_id TEXT PRIMARY KEY,
            org_id TEXT NOT NULL,
            suite TEXT NOT NULL,
            passed INTEGER NOT NULL,
            report_json TEXT NOT NULL,
            created_at {real_t} NOT NULL
        )
        """
    )
    cur.execute("CREATE INDEX IF NOT EXISTS idx_ai_check_runs_org ON ai_check_runs (org_id, created_at DESC)")


def _migration_0020_down(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    cur.execute("DROP TABLE IF EXISTS ai_check_runs")


MIGRATIONS: List[Migration] = [
    Migration(version=1, name="0001_initial_schema", up=_migration_0001_up),
    Migration(version=2, name="0002_durable_scheduler_leases_and_fencing", up=_migration_0002_up, down=_migration_0002_down),
    Migration(version=3, name="0003_tenant_isolation_and_indexes", up=_migration_0003_up, down=_migration_0003_down),
    Migration(version=4, name="0004_ha_leases_cross_replica_and_tenant_keys", up=_migration_0004_up, down=_migration_0004_down),
    Migration(version=5, name="0005_security_audit_policies_and_identities", up=_migration_0005_up, down=_migration_0005_down),
    Migration(version=6, name="0006_hosting_and_networking", up=_migration_0006_up, down=_migration_0006_down),
    Migration(version=7, name="0007_gpu_inference_and_agent_platform", up=_migration_0007_up, down=_migration_0007_down),
    Migration(version=8, name="0008_budgets_and_cost_allocation", up=_migration_0008_up, down=_migration_0008_down),
    Migration(version=9, name="0009_workflow_dag_state", up=_migration_0009_up, down=_migration_0009_down),
    Migration(version=10, name="0010_payment_bindings", up=_migration_0010_up, down=_migration_0010_down),
    Migration(version=11, name="0011_payment_intent_mapping", up=_migration_0011_up, down=_migration_0011_down),
    Migration(version=12, name="0012_provider_resources", up=_migration_0012_up, down=_migration_0012_down),
    Migration(version=13, name="0013_explicit_agent_and_worker_authority", up=_migration_0013_up, down=_migration_0013_down),
    Migration(version=14, name="0014_artifact_blob_ownership", up=_migration_0014_up, down=_migration_0014_down),
    Migration(version=15, name="0015_manifest_deployments_and_revisions", up=_migration_0015_up, down=_migration_0015_down),
    Migration(version=16, name="0016_manifest_fencing_token", up=_migration_0016_up, down=_migration_0016_down),
    Migration(version=17, name="0017_web_endpoint_gpu_spec_and_secrets", up=_migration_0017_up, down=_migration_0017_down),
    Migration(version=18, name="0018_cron_job_gpu_spec", up=_migration_0018_up, down=_migration_0018_down),
    Migration(version=19, name="0019_audit_log_head", up=_migration_0019_up, down=_migration_0019_down),
    Migration(version=20, name="0020_ai_check_runs", up=_migration_0020_up, down=_migration_0020_down),
]


def _ensure_migrations_table(conn: UnifiedConnection, cur: UnifiedCursor) -> None:
    real_t = "DOUBLE PRECISION" if conn.is_postgres else "REAL"
    cur.execute(
        f"""
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            checksum TEXT NOT NULL,
            applied_at {real_t} NOT NULL
        )
        """
    )


@contextmanager
def schema_transaction() -> Iterator[tuple[UnifiedConnection, UnifiedCursor]]:
    """Serialize schema writers across both processes and migration commands."""
    with db_transaction(immediate=True) as (conn, cur):
        if conn.is_postgres:
            cur.execute("SELECT pg_advisory_xact_lock(?)", (761001,))
        yield conn, cur


def apply_migrations(conn: UnifiedConnection, cur: UnifiedCursor, target_version: Optional[int] = None) -> dict:
    """Apply the requested migrations inside a schema transaction."""
    _ensure_migrations_table(conn, cur)
    cur.execute("SELECT version, checksum FROM schema_migrations")
    existing = {row["version"]: row["checksum"] for row in cur.fetchall()}
    applied_now: List[str] = []
    current_version = max(existing, default=0)
    for mig in MIGRATIONS:
        if target_version is not None and mig.version > target_version:
            continue
        if mig.version in existing:
            if existing[mig.version] != mig.checksum:
                raise RuntimeError(
                    f"Schema migration checksum mismatch for v{mig.version} ({mig.name}): "
                    f"expected {mig.checksum}, found {existing[mig.version]}"
                )
            continue

        mig.up(conn, cur)
        cur.execute(
            "INSERT INTO schema_migrations (version, name, checksum, applied_at) VALUES (?, ?, ?, ?)",
            (mig.version, mig.name, mig.checksum, time.time()),
        )
        applied_now.append(mig.name)
        current_version = max(current_version, mig.version)

    return {"applied": applied_now, "current_version": current_version}


def run_migrations(target_version: Optional[int] = None) -> dict:
    with schema_transaction() as (conn, cur):
        return apply_migrations(conn, cur, target_version)


def rollback_migration(version: int) -> bool:
    """Roll back one migration. Only the newest applied migration may be rolled back;
    rolling back an older one would leave later migrations on top of a missing schema."""
    mig = next((m for m in MIGRATIONS if m.version == version), None)
    if not mig or not mig.down:
        return False
    with schema_transaction() as (conn, cur):
        _ensure_migrations_table(conn, cur)
        cur.execute("SELECT MAX(version) AS v FROM schema_migrations")
        row = cur.fetchone()
        newest = int(row["v"]) if row and row["v"] is not None else 0
        if version != newest:
            raise ValueError(
                f"Refusing to roll back migration v{version}: only the newest applied migration "
                f"(v{newest}) can be rolled back"
            )
        mig.down(conn, cur)
        cur.execute("DELETE FROM schema_migrations WHERE version = ?", (version,))
    return True


def get_schema_version() -> int:
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT MAX(version) AS v FROM schema_migrations")
        row = cur.fetchone()
        return int(row["v"]) if row and row["v"] is not None else 0
    except Exception:
        return 0
    finally:
        cur.close()
        conn.close()


def get_schema_status() -> dict:
    conn = get_db()
    cur = conn.cursor()
    try:
        cur.execute("SELECT version, name, checksum, applied_at FROM schema_migrations ORDER BY version ASC")
        applied = [dict(r) for r in cur.fetchall()]
        applied_versions = {r["version"] for r in applied}
        pending = [m.name for m in MIGRATIONS if m.version not in applied_versions]
        known = {m.version for m in MIGRATIONS}
        # Migrations recorded by a newer release (after a downgrade) are unknown to this code.
        unknown = sorted(v for v in applied_versions if v not in known)
        return {
            "backend": "postgres" if conn.is_postgres else "sqlite",
            "current_version": max(applied_versions) if applied_versions else 0,
            "latest_version": MIGRATIONS[-1].version,
            "applied": applied,
            "pending": pending,
            "unknown": unknown,
            "compatible": not pending and not unknown,
        }
    finally:
        cur.close()
        conn.close()
