import sqlite3
import json
import time
import os
from typing import Dict, List, Optional, Any
from .config import DB_PATH, ADMIN_API_KEY

def get_db():
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    """Initializes persistent SQLite schema."""
    conn = get_db()
    cursor = conn.cursor()
    try:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
    except Exception:
        pass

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

    # Ensure columns exist if table was already created in earlier versions
    try:
        cursor.execute("ALTER TABLE tasks ADD COLUMN keep_warm INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE tasks ADD COLUMN cpu REAL")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE tasks ADD COLUMN memory TEXT")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE tasks ADD COLUMN retries INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE tasks ADD COLUMN retry_count INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE tasks ADD COLUMN concurrency_limit INTEGER")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE web_endpoints ADD COLUMN keep_warm INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE web_endpoints ADD COLUMN auth INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass
    try:
        cursor.execute("ALTER TABLE web_endpoints ADD COLUMN is_asgi INTEGER DEFAULT 0")
    except sqlite3.OperationalError:
        pass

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
        dict_name TEXT,
        key_name TEXT,
        value_json TEXT,
        updated_at REAL,
        PRIMARY KEY (dict_name, key_name)
    )
    """)

    # Distributed Queues (openmodal.Queue)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS queues (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        queue_name TEXT,
        item_json TEXT,
        created_at REAL
    )
    """)

    # Secrets Table (openmodal.Secret)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS secrets (
        secret_name TEXT PRIMARY KEY,
        env_vars_json TEXT,
        created_at REAL,
        updated_at REAL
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
    migrations = [
        ("tasks", "debug_context", "TEXT"),
        ("registered_llms", "payload_b64", "TEXT"),
        ("registered_llms", "image", "TEXT"),
        ("registered_llms", "image_recipe", "TEXT"),
        ("registered_llms", "gpu", "TEXT DEFAULT '0'"),
        ("registered_llms", "keep_warm", "INTEGER DEFAULT 0"),
        ("registered_llms", "timeout", "INTEGER DEFAULT 300"),
        ("lora_adapters", "payload_b64", "TEXT"),
        ("custom_domains", "cert_path", "TEXT"),
        ("custom_domains", "key_path", "TEXT"),
        ("custom_domains", "cert_fingerprint", "TEXT"),
    ]
    for table_name, col_name, col_def in migrations:
        try:
            cursor.execute(f"ALTER TABLE {table_name} ADD COLUMN {col_name} {col_def}")
        except sqlite3.OperationalError:
            pass

    # Seed Default Organization & Root Admin Key if not present
    cursor.execute("SELECT COUNT(*) as cnt FROM organizations")
    if cursor.fetchone()["cnt"] == 0:
        cursor.execute("INSERT OR IGNORE INTO organizations VALUES (?, ?, ?)", ("default-org", "Default Organization", time.time()))

    cursor.execute("SELECT COUNT(*) as cnt FROM api_keys")
    if cursor.fetchone()["cnt"] == 0:
        cursor.execute("INSERT OR IGNORE INTO api_keys VALUES (?, ?, ?, ?, ?, ?)", ("key-root", "default-org", "root-admin", ADMIN_API_KEY, "admin", time.time()))

    # Seed Default Organization Wallet with $50.00 Credit
    cursor.execute("SELECT COUNT(*) as cnt FROM billing_wallets WHERE org_id = 'default-org'")
    if cursor.fetchone()["cnt"] == 0:
        now = time.time()
        cursor.execute("INSERT OR IGNORE INTO billing_wallets VALUES (?, ?, ?, ?, ?, ?)", ("default-org", 50.0, 0.0, 0, now, now))

    conn.commit()
    conn.close()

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
        INSERT OR REPLACE INTO tasks (
            task_id, app_name, function_name, image, image_recipe, volumes, gpu, timeout, keep_warm,
            cpu, memory, retries, retry_count, concurrency_limit,
            status, worker_id, created_at, started_at, completed_at, logs, result_b64, error, debug_context
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            task["task_id"], task.get("app_name"), task.get("function_name"), task.get("image"),
            json.dumps(task.get("image_recipe")), json.dumps(task.get("volumes")),
            gpu_str, task.get("timeout", 300), task.get("keep_warm", 0),
            task.get("cpu"), task.get("memory"), task.get("retries", 0), task.get("retry_count", 0),
            task.get("concurrency_limit"),
            task.get("status", "QUEUED"),
            task.get("worker_id"), task.get("created_at"), task.get("started_at"),
            task.get("completed_at"), json.dumps(task.get("logs", [])),
            task.get("result_b64"), task.get("error"),
            json.dumps(task.get("debug_context")) if task.get("debug_context") is not None else None
        ))
        conn.commit()
        conn.close()

    @staticmethod
    def get_all_tasks(limit: int = 100) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM tasks ORDER BY created_at DESC LIMIT ?", (limit,))
        rows = cursor.fetchall()
        tasks = []
        for r in rows:
            keys = r.keys()
            dbg_raw = r["debug_context"] if "debug_context" in keys else None
            try:
                dbg_val = json.loads(dbg_raw) if dbg_raw else None
            except Exception:
                dbg_val = None
            tasks.append({
                "task_id": r["task_id"],
                "app_name": r["app_name"],
                "function_name": r["function_name"],
                "image": r["image"],
                "image_recipe": json.loads(r["image_recipe"]) if r["image_recipe"] else None,
                "volumes": json.loads(r["volumes"]) if r["volumes"] else {},
                "gpu": r["gpu"],
                "timeout": r["timeout"],
                "keep_warm": r["keep_warm"] if "keep_warm" in keys else 0,
                "cpu": r["cpu"] if "cpu" in keys else None,
                "memory": r["memory"] if "memory" in keys else None,
                "retries": r["retries"] if "retries" in keys else 0,
                "retry_count": r["retry_count"] if "retry_count" in keys else 0,
                "status": r["status"],
                "worker_id": r["worker_id"],
                "created_at": r["created_at"],
                "started_at": r["started_at"],
                "completed_at": r["completed_at"],
                "logs": json.loads(r["logs"]) if r["logs"] else [],
                "result_b64": r["result_b64"],
                "error": r["error"],
                "debug_context": dbg_val
            })
        conn.close()
        return tasks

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
        INSERT OR REPLACE INTO web_endpoints (
            endpoint_key, app_name, function_name, method, image, image_recipe,
            volumes, gpu, timeout, keep_warm, auth, is_asgi, payload_b64, registered_at, total_invocations
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            f"{ep['app_name']}/{ep['function_name']}", ep["app_name"], ep["function_name"],
            ep["method"], ep["image"], json.dumps(ep.get("image_recipe")),
            json.dumps(ep.get("volumes")), 1 if ep.get("gpu") else 0, ep.get("timeout", 300),
            ep.get("keep_warm", 0), 1 if ep.get("auth") else 0, 1 if ep.get("is_asgi") else 0,
            ep["payload_b64"], ep.get("registered_at", time.time()), ep.get("total_invocations", 0)
        ))
        conn.commit()
        conn.close()

    @staticmethod
    def load_endpoints() -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM web_endpoints")
        rows = cursor.fetchall()
        eps = []
        for r in rows:
            keys = r.keys()
            eps.append({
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
    def kv_set(dict_name: str, key: str, value: Any):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT OR REPLACE INTO kv_stores (dict_name, key_name, value_json, updated_at)
        VALUES (?, ?, ?, ?)
        """, (dict_name, key, json.dumps(value), time.time()))
        conn.commit()
        conn.close()

    @staticmethod
    def kv_get(dict_name: str, key: str) -> Optional[Any]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        SELECT value_json FROM kv_stores WHERE dict_name = ? AND key_name = ?
        """, (dict_name, key))
        row = cursor.fetchone()
        conn.close()
        if row:
            return json.loads(row["value_json"])
        return None

    @staticmethod
    def kv_get_all(dict_name: str) -> Dict[str, Any]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        SELECT key_name, value_json FROM kv_stores WHERE dict_name = ?
        """, (dict_name,))
        rows = cursor.fetchall()
        conn.close()
        return {r["key_name"]: json.loads(r["value_json"]) for r in rows}

    @staticmethod
    def kv_delete(dict_name: str, key: str) -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM kv_stores WHERE dict_name = ? AND key_name = ?", (dict_name, key))
        affected = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return affected

    # Queues (openmodal.Queue)
    @staticmethod
    def queue_put(queue_name: str, item: Any):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO queues (queue_name, item_json, created_at) VALUES (?, ?, ?)
        """, (queue_name, json.dumps(item), time.time()))
        conn.commit()
        conn.close()

    @staticmethod
    def queue_pop(queue_name: str) -> Optional[Any]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        SELECT id, item_json FROM queues WHERE queue_name = ? ORDER BY id ASC LIMIT 1
        """, (queue_name,))
        row = cursor.fetchone()
        if not row:
            conn.close()
            return None
        
        item_id = row["id"]
        val = json.loads(row["item_json"])
        cursor.execute("DELETE FROM queues WHERE id = ?", (item_id,))
        conn.commit()
        conn.close()
        return val

    @staticmethod
    def queue_size(queue_name: str) -> int:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT COUNT(*) as cnt FROM queues WHERE queue_name = ?", (queue_name,))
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
        INSERT OR REPLACE INTO cron_jobs (
            job_key, app_name, function_name, schedule_type, schedule_expr,
            image, image_recipe, volumes, gpu, timeout, payload_b64,
            last_run_at, next_run_at, total_runs, is_active
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            f"{job['app_name']}/{job['function_name']}", job["app_name"], job["function_name"],
            job["schedule_type"], job["schedule_expr"], job["image"], json.dumps(job.get("image_recipe")),
            json.dumps(job.get("volumes")), 1 if job.get("gpu") else 0, job.get("timeout", 300),
            job["payload_b64"], job.get("last_run_at"), job.get("next_run_at", time.time()),
            job.get("total_runs", 0), 1 if job.get("is_active", True) else 0
        ))
        conn.commit()
        conn.close()

    @staticmethod
    def load_cron_jobs() -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM cron_jobs")
        rows = cursor.fetchall()
        jobs = []
        for r in rows:
            jobs.append({
                "job_key": r["job_key"],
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
    def save_secret(name: str, env_vars: Dict[str, str]):
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute("""
        INSERT OR REPLACE INTO secrets (secret_name, env_vars_json, created_at, updated_at)
        VALUES (?, ?, COALESCE((SELECT created_at FROM secrets WHERE secret_name = ?), ?), ?)
        """, (name, json.dumps(env_vars), name, now, now))
        conn.commit()
        conn.close()

    @staticmethod
    def get_secret(name: str) -> Optional[Dict[str, str]]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT env_vars_json FROM secrets WHERE secret_name = ?", (name,))
        row = cursor.fetchone()
        conn.close()
        if row:
            return json.loads(row["env_vars_json"])
        return None

    @staticmethod
    def list_secrets() -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT secret_name, env_vars_json, created_at, updated_at FROM secrets ORDER BY secret_name ASC")
        rows = cursor.fetchall()
        res = []
        for r in rows:
            env_vars = json.loads(r["env_vars_json"])
            res.append({
                "secret_name": r["secret_name"],
                "keys": list(env_vars.keys()),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"]
            })
        conn.close()
        return res

    @staticmethod
    def delete_secret(name: str) -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM secrets WHERE secret_name = ?", (name,))
        affected = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return affected

    # App Lifecycle Management
    @staticmethod
    def delete_app(app_name: str):
        conn = get_db()
        cursor = conn.cursor()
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
        """, (key_id, org_id, name, token, role, now))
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
            tok = r["token"]
            masked = tok[:7] + "..." + tok[-4:] if len(tok) > 12 else "***"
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
        cursor.execute("DELETE FROM api_keys WHERE key_id = ? OR token = ?", (key_id, key_id))
        affected = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return affected

    @staticmethod
    def validate_token(token: str) -> Optional[dict]:
        if not token:
            return None
        if token == ADMIN_API_KEY:
            return {"key_id": "key-root", "org_id": "default-org", "name": "root-admin", "role": "admin"}
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT key_id, org_id, name, role FROM api_keys WHERE token = ?", (token,))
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
            INSERT OR REPLACE INTO compute_telemetry (
                task_id, app_name, function_name, worker_id,
                duration_seconds, cpu_cores, gpu_device, estimated_cost_usd, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """, (
                task["task_id"], task.get("app_name", "default"), task.get("function_name", "fn"),
                task.get("worker_id", "local"), duration, cpu, gpu_str, total_cost, completed_at
            ))
            conn.commit()
        except Exception:
            pass
        finally:
            conn.close()

    @staticmethod
    def get_compute_summary() -> dict:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        SELECT
            COUNT(*) as total_tasks,
            SUM(duration_seconds) as total_duration,
            SUM(duration_seconds * cpu_cores) as total_cpu_seconds,
            SUM(CASE WHEN gpu_device != '' THEN duration_seconds ELSE 0 END) as total_gpu_seconds,
            SUM(estimated_cost_usd) as total_estimated_cost
        FROM compute_telemetry
        """)
        row = cursor.fetchone()
        tot_tasks = row["total_tasks"] or 0
        tot_duration = round(row["total_duration"] or 0, 2)
        tot_cpu_sec = round(row["total_cpu_seconds"] or 0, 2)
        tot_gpu_sec = round(row["total_gpu_seconds"] or 0, 2)
        tot_cost = round(row["total_estimated_cost"] or 0, 4)
        saved_usd = round(tot_cost * 2.5, 4)

        cursor.execute("""
        SELECT
            app_name,
            COUNT(*) as task_count,
            SUM(duration_seconds) as duration,
            SUM(estimated_cost_usd) as cost
        FROM compute_telemetry
        GROUP BY app_name
        ORDER BY cost DESC
        LIMIT 10
        """)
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
        INSERT OR REPLACE INTO workflows (workflow_id, name, app_name, status, created_at, completed_at)
        VALUES (?, ?, ?, ?, ?, ?)
        """, (
            wf["workflow_id"],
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
    def list_workflows(limit: int = 50):
        conn = get_db()
        cursor = conn.cursor()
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
    def save_artifact(name: str, version: str, manifest: dict, total_bytes: int):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT OR REPLACE INTO artifacts (name, version, manifest, total_bytes, created_at)
        VALUES (?, ?, ?, ?, ?)
        """, (name, version, json.dumps(manifest), total_bytes, time.time()))
        conn.commit()
        conn.close()

    @staticmethod
    def get_artifact(name: str, version: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
        if version and version != "latest":
            cursor.execute("SELECT * FROM artifacts WHERE name = ? AND version = ?", (name, version))
            row = cursor.fetchone()
        else:
            # Get latest version by created_at
            cursor.execute("SELECT * FROM artifacts WHERE name = ? ORDER BY created_at DESC LIMIT 1", (name,))
            row = cursor.fetchone()
        conn.close()
        if not row:
            return None
        res = dict(row)
        res["manifest"] = json.loads(res["manifest"]) if res["manifest"] else {}
        return res

    @staticmethod
    def list_artifacts():
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT name, version, total_bytes, created_at FROM artifacts ORDER BY name ASC, created_at DESC")
        rows = [dict(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    @staticmethod
    def delete_artifact(name: str, version: Optional[str] = None):
        conn = get_db()
        cursor = conn.cursor()
        if version:
            cursor.execute("DELETE FROM artifacts WHERE name = ? AND version = ?", (name, version))
        else:
            cursor.execute("DELETE FROM artifacts WHERE name = ?", (name,))
        conn.commit()
        conn.close()

    @staticmethod
    def save_artifact_blob(sha256: str, size_bytes: int, path: str):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT OR REPLACE INTO artifact_blobs (sha256, size_bytes, path, created_at)
        VALUES (?, ?, ?, ?)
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
        INSERT OR REPLACE INTO ha_cluster_nodes (node_id, host, port, role, last_heartbeat, is_active)
        VALUES (?, ?, ?, ?, ?, 1)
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
            cursor.execute("INSERT OR IGNORE INTO billing_wallets VALUES (?, ?, ?, ?, ?, ?)", (org_id, init_bal, 0.0, 0, now, now))
            conn.commit()
            cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
            row = cursor.fetchone()
        conn.close()
        return dict(row) if row else {"org_id": org_id, "balance_usd": 0.0, "total_spent_usd": 0.0}

    @staticmethod
    def topup_wallet(org_id: str, amount_usd: float, description: str = "Wallet Top-Up") -> dict:
        import uuid
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        # Ensure wallet exists
        cursor.execute("INSERT OR IGNORE INTO billing_wallets VALUES (?, ?, ?, ?, ?, ?)", (org_id, 0.0, 0.0, 0, now, now))
        cursor.execute("UPDATE billing_wallets SET balance_usd = balance_usd + ?, updated_at = ? WHERE org_id = ?", (amount_usd, now, org_id))
        
        tx_id = f"tx_{uuid.uuid4().hex[:12]}"
        cursor.execute("""
        INSERT INTO billing_transactions (transaction_id, org_id, amount_usd, type, description, task_id, created_at)
        VALUES (?, ?, ?, 'TOPUP', ?, NULL, ?)
        """, (tx_id, org_id, amount_usd, description, now))
        conn.commit()
        
        cursor.execute("SELECT * FROM billing_wallets WHERE org_id = ?", (org_id,))
        updated = dict(cursor.fetchone())
        conn.close()
        return updated

    @staticmethod
    def deduct_wallet(org_id: str, amount_usd: float, task_id: Optional[str] = None, description: str = "Compute Usage") -> bool:
        import uuid
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute("SELECT balance_usd FROM billing_wallets WHERE org_id = ?", (org_id,))
        row = cursor.fetchone()
        if not row:
            # Seed wallet with $50 credit
            cursor.execute("INSERT OR IGNORE INTO billing_wallets VALUES (?, ?, ?, ?, ?, ?)", (org_id, 50.0, 0.0, 0, now, now))
            conn.commit()
            cursor.execute("SELECT balance_usd FROM billing_wallets WHERE org_id = ?", (org_id,))
            row = cursor.fetchone()
        
        bal = row["balance_usd"]
        if bal < amount_usd:
            conn.close()
            return False  # Insufficient funds
        
        cursor.execute("UPDATE billing_wallets SET balance_usd = balance_usd - ?, total_spent_usd = total_spent_usd + ?, updated_at = ? WHERE org_id = ?", (amount_usd, amount_usd, now, org_id))
        tx_id = f"tx_{uuid.uuid4().hex[:12]}"
        cursor.execute("""
        INSERT INTO billing_transactions (transaction_id, org_id, amount_usd, type, description, task_id, created_at)
        VALUES (?, ?, ?, 'TASK_DEDUCTION', ?, ?, ?)
        """, (tx_id, org_id, amount_usd, description, task_id, now))
        conn.commit()
        conn.close()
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
        INSERT OR REPLACE INTO registered_llms (
            model_id, app_name, function_name, engine, context_length, created_at,
            payload_b64, image, image_recipe, gpu, keep_warm, timeout
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            model_id, app_name, function_name, engine, context_length, now,
            payload_b64 or "", image or "python:3.10-slim",
            json.dumps(image_recipe) if image_recipe else None,
            gpu_str, int(keep_warm or 0), int(timeout or 300)
        ))
        conn.commit()
        conn.close()

    @staticmethod
    def _hydrate_llm_row(row) -> dict:
        d = dict(row)
        d["gpu"] = Database._decode_gpu_val(d.get("gpu"))
        recipe_raw = d.get("image_recipe")
        try:
            d["image_recipe"] = json.loads(recipe_raw) if recipe_raw else None
        except Exception:
            d["image_recipe"] = None
        return d

    @staticmethod
    def list_registered_llms() -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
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
    def save_sandbox(sandbox_id: str, app_name: str, worker_id: str, image: str, status: str = "RUNNING", timeout: int = 600, cpu: float = 1.0, memory: str = "2GiB") -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute("""
        INSERT OR REPLACE INTO sandboxes (sandbox_id, app_name, worker_id, image, status, timeout, cpu, memory, created_at, terminated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
        """, (sandbox_id, app_name, worker_id, image, status, timeout, cpu, memory, now))
        conn.commit()
        conn.close()
        return {
            "sandbox_id": sandbox_id,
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
    def list_sandboxes(app_name: Optional[str] = None, status: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        query = "SELECT * FROM sandboxes WHERE 1=1"
        params = []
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
    def save_lora_adapter(adapter_id: str, base_model: str, app_name: str, adapter_path: str = "", config_json: str = "{}", payload_b64: str = "") -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        cursor.execute("""
        INSERT OR REPLACE INTO lora_adapters (adapter_id, base_model, app_name, adapter_path, config_json, created_at, payload_b64)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (adapter_id, base_model, app_name, adapter_path, config_json, now, payload_b64 or ""))
        conn.commit()
        conn.close()
        return {
            "adapter_id": adapter_id,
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
    def list_lora_adapters(base_model: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if base_model:
            cursor.execute("SELECT * FROM lora_adapters WHERE base_model = ? ORDER BY created_at DESC", (base_model,))
        else:
            cursor.execute("SELECT * FROM lora_adapters ORDER BY created_at DESC")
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
    ) -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        expires_at = cert_expires_at if cert_expires_at is not None else (now + 90 * 86400)
        dom_clean = domain.lower().strip()
        cursor.execute("""
        INSERT OR REPLACE INTO custom_domains (
            domain, app_name, endpoint_name, ssl_status, cert_expires_at, created_at,
            cert_path, key_path, cert_fingerprint
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (dom_clean, app_name, endpoint_name, ssl_status, expires_at, now, cert_path, key_path, cert_fingerprint))
        conn.commit()
        conn.close()
        return {
            "domain": dom_clean,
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
            "INSERT OR REPLACE INTO acme_challenges (token, domain, key_authorization, created_at) VALUES (?, ?, ?, ?)",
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
    def list_custom_domains(app_name: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if app_name:
            cursor.execute("SELECT * FROM custom_domains WHERE app_name = ? ORDER BY created_at DESC", (app_name,))
        else:
            cursor.execute("SELECT * FROM custom_domains ORDER BY created_at DESC")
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

