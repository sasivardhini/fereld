import sqlite3
from contextlib import closing
import hashlib
import hmac
import re
import json
import time
import os
from typing import Dict, List, Optional, Any
from . import config

def _api_key_digest(token: str) -> str:
    # Generated tokens have high entropy; an indexed one-way SHA-256 digest
    # avoids retaining replayable credentials or requiring a second secret.
    return "sha256:" + hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_db():
    if config.database_backend() == "postgresql":
        from .postgres import connect
        return connect(config.DATABASE_URL)
    conn = sqlite3.connect(str(config.DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def _begin_serialized_write(conn, key: int):
    """Serialize read/modify/write transactions across database connections."""
    if config.database_backend() == "postgresql":
        conn.execute("SELECT pg_advisory_xact_lock(?)", (key,))
    else:
        conn.execute("BEGIN IMMEDIATE")


def init_db():
    """Initialize and migrate the configured database; close on failure."""
    with closing(get_db()) as conn:
        if config.database_backend() == "sqlite":
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
        with conn:
            _begin_serialized_write(conn, 761001)
            _initialize_schema(conn)


def _initialize_schema(conn):
    cursor = conn.cursor()

    # Tasks Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS tasks (
        task_id TEXT PRIMARY KEY,
        app_name TEXT,
        function_name TEXT,
        image TEXT,
        image_recipe TEXT,
        volumes TEXT,
        gpu TEXT,
        timeout INTEGER,
        keep_warm INTEGER DEFAULT 0,
        status TEXT,
        worker_id TEXT,
        created_at REAL,
        started_at REAL,
        completed_at REAL,
        logs TEXT,
        result_b64 TEXT,
        error TEXT
    )
    """)

    # ACME HTTP-01 Challenge Tokens Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS acme_challenges (
        token TEXT PRIMARY KEY,
        domain TEXT,
        key_authorization TEXT,
        created_at REAL
    )
    """)

    # Web Endpoints Table
    cursor.execute("""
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
        payload_b64 TEXT,
        registered_at REAL,
        total_invocations INTEGER DEFAULT 0
    )
    """)

    # Cron / Scheduled Jobs Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS cron_jobs (
        job_key TEXT PRIMARY KEY,
        app_name TEXT,
        function_name TEXT,
        schedule_type TEXT, -- 'CRON' or 'PERIOD'
        schedule_expr TEXT, -- e.g. '*/5 * * * *' or seconds as string '60'
        image TEXT,
        image_recipe TEXT,
        volumes TEXT,
        gpu INTEGER,
        timeout INTEGER,
        payload_b64 TEXT,
        last_run_at REAL,
        next_run_at REAL,
        total_runs INTEGER DEFAULT 0,
        is_active INTEGER DEFAULT 1
    )
    """)

    # Distributed KV Store (openmodal.Dict)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS kv_stores (
        org_id TEXT NOT NULL DEFAULT 'default-org',
        dict_name TEXT NOT NULL,
        key_name TEXT NOT NULL,
        value_json TEXT,
        updated_at REAL,
        PRIMARY KEY (org_id, dict_name, key_name)
    )
    """)

    # Distributed Queues (openmodal.Queue)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS queues (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        org_id TEXT DEFAULT 'default-org',
        queue_name TEXT,
        item_json TEXT,
        created_at REAL
    )
    """)

    # Secrets Table (openmodal.Secret)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS secrets (
        org_id TEXT NOT NULL DEFAULT 'default-org',
        secret_name TEXT NOT NULL,
        env_vars_json TEXT,
        created_at REAL,
        updated_at REAL,
        PRIMARY KEY (org_id, secret_name)
    )
    """)

    # Organizations Table (Multi-Tenancy)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS organizations (
        org_id TEXT PRIMARY KEY,
        name TEXT UNIQUE,
        created_at REAL
    )
    """)

    # API Keys & RBAC Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS api_keys (
        key_id TEXT PRIMARY KEY,
        org_id TEXT,
        name TEXT,
        token TEXT UNIQUE,
        role TEXT DEFAULT 'member', -- 'admin', 'member', 'read_only'
        created_at REAL,
        FOREIGN KEY (org_id) REFERENCES organizations(org_id)
    )
    """)

    # Compute Telemetry & Cost Metering Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS compute_telemetry (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        task_id TEXT UNIQUE,
        app_name TEXT,
        function_name TEXT,
        worker_id TEXT,
        duration_seconds REAL,
        cpu_cores REAL,
        gpu_device TEXT,
        estimated_cost_usd REAL,
        created_at REAL
    )
    """)

    # Workflows Table (DAG Pipelines)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS workflows (
        workflow_id TEXT PRIMARY KEY,
        name TEXT,
        app_name TEXT,
        status TEXT, -- 'RUNNING', 'COMPLETED', 'FAILED'
        created_at REAL,
        completed_at REAL
    )
    """)

    # Workflow Steps Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS workflow_steps (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        workflow_id TEXT,
        step_name TEXT,
        task_id TEXT,
        status TEXT, -- 'PENDING', 'RUNNING', 'COMPLETED', 'FAILED'
        duration_seconds REAL,
        result_json TEXT,
        error TEXT,
        updated_at REAL,
        FOREIGN KEY (workflow_id) REFERENCES workflows(workflow_id)
    )
    """)

    # Model Artifacts Table (Content-Addressable Model Hub)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS artifacts (
        name TEXT,
        version TEXT,
        manifest TEXT,
        total_bytes INTEGER,
        created_at REAL,
        PRIMARY KEY (name, version)
    )
    """)

    # Model Artifact Blobs (Content-Addressable Deduplicated Storage)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS artifact_blobs (
        sha256 TEXT PRIMARY KEY,
        size_bytes INTEGER,
        path TEXT,
        created_at REAL
    )
    """)

    # High-Availability Control Plane Clustering Nodes
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS ha_cluster_nodes (
        node_id TEXT PRIMARY KEY,
        host TEXT,
        port INTEGER,
        role TEXT, -- 'LEADER', 'FOLLOWER'
        last_heartbeat REAL,
        is_active INTEGER DEFAULT 1
    )
    """)

    # Multi-Tenant Billing Wallets & Micro-Metering
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS billing_wallets (
        org_id TEXT PRIMARY KEY,
        balance_usd REAL DEFAULT 50.0,
        total_spent_usd REAL DEFAULT 0.0,
        auto_recharge INTEGER DEFAULT 0,
        created_at REAL,
        updated_at REAL,
        FOREIGN KEY (org_id) REFERENCES organizations(org_id)
    )
    """)

    # Billing Credit & Usage Transactions Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS billing_transactions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        transaction_id TEXT UNIQUE,
        org_id TEXT,
        amount_usd REAL,
        type TEXT, -- 'TOPUP', 'TASK_DEDUCTION', 'STRIPE_CHARGE'
        description TEXT,
        task_id TEXT,
        created_at REAL,
        FOREIGN KEY (org_id) REFERENCES organizations(org_id)
    )
    """)

    # Registered LLM Engines (vLLM / Continuous Batching)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS registered_llms (
        model_id TEXT PRIMARY KEY,
        app_name TEXT,
        function_name TEXT,
        engine TEXT, -- 'vllm', 'transformers', 'mps', 'sglang'
        context_length INTEGER,
        created_at REAL
    )
    """)

    # Programmatic Sandboxes
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS sandboxes (
        sandbox_id TEXT PRIMARY KEY,
        app_name TEXT,
        worker_id TEXT,
        image TEXT,
        status TEXT, -- 'RUNNING', 'TERMINATED', 'ERROR'
        timeout INTEGER,
        cpu REAL,
        memory TEXT,
        created_at REAL,
        terminated_at REAL
    )
    """)

    # Multi-Tenant Dynamic LoRA Adapters
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS lora_adapters (
        adapter_id TEXT PRIMARY KEY,
        base_model TEXT,
        app_name TEXT,
        adapter_path TEXT,
        config_json TEXT,
        created_at REAL
    )
    """)

    # Custom Vanity Domains & TLS
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS custom_domains (
        domain TEXT PRIMARY KEY,
        app_name TEXT,
        endpoint_name TEXT,
        ssl_status TEXT, -- 'ACTIVE', 'PROVISIONING', 'SELF_SIGNED'
        cert_expires_at REAL,
        created_at REAL
    )
    """)

    # Incremental migrations for v1.6.x features (after all CREATE TABLE IF NOT EXISTS statements)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS volumes (
        volume_name TEXT PRIMARY KEY,
        org_id TEXT DEFAULT 'default-org',
        created_at REAL
    )
    """)

    migrations = [
        ("tasks", "keep_warm", "INTEGER DEFAULT 0"),
        ("tasks", "cpu", "REAL"),
        ("tasks", "memory", "TEXT"),
        ("tasks", "retries", "INTEGER DEFAULT 0"),
        ("tasks", "retry_count", "INTEGER DEFAULT 0"),
        ("tasks", "concurrency_limit", "INTEGER"),
        ("tasks", "region", "TEXT"),
        ("tasks", "sandbox", "TEXT DEFAULT 'docker'"),
        ("tasks", "debug_context", "TEXT"),
        ("tasks", "org_id", "TEXT DEFAULT 'default-org'"),
        ("tasks", "idempotency_key", "TEXT"),
        ("tasks", "payload_b64", "TEXT"),
        ("tasks", "invocation_json", "TEXT"),
        ("tasks", "mounts_json", "TEXT DEFAULT '[]'"),
        ("tasks", "ports_json", "TEXT DEFAULT '[]'"),
        ("tasks", "env_json", "TEXT DEFAULT '{}'"),
        ("tasks", "secrets_json", "TEXT DEFAULT '[]'"),
        ("tasks", "retries_remaining", "INTEGER DEFAULT 0"),
        ("tasks", "retry_backoff", "REAL DEFAULT 1.0"),
        ("tasks", "max_worker_recoveries", "INTEGER DEFAULT 2"),
        ("tasks", "worker_recovery_count", "INTEGER DEFAULT 0"),
        ("tasks", "attempt_count", "INTEGER DEFAULT 1"),
        ("tasks", "result_json", "TEXT"),
        ("web_endpoints", "keep_warm", "INTEGER DEFAULT 0"),
        ("web_endpoints", "auth", "INTEGER DEFAULT 0"),
        ("web_endpoints", "is_asgi", "INTEGER DEFAULT 0"),
        ("web_endpoints", "org_id", "TEXT DEFAULT 'default-org'"),
        ("web_endpoints", "invocation_meta_json", "TEXT DEFAULT '{}'"),
        ("cron_jobs", "org_id", "TEXT DEFAULT 'default-org'"),
        ("queues", "org_id", "TEXT DEFAULT 'default-org'"),
        ("compute_telemetry", "org_id", "TEXT DEFAULT 'default-org'"),
        ("workflows", "org_id", "TEXT DEFAULT 'default-org'"),
        ("artifacts", "org_id", "TEXT DEFAULT 'default-org'"),
        ("sandboxes", "org_id", "TEXT DEFAULT 'default-org'"),
        ("sandboxes", "runtime", "TEXT DEFAULT 'docker'"),
        ("registered_llms", "org_id", "TEXT DEFAULT 'default-org'"),
        ("registered_llms", "invocation_meta_json", "TEXT DEFAULT '{}'"),
        ("registered_llms", "payload_b64", "TEXT"),
        ("registered_llms", "image", "TEXT"),
        ("registered_llms", "image_recipe", "TEXT"),
        ("registered_llms", "gpu", "TEXT DEFAULT '0'"),
        ("registered_llms", "keep_warm", "INTEGER DEFAULT 0"),
        ("registered_llms", "timeout", "INTEGER DEFAULT 300"),
        ("lora_adapters", "org_id", "TEXT DEFAULT 'default-org'"),
        ("lora_adapters", "payload_b64", "TEXT"),
        ("custom_domains", "org_id", "TEXT DEFAULT 'default-org'"),
        ("custom_domains", "cert_path", "TEXT"),
        ("custom_domains", "key_path", "TEXT"),
        ("custom_domains", "cert_fingerprint", "TEXT"),
    ]
    for table_name, col_name, col_def in migrations:
        if config.database_backend() == "postgresql":
            cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN IF NOT EXISTS {col_name} {col_def}")
        else:
            cursor.execute(f"PRAGMA table_info({table_name})")
            if col_name not in {row["name"] for row in cursor.fetchall()}:
                cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")

    if config.database_backend() == "sqlite":
        # Migrate single-tenant secrets / kv_stores tables to org-isolated composite primary keys
        cursor.execute("PRAGMA table_info(secrets)")
        secret_cols = [r["name"] for r in cursor.fetchall()]
        if "org_id" not in secret_cols:
            cursor.execute("""
            CREATE TABLE secrets_v2 (
                org_id TEXT NOT NULL DEFAULT 'default-org',
                secret_name TEXT NOT NULL,
                env_vars_json TEXT,
                created_at REAL,
                updated_at REAL,
                PRIMARY KEY (org_id, secret_name)
            )
            """)
            cursor.execute("""
            INSERT OR IGNORE INTO secrets_v2 (org_id, secret_name, env_vars_json, created_at, updated_at)
            SELECT 'default-org', secret_name, env_vars_json, created_at, updated_at FROM secrets
            """)
            cursor.execute("DROP TABLE secrets")
            cursor.execute("ALTER TABLE secrets_v2 RENAME TO secrets")

        cursor.execute("PRAGMA table_info(kv_stores)")
        kv_cols = [r["name"] for r in cursor.fetchall()]
        if "org_id" not in kv_cols:
            cursor.execute("""
            CREATE TABLE kv_stores_v2 (
                org_id TEXT NOT NULL DEFAULT 'default-org',
                dict_name TEXT NOT NULL,
                key_name TEXT NOT NULL,
                value_json TEXT,
                updated_at REAL,
                PRIMARY KEY (org_id, dict_name, key_name)
            )
            """)
            cursor.execute("""
            INSERT OR IGNORE INTO kv_stores_v2 (org_id, dict_name, key_name, value_json, updated_at)
            SELECT 'default-org', dict_name, key_name, value_json, updated_at FROM kv_stores
            """)
            cursor.execute("DROP TABLE kv_stores")
            cursor.execute("ALTER TABLE kv_stores_v2 RENAME TO kv_stores")

    cursor.execute(
        "CREATE INDEX IF NOT EXISTS idx_tasks_org_idempotency ON tasks (org_id, idempotency_key)"
    )

    # Seed Default Organization & Root Admin Key if not present (strip stale placeholder defaults)
    cursor.execute("DELETE FROM api_keys WHERE token IN ('dev-secret-key', 'cluster-secret-token')")
    # Existing installations retain their token values at the client, while
    # the database representation is migrated in place exactly once.
    for row in cursor.execute("SELECT key_id, token FROM api_keys").fetchall():
        stored = row["token"]
        if not stored:
            cursor.execute("DELETE FROM api_keys WHERE key_id = ?", (row["key_id"],))
        elif not re.fullmatch(r"sha256:[0-9a-f]{64}", stored):
            cursor.execute("UPDATE api_keys SET token = ? WHERE key_id = ?", (_api_key_digest(stored), row["key_id"]))
    cursor.execute("SELECT COUNT(*) as cnt FROM organizations")
    if cursor.fetchone()["cnt"] == 0:
        cursor.execute("INSERT INTO organizations VALUES (?, ?, ?) ON CONFLICT DO NOTHING", ("default-org", "Default Organization", time.time()))

    if config.ADMIN_API_KEY and config.ADMIN_API_KEY not in config.INSECURE_DEFAULT_KEYS:
        cursor.execute("SELECT key_id FROM api_keys WHERE key_id = 'key-root'")
        if cursor.fetchone():
            cursor.execute("UPDATE api_keys SET token = ? WHERE key_id = 'key-root'", (_api_key_digest(config.ADMIN_API_KEY),))
        else:
            cursor.execute("INSERT INTO api_keys VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING", ("key-root", "default-org", "root-admin", _api_key_digest(config.ADMIN_API_KEY), "admin", time.time()))

    # Seed Default Organization Wallet with $50.00 Credit
    cursor.execute("SELECT COUNT(*) as cnt FROM billing_wallets WHERE org_id = 'default-org'")
    if cursor.fetchone()["cnt"] == 0:
        now = time.time()
        cursor.execute("INSERT INTO billing_wallets VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING", ("default-org", 50.0, 0.0, 0, now, now))

    # The caller commits or rolls back the schema transaction.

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
            status, worker_id, created_at, started_at, completed_at, logs, result_b64, result_json, error, debug_context, region, sandbox
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (task_id) DO UPDATE SET org_id = excluded.org_id, idempotency_key = excluded.idempotency_key, app_name = excluded.app_name, function_name = excluded.function_name, image = excluded.image, image_recipe = excluded.image_recipe, volumes = excluded.volumes, mounts_json = excluded.mounts_json, ports_json = excluded.ports_json, env_json = excluded.env_json, secrets_json = excluded.secrets_json, payload_b64 = excluded.payload_b64, invocation_json = excluded.invocation_json, gpu = excluded.gpu, timeout = excluded.timeout, keep_warm = excluded.keep_warm, cpu = excluded.cpu, memory = excluded.memory, retries = excluded.retries, retry_count = excluded.retry_count, retries_remaining = excluded.retries_remaining, retry_backoff = excluded.retry_backoff, concurrency_limit = excluded.concurrency_limit, max_worker_recoveries = excluded.max_worker_recoveries, worker_recovery_count = excluded.worker_recovery_count, attempt_count = excluded.attempt_count, status = excluded.status, worker_id = excluded.worker_id, created_at = excluded.created_at, started_at = excluded.started_at, completed_at = excluded.completed_at, logs = excluded.logs, result_b64 = excluded.result_b64, result_json = excluded.result_json, error = excluded.error, debug_context = excluded.debug_context, region = excluded.region, sandbox = excluded.sandbox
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
            json.dumps(task.get("env") or {}),
            json.dumps(task.get("secrets") or []),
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
            task.get("region"),
            task.get("sandbox") or "docker",
        ))
        conn.commit()
        conn.close()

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
            "env": _jload("env_json", {}),
            "secrets": _jload("secrets_json", []),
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
        }

    @staticmethod
    def get_all_tasks(limit: int = 100, org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT * FROM tasks WHERE org_id = ? ORDER BY created_at DESC LIMIT ?", (org_id, limit))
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
    def prepare_startup_recovery() -> dict:
        """
        Explicit control-plane restart recovery:
        - Preserves QUEUED tasks (with persisted payload_b64) so they are re-enqueued once workers join.
        - Re-queues interrupted RUNNING tasks that still have recovery budget AND persisted payload_b64
          (at-least-once semantics, bounded by max_worker_recoveries).
        - Marks exhausted or unrecoverable RUNNING/QUEUED tasks (missing payload_b64) as FAILED explicitly.
        """
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute("SELECT * FROM tasks WHERE status IN ('RUNNING', 'QUEUED') ORDER BY created_at ASC")
        rows = cursor.fetchall()
        requeued = 0
        failed = 0
        for r in rows:
            t = Database._hydrate_task_row(r)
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
                cursor.execute(
                    "UPDATE tasks SET status = 'QUEUED', worker_id = NULL, started_at = NULL, "
                    "worker_recovery_count = ?, attempt_count = ?, "
                    "error = NULL WHERE task_id = ?",
                    (rec_count + 1, int(t.get("attempt_count") or 1) + 1, t["task_id"]),
                )
                requeued += 1
            else:
                cursor.execute(
                    "UPDATE tasks SET status = 'FAILED', worker_id = NULL, completed_at = ?, "
                    "error = ? WHERE task_id = ?",
                    (now, ("Control plane restarted during a non-resumable WebSocket invocation" if (t.get("invocation") or {}).get("mode") == "asgi_ws" else f"Control plane restarted after exhausting bounded recovery attempts ({max_rec})"), t["task_id"]),
                )
                failed += 1

        cursor.execute(
            """
            UPDATE workflows
            SET status = 'INTERRUPTED'
            WHERE status = 'RUNNING'
            """
        )
        conn.commit()
        conn.close()
        return {"requeued": requeued, "failed": failed}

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
        cursor.execute("""
        INSERT INTO web_endpoints (
            endpoint_key, org_id, app_name, function_name, method, image, image_recipe,
            volumes, gpu, timeout, keep_warm, auth, is_asgi, invocation_meta_json, payload_b64, registered_at, total_invocations
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (endpoint_key) DO UPDATE SET org_id = excluded.org_id, app_name = excluded.app_name, function_name = excluded.function_name, method = excluded.method, image = excluded.image, image_recipe = excluded.image_recipe, volumes = excluded.volumes, gpu = excluded.gpu, timeout = excluded.timeout, keep_warm = excluded.keep_warm, auth = excluded.auth, is_asgi = excluded.is_asgi, invocation_meta_json = excluded.invocation_meta_json, payload_b64 = excluded.payload_b64, registered_at = excluded.registered_at, total_invocations = excluded.total_invocations
        """, (
            f"{ep['app_name']}/{ep['function_name']}",
            ep.get("org_id") or "default-org",
            ep["app_name"], ep["function_name"],
            ep["method"], ep["image"], json.dumps(ep.get("image_recipe")),
            json.dumps(ep.get("volumes")), 1 if ep.get("gpu") else 0, ep.get("timeout", 300),
            ep.get("keep_warm", 0), 1 if ep.get("auth") else 0, 1 if ep.get("is_asgi") else 0,
            json.dumps(ep.get("invocation_meta") or {}),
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
            eps.append({
                "org_id": (r["org_id"] if "org_id" in keys and r["org_id"] else "default-org"),
                "app_name": r["app_name"],
                "function_name": r["function_name"],
                "method": r["method"],
                "image": r["image"],
                "image_recipe": json.loads(r["image_recipe"]) if r["image_recipe"] else None,
                "volumes": json.loads(r["volumes"]) if r["volumes"] else {},
                "gpu": bool(r["gpu"]),
                "timeout": r["timeout"],
                "keep_warm": r["keep_warm"] if "keep_warm" in keys else 0,
                "auth": bool(r["auth"]) if "auth" in keys else False,
                "is_asgi": bool(r["is_asgi"]) if "is_asgi" in keys else False,
                "invocation_meta": meta_val,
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

    # KV Store (openmodal.Dict)
    @staticmethod
    def kv_set(dict_name: str, key: str, value: Any, org_id: str = "default-org"):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO kv_stores (org_id, dict_name, key_name, value_json, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (org_id, dict_name, key_name) DO UPDATE SET value_json = excluded.value_json, updated_at = excluded.updated_at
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

    # Queues (openmodal.Queue)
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
        cursor.execute("""
        INSERT INTO cron_jobs (
            job_key, org_id, app_name, function_name, schedule_type, schedule_expr,
            image, image_recipe, volumes, gpu, timeout, payload_b64,
            last_run_at, next_run_at, total_runs, is_active
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (job_key) DO UPDATE SET org_id = excluded.org_id, app_name = excluded.app_name, function_name = excluded.function_name, schedule_type = excluded.schedule_type, schedule_expr = excluded.schedule_expr, image = excluded.image, image_recipe = excluded.image_recipe, volumes = excluded.volumes, gpu = excluded.gpu, timeout = excluded.timeout, payload_b64 = excluded.payload_b64, last_run_at = excluded.last_run_at, next_run_at = excluded.next_run_at, total_runs = excluded.total_runs, is_active = excluded.is_active
        """, (
            f"{job['app_name']}/{job['function_name']}", job.get("org_id") or "default-org",
            job["app_name"], job["function_name"],
            job["schedule_type"], job["schedule_expr"], job["image"], json.dumps(job.get("image_recipe")),
            json.dumps(job.get("volumes")), 1 if job.get("gpu") else 0, job.get("timeout", 300),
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
                "volumes": json.loads(r["volumes"]) if r["volumes"] else {},
                "gpu": bool(r["gpu"]),
                "timeout": r["timeout"],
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
    def update_cron_run(job_key: str, last_run: float, next_run: float):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        UPDATE cron_jobs SET last_run_at = ?, next_run_at = ?, total_runs = total_runs + 1
        WHERE job_key = ?
        """, (last_run, next_run, job_key))
        conn.commit()
        conn.close()

    @staticmethod
    def delete_cron_job(job_key: str) -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM cron_jobs WHERE job_key = ?", (job_key,))
        changed = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return changed

    # Secrets Management (openmodal.Secret)
    @staticmethod
    def save_secret(name: str, env_vars: Dict[str, str], org_id: str = "default-org"):
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        org = org_id or "default-org"
        cursor.execute("""
        INSERT INTO secrets (org_id, secret_name, env_vars_json, created_at, updated_at)
        VALUES (?, ?, ?, COALESCE((SELECT created_at FROM secrets WHERE org_id = ? AND secret_name = ?), ?), ?)
        ON CONFLICT (org_id, secret_name) DO UPDATE SET env_vars_json = excluded.env_vars_json, created_at = excluded.created_at, updated_at = excluded.updated_at
        """, (org, name, json.dumps(env_vars), org, name, now, now))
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
            return json.loads(row["env_vars_json"])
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
            env_vars = json.loads(r["env_vars_json"])
            res.append({
                "org_id": r["org_id"],
                "secret_name": r["secret_name"],
                "keys": list(env_vars.keys()),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"]
            })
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
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT org_id FROM volumes WHERE volume_name = ?", (volume_name,))
        row = cursor.fetchone()
        if row:
            owner = row["org_id"] or "default-org"
            conn.close()
            return owner
        org = org_id or "default-org"
        cursor.execute("INSERT INTO volumes (volume_name, org_id, created_at) VALUES (?, ?, ?) ON CONFLICT DO NOTHING", (volume_name, org, time.time()))
        conn.commit()
        conn.close()
        return org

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
        cursor.execute("SELECT key_id, org_id, name, role FROM api_keys WHERE token = ? AND key_id != 'key-root'", (_api_key_digest(token),))
        row = cursor.fetchone()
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
        ON CONFLICT (task_id) DO UPDATE SET org_id = excluded.org_id, app_name = excluded.app_name, function_name = excluded.function_name, worker_id = excluded.worker_id, duration_seconds = excluded.duration_seconds, cpu_cores = excluded.cpu_cores, gpu_device = excluded.gpu_device, estimated_cost_usd = excluded.estimated_cost_usd, created_at = excluded.created_at
            """, (
                task["task_id"], task.get("org_id") or "default-org",
                task.get("app_name", "default"), task.get("function_name", "fn"),
                task.get("worker_id", "local"), duration, cpu, gpu_str, total_cost, completed_at
            ))
            conn.commit()
        except Exception:
            pass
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
        saved_usd = round(tot_cost * 2.5, 4)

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
            "estimated_cloud_savings_usd": saved_usd,
            "apps": apps_breakdown
        }

    @staticmethod
    def save_workflow(wf: dict):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO workflows (workflow_id, org_id, name, app_name, status, created_at, completed_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (workflow_id) DO UPDATE SET org_id = excluded.org_id, name = excluded.name, app_name = excluded.app_name, status = excluded.status, created_at = excluded.created_at, completed_at = excluded.completed_at
        """, (
            wf["workflow_id"],
            wf.get("org_id") or "default-org",
            wf.get("name", "workflow"),
            wf.get("app_name", "default"),
            wf.get("status", "RUNNING"),
            wf.get("created_at", time.time()),
            wf.get("completed_at")
        ))
        conn.commit()
        conn.close()

    @staticmethod
    def update_workflow_step(workflow_id: str, step_name: str, task_id: Optional[str], status: str, duration_seconds: float = 0.0, result_json: str = "", error: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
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
        conn.commit()
        conn.close()

    @staticmethod
    def get_workflow(workflow_id: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM workflows WHERE workflow_id = ? OR workflow_id LIKE ? || '%' LIMIT 1", (workflow_id, workflow_id))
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
        cursor.execute("SELECT * FROM workflows WHERE workflow_id = ? OR workflow_id LIKE ? || '%' LIMIT 1", (workflow_id, workflow_id))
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
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO artifacts (name, version, org_id, manifest, total_bytes, created_at)
        VALUES (?, ?, ?, ?, ?, ?)
        ON CONFLICT (name, version) DO UPDATE SET org_id = excluded.org_id, manifest = excluded.manifest, total_bytes = excluded.total_bytes, created_at = excluded.created_at
        """, (name, version, org_id or "default-org", json.dumps(manifest), total_bytes, time.time()))
        conn.commit()
        conn.close()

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
    def save_artifact_blob(sha256: str, size_bytes: int, path: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO artifact_blobs (sha256, size_bytes, path, created_at)
        VALUES (?, ?, ?, ?)
        ON CONFLICT (sha256) DO UPDATE SET size_bytes = excluded.size_bytes, path = excluded.path, created_at = excluded.created_at
        """, (sha256, size_bytes, path, time.time()))
        conn.commit()
        conn.close()

    @staticmethod
    def get_artifact_blob(sha256: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM artifact_blobs WHERE sha256 = ?", (sha256,))
        row = cursor.fetchone()
        conn.close()
        return dict(row) if row else None

    # ---------------- HA Cluster Replication Methods ----------------
    @staticmethod
    def register_ha_node(node_id: str, host: str, port: int, role: str = "FOLLOWER"):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO ha_cluster_nodes (node_id, host, port, role, last_heartbeat, is_active)
        VALUES (?, ?, ?, ?, ?, 1)
        ON CONFLICT (node_id) DO UPDATE SET host = excluded.host, port = excluded.port, role = excluded.role, last_heartbeat = excluded.last_heartbeat, is_active = excluded.is_active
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
    def expire_stale_ha_nodes(ttl_seconds: float = 15.0) -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute(
            "UPDATE ha_cluster_nodes SET is_active = 0 WHERE is_active = 1 AND (? - last_heartbeat) > ?",
            (now, ttl_seconds),
        )
        expired_count = cursor.rowcount
        # If no active LEADER remains, automatically fail over to the healthiest active FOLLOWER
        cursor.execute("SELECT node_id FROM ha_cluster_nodes WHERE role = 'LEADER' AND is_active = 1 LIMIT 1")
        active_leader = cursor.fetchone()
        promoted_leader = None
        if not active_leader:
            cursor.execute(
                "SELECT node_id FROM ha_cluster_nodes WHERE is_active = 1 ORDER BY last_heartbeat DESC LIMIT 1"
            )
            candidate = cursor.fetchone()
            if candidate:
                promoted_leader = candidate["node_id"]
                cursor.execute("UPDATE ha_cluster_nodes SET role = 'FOLLOWER' WHERE role = 'LEADER'")
                cursor.execute("UPDATE ha_cluster_nodes SET role = 'LEADER' WHERE node_id = ?", (promoted_leader,))
        conn.commit()
        conn.close()
        return {"expired_count": expired_count, "promoted_leader": promoted_leader}

    @staticmethod
    def list_ha_nodes(ttl_seconds: float = 15.0):
        Database.expire_stale_ha_nodes(ttl_seconds=ttl_seconds)
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM ha_cluster_nodes ORDER BY role ASC, last_heartbeat DESC")
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    @staticmethod
    def elect_ha_leader(node_id: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("UPDATE ha_cluster_nodes SET role = 'FOLLOWER' WHERE role = 'LEADER'")
        cursor.execute("UPDATE ha_cluster_nodes SET role = 'LEADER', last_heartbeat = ?, is_active = 1 WHERE node_id = ?", (time.time(), node_id))
        conn.commit()
        conn.close()

    # ---------------- Billing & Micro-Metering Methods ----------------
    @staticmethod
    def get_wallet(org_id: str = "default-org") -> dict:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
        row = cursor.fetchone()
        if not row:
            now = time.time()
            init_bal = 50.0 if org_id == "default-org" else 0.0
            cursor.execute("INSERT INTO billing_wallets VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING", (org_id, init_bal, 0.0, 0, now, now))
            conn.commit()
            cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
            row = cursor.fetchone()
        conn.close()
        return dict(row) if row else {"org_id": org_id, "balance_usd": 0.0, "total_spent_usd": 0.0}

    @staticmethod
    def topup_wallet(org_id: str, amount_usd: float, description: str = "Wallet Top-Up") -> dict:
        import math
        import uuid
        from contextlib import closing
        if not math.isfinite(amount_usd) or amount_usd <= 0:
            raise ValueError("Credit amount must be finite and positive")
        now = time.time()
        with closing(get_db()) as conn, conn:
            _begin_serialized_write(conn, 761002)
            conn.execute("INSERT INTO billing_wallets VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING", (org_id, 0.0, 0.0, 0, now, now))
            conn.execute("UPDATE billing_wallets SET balance_usd = balance_usd + ?, updated_at = ? WHERE org_id = ?", (amount_usd, now, org_id))
            conn.execute("""
                INSERT INTO billing_transactions (transaction_id, org_id, amount_usd, type, description, task_id, created_at)
                VALUES (?, ?, ?, 'TOPUP', ?, NULL, ?)
            """, (f"tx_{uuid.uuid4().hex}", org_id, amount_usd, description, now))
            return dict(conn.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,)).fetchone())

    @staticmethod
    def deduct_wallet(org_id: str, amount_usd: float, task_id: Optional[str] = None, description: str = "Compute Usage") -> bool:
        import math
        import uuid
        from contextlib import closing
        if not math.isfinite(amount_usd) or amount_usd <= 0:
            raise ValueError("Debit amount must be finite and positive")
        now = time.time()
        # Serialize the duplicate check, conditional debit and ledger insert.
        # No funds can be spent twice by concurrent SQLite writers.
        with closing(get_db()) as conn, conn:
            _begin_serialized_write(conn, 761002)
            if task_id is not None:
                prior = conn.execute(
                    "SELECT amount_usd FROM billing_transactions WHERE org_id = ? AND task_id = ? AND type = 'TASK_DEDUCTION'",
                    (org_id, task_id),
                ).fetchone()
                if prior is not None:
                    if prior["amount_usd"] != amount_usd:
                        raise ValueError("Conflicting amount for previously charged task")
                    return True
            initial_balance = 50.0 if org_id == "default-org" else 0.0
            conn.execute("INSERT INTO billing_wallets VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT DO NOTHING", (org_id, initial_balance, 0.0, 0, now, now))
            updated = conn.execute("""
                UPDATE billing_wallets
                SET balance_usd = balance_usd - ?, total_spent_usd = total_spent_usd + ?, updated_at = ?
                WHERE org_id = ? AND balance_usd >= ?
            """, (amount_usd, amount_usd, now, org_id, amount_usd))
            if updated.rowcount != 1:
                return False
            conn.execute("""
                INSERT INTO billing_transactions (transaction_id, org_id, amount_usd, type, description, task_id, created_at)
                VALUES (?, ?, ?, 'TASK_DEDUCTION', ?, ?, ?)
            """, (f"tx_{uuid.uuid4().hex}", org_id, amount_usd, description, task_id, now))
            return True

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
        ON CONFLICT (model_id) DO UPDATE SET org_id = excluded.org_id, app_name = excluded.app_name, function_name = excluded.function_name, engine = excluded.engine, context_length = excluded.context_length, created_at = excluded.created_at, payload_b64 = excluded.payload_b64, image = excluded.image, image_recipe = excluded.image_recipe, gpu = excluded.gpu, keep_warm = excluded.keep_warm, timeout = excluded.timeout, invocation_meta_json = excluded.invocation_meta_json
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
        INSERT INTO sandboxes (sandbox_id, org_id, app_name, worker_id, image, status, timeout, cpu, memory, created_at, terminated_at, runtime)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        ON CONFLICT (sandbox_id) DO UPDATE SET org_id = excluded.org_id, app_name = excluded.app_name, worker_id = excluded.worker_id, image = excluded.image, status = excluded.status, timeout = excluded.timeout, cpu = excluded.cpu, memory = excluded.memory, created_at = excluded.created_at, terminated_at = excluded.terminated_at, runtime = excluded.runtime
        """, (sandbox_id, org, app_name, worker_id, image, status, timeout, cpu, memory, now, runtime))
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
        ON CONFLICT (adapter_id) DO UPDATE SET org_id = excluded.org_id, base_model = excluded.base_model, app_name = excluded.app_name, adapter_path = excluded.adapter_path, config_json = excluded.config_json, created_at = excluded.created_at, payload_b64 = excluded.payload_b64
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
        ON CONFLICT (domain) DO UPDATE SET org_id = excluded.org_id, app_name = excluded.app_name, endpoint_name = excluded.endpoint_name, ssl_status = excluded.ssl_status, cert_expires_at = excluded.cert_expires_at, created_at = excluded.created_at, cert_path = excluded.cert_path, key_path = excluded.key_path, cert_fingerprint = excluded.cert_fingerprint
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
            "INSERT INTO acme_challenges (token, domain, key_authorization, created_at) VALUES (?, ?, ?, ?)
        ON CONFLICT (token) DO UPDATE SET domain = excluded.domain, key_authorization = excluded.key_authorization, created_at = excluded.created_at",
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

