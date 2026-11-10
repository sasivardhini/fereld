import sqlite3
import json
import time
import os
from typing import Dict, List, Optional, Any
from pathlib import Path

DB_PATH = Path(os.getenv("OPENMODAL_DB_PATH", "/Users/sasivardhini/Documents/openmodal/openmodal.db"))

def get_db():
    conn = sqlite3.connect(str(DB_PATH), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn

def init_db():
    """Initializes persistent SQLite schema."""
    conn = get_db()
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
            status, worker_id, created_at, started_at, completed_at, logs, result_b64, error
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            task["task_id"], task.get("app_name"), task.get("function_name"), task.get("image"),
            json.dumps(task.get("image_recipe")), json.dumps(task.get("volumes")),
            gpu_str, task.get("timeout", 300), task.get("keep_warm", 0),
            task.get("cpu"), task.get("memory"), task.get("retries", 0), task.get("retry_count", 0),
            task.get("concurrency_limit"),
            task.get("status", "QUEUED"),
            task.get("worker_id"), task.get("created_at"), task.get("started_at"),
            task.get("completed_at"), json.dumps(task.get("logs", [])),
            task.get("result_b64"), task.get("error")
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
            tasks.append({
                "task_id": r["task_id"],
                "app_name": r["app_name"],
                "function_name": r["function_name"],
                "image": r["image"],
                "image_recipe": json.loads(r["image_recipe"]) if r["image_recipe"] else None,
                "volumes": json.loads(r["volumes"]) if r["volumes"] else {},
                "gpu": r["gpu"],
                "timeout": r["timeout"],
                "keep_warm": r["keep_warm"] if "keep_warm" in r.keys() else 0,
                "cpu": r["cpu"] if "cpu" in r.keys() else None,
                "memory": r["memory"] if "memory" in r.keys() else None,
                "retries": r["retries"] if "retries" in r.keys() else 0,
                "retry_count": r["retry_count"] if "retry_count" in r.keys() else 0,
                "status": r["status"],
                "worker_id": r["worker_id"],
                "created_at": r["created_at"],
                "started_at": r["started_at"],
                "completed_at": r["completed_at"],
                "logs": json.loads(r["logs"]) if r["logs"] else [],
                "result_b64": r["result_b64"],
                "error": r["error"]
            })
        conn.close()
        return tasks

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

