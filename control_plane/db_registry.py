"""Deployed endpoints, schedules, models and domains, plus shared state and secrets."""

from __future__ import annotations

import json
import logging
import time
from contextlib import closing
from typing import Any, Dict, List, Optional

from . import config
from .db_backend import db_transaction, get_db
from .security import (
    decrypt_secret_payload,
    encrypt_secret_payload,
)

log = logging.getLogger("fereld.database")


def _begin_serialized_write(conn, key: int):
    """Serialize read/modify/write transactions across database connections."""
    if config.database_backend() == "postgresql":
        conn.execute("SELECT pg_advisory_xact_lock(?)", (key,))
    else:
        conn.execute("BEGIN IMMEDIATE")


class RegistryStore:
    @staticmethod
    def save_endpoint(ep: dict):
        conn = get_db()
        cursor = conn.cursor()
        org = ep.get("org_id") or "default-org"
        cursor.execute("""
        INSERT INTO web_endpoints (
            endpoint_key, org_id, app_name, function_name, method, image, image_recipe,
            volumes, gpu, gpu_spec, timeout, keep_warm, auth, is_asgi, invocation_meta_json, secrets_json, payload_b64, registered_at, total_invocations
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (endpoint_key) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            app_name = EXCLUDED.app_name,
            function_name = EXCLUDED.function_name,
            method = EXCLUDED.method,
            image = EXCLUDED.image,
            image_recipe = EXCLUDED.image_recipe,
            volumes = EXCLUDED.volumes,
            gpu = EXCLUDED.gpu,
            gpu_spec = EXCLUDED.gpu_spec,
            timeout = EXCLUDED.timeout,
            keep_warm = EXCLUDED.keep_warm,
            auth = EXCLUDED.auth,
            is_asgi = EXCLUDED.is_asgi,
            invocation_meta_json = EXCLUDED.invocation_meta_json,
            secrets_json = EXCLUDED.secrets_json,
            payload_b64 = EXCLUDED.payload_b64,
            registered_at = EXCLUDED.registered_at,
            total_invocations = EXCLUDED.total_invocations
        """, (
            f"{org}/{ep['app_name']}/{ep['function_name']}",
            org,
            ep["app_name"], ep["function_name"],
            ep["method"], ep["image"], json.dumps(ep.get("image_recipe")),
            json.dumps(ep.get("volumes")), 1 if ep.get("gpu") else 0,
            ep.get("gpu") if isinstance(ep.get("gpu"), str) else None, ep.get("timeout", 300),
            ep.get("keep_warm", 0), 1 if ep.get("auth") else 0, 1 if ep.get("is_asgi") else 0,
            json.dumps(ep.get("invocation_meta") or {}),
            encrypt_secret_payload({"secrets": ep.get("secrets") or []}),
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
            secrets_val = []
            if "secrets_json" in keys and r["secrets_json"]:
                try:
                    secrets_val = list(decrypt_secret_payload(r["secrets_json"]).get("secrets") or [])
                except Exception:
                    log.warning("Could not decrypt secrets of web endpoint %s/%s", r["app_name"], r["function_name"], exc_info=True)
            eps.append({
                "org_id": (r["org_id"] if "org_id" in keys and r["org_id"] else "default-org"),
                "app_name": r["app_name"],
                "function_name": r["function_name"],
                "method": r["method"],
                "image": r["image"],
                "image_recipe": json.loads(r["image_recipe"]) if r["image_recipe"] else None,
                "volumes": json.loads(r["volumes"]) if r["volumes"] else {},
                "gpu": (r["gpu_spec"] if "gpu_spec" in keys and r["gpu_spec"] else bool(r["gpu"])),
                "timeout": r["timeout"],
                "keep_warm": r["keep_warm"] if "keep_warm" in keys else 0,
                "auth": bool(r["auth"]) if "auth" in keys else False,
                "is_asgi": bool(r["is_asgi"]) if "is_asgi" in keys else False,
                "invocation_meta": meta_val,
                "secrets": secrets_val,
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

    # Control-plane-owned provider resources
    @staticmethod
    def save_provider_resource(provider: str, resource_id: str, org_id: str, metadata: dict) -> None:
        with db_transaction() as (_, cursor):
            cursor.execute("""
                INSERT INTO provider_resources (provider, resource_id, org_id, metadata_json)
                VALUES (?, ?, ?, ?)
                ON CONFLICT (provider, resource_id) DO UPDATE SET metadata_json = EXCLUDED.metadata_json
                WHERE provider_resources.org_id = EXCLUDED.org_id
            """, (provider, resource_id, org_id, json.dumps(metadata)))
            if cursor.rowcount != 1:
                raise PermissionError("Provider resource already belongs to another organization")

    @staticmethod
    def get_provider_resource(provider: str, resource_id: str, org_id: str) -> Optional[dict]:
        with closing(get_db()) as conn:
            row = conn.execute("""
                SELECT metadata_json FROM provider_resources
                WHERE provider = ? AND resource_id = ? AND org_id = ?
            """, (provider, resource_id, org_id)).fetchone()
            return json.loads(row["metadata_json"]) if row else None

    # KV Store (fereld.Dict)
    @staticmethod
    def kv_set(dict_name: str, key: str, value: Any, org_id: str = "default-org"):
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("""
        INSERT INTO kv_stores (org_id, dict_name, key_name, value_json, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (org_id, dict_name, key_name) DO UPDATE SET
            value_json = EXCLUDED.value_json,
            updated_at = EXCLUDED.updated_at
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

    # Queues (fereld.Queue)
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
        org = job.get("org_id") or "default-org"
        cursor.execute("""
        INSERT INTO cron_jobs (
            job_key, org_id, app_name, function_name, schedule_type, schedule_expr,
            image, image_recipe, volumes, gpu, gpu_spec, timeout, payload_b64,
            last_run_at, next_run_at, total_runs, is_active
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (job_key) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            app_name = EXCLUDED.app_name,
            function_name = EXCLUDED.function_name,
            schedule_type = EXCLUDED.schedule_type,
            schedule_expr = EXCLUDED.schedule_expr,
            image = EXCLUDED.image,
            image_recipe = EXCLUDED.image_recipe,
            volumes = EXCLUDED.volumes,
            gpu = EXCLUDED.gpu,
            gpu_spec = EXCLUDED.gpu_spec,
            timeout = EXCLUDED.timeout,
            payload_b64 = EXCLUDED.payload_b64,
            last_run_at = EXCLUDED.last_run_at,
            next_run_at = EXCLUDED.next_run_at,
            total_runs = EXCLUDED.total_runs,
            is_active = EXCLUDED.is_active
        """, (
            f"{org}/{job['app_name']}/{job['function_name']}", org,
            job["app_name"], job["function_name"],
            job["schedule_type"], job["schedule_expr"], job["image"], json.dumps(job.get("image_recipe")),
            json.dumps(job.get("volumes")), 1 if job.get("gpu") else 0,
            str(job["gpu"]) if isinstance(job.get("gpu"), (str, int)) and not isinstance(job.get("gpu"), bool) else None,
            job.get("timeout", 300),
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
                "volumes": (json.loads(r["volumes"]) if r["volumes"] else None) or {},
                "gpu": (r["gpu_spec"] if "gpu_spec" in keys and r["gpu_spec"] else bool(r["gpu"])),
                "timeout": r["timeout"] if r["timeout"] is not None else 300,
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
        if not r and "/" in job_key:
            parts = job_key.split("/", 2)
            if len(parts) == 2:
                cursor.execute("SELECT * FROM cron_jobs WHERE app_name = ? AND function_name = ? LIMIT 1", (parts[0], parts[1]))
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
    def update_cron_run(job_key: str, last_run: float, next_run: float, expected_next_run: Optional[float] = None) -> bool:
        """Records a cron run. With expected_next_run it is a compare-and-set claim: only the
        caller that still sees the due time it read wins, so a stale scheduler leader (or a
        second control plane) cannot fire the same scheduled run twice."""
        conn = get_db()
        cursor = conn.cursor()
        if expected_next_run is None:
            cursor.execute("""
            UPDATE cron_jobs SET last_run_at = ?, next_run_at = ?, total_runs = total_runs + 1
            WHERE job_key = ?
            """, (last_run, next_run, job_key))
        else:
            cursor.execute("""
            UPDATE cron_jobs SET last_run_at = ?, next_run_at = ?, total_runs = total_runs + 1
            WHERE job_key = ? AND next_run_at = ?
            """, (last_run, next_run, job_key, expected_next_run))
        claimed = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return claimed

    @staticmethod
    def delete_cron_job(job_key: str) -> bool:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("DELETE FROM cron_jobs WHERE job_key = ?", (job_key,))
        changed = cursor.rowcount > 0
        conn.commit()
        conn.close()
        return changed

    # Secrets Management (fereld.Secret)
    @staticmethod
    def save_secret(name: str, env_vars: Dict[str, str], org_id: str = "default-org"):
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        org = org_id or "default-org"
        encrypted_blob = encrypt_secret_payload(env_vars)
        cursor.execute("""
        INSERT INTO secrets (org_id, secret_name, env_vars_json, created_at, updated_at)
        VALUES (?, ?, ?, ?, ?)
        ON CONFLICT (org_id, secret_name) DO UPDATE SET
            env_vars_json = EXCLUDED.env_vars_json,
            updated_at = EXCLUDED.updated_at
        """, (org, name, encrypted_blob, now, now))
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
            return decrypt_secret_payload(row["env_vars_json"])
        return None

    @staticmethod
    def list_secrets(org_id: Optional[str] = "default-org") -> List[dict]:
        with closing(get_db()) as conn:
            cursor = conn.cursor()
            query = "SELECT org_id, secret_name, env_vars_json, created_at, updated_at FROM secrets"
            if org_id is not None:
                query += " WHERE org_id = ?"
            cursor.execute(query + " ORDER BY secret_name ASC", (org_id,) if org_id is not None else ())
            rows = cursor.fetchall()
        res = []
        for r in rows:
            env_vars = decrypt_secret_payload(r["env_vars_json"])
            res.append({
                "org_id": r["org_id"],
                "secret_name": r["secret_name"],
                "keys": list(env_vars.keys()),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"]
            })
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
        org = org_id or "default-org"
        with db_transaction(immediate=True) as (conn, cursor):
            cursor.execute(
                "INSERT INTO volumes (volume_name, org_id, created_at) VALUES (?, ?, ?) ON CONFLICT (volume_name) DO NOTHING",
                (volume_name, org, time.time()),
            )
            cursor.execute("SELECT org_id FROM volumes WHERE volume_name = ?", (volume_name,))
            row = cursor.fetchone()
            return (row["org_id"] if row else org) or "default-org"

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
        ON CONFLICT (model_id) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            app_name = EXCLUDED.app_name,
            function_name = EXCLUDED.function_name,
            engine = EXCLUDED.engine,
            context_length = EXCLUDED.context_length,
            created_at = EXCLUDED.created_at,
            payload_b64 = EXCLUDED.payload_b64,
            image = EXCLUDED.image,
            image_recipe = EXCLUDED.image_recipe,
            gpu = EXCLUDED.gpu,
            keep_warm = EXCLUDED.keep_warm,
            timeout = EXCLUDED.timeout,
            invocation_meta_json = EXCLUDED.invocation_meta_json
        """, (
            model_id, org_id or "default-org", app_name, function_name, engine, context_length, now,
            payload_b64 or "", image or "python:3.10-slim",
            json.dumps(image_recipe) if image_recipe else None,
            gpu_str, int(keep_warm or 0), int(timeout or 300),
            json.dumps(invocation_meta or {}),
        ))
        conn.commit()
        conn.close()

    @classmethod
    def _hydrate_llm_row(cls, row) -> dict:
        d = dict(row)
        d["org_id"] = d.get("org_id") or "default-org"
        d["gpu"] = cls._decode_gpu_val(d.get("gpu"))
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

    @classmethod
    def list_registered_llms(cls, org_id: Optional[str] = None) -> List[dict]:
        conn = get_db()
        cursor = conn.cursor()
        if org_id:
            cursor.execute("SELECT * FROM registered_llms WHERE org_id = ? ORDER BY created_at DESC", (org_id,))
        else:
            cursor.execute("SELECT * FROM registered_llms ORDER BY created_at DESC")
        rows = [cls._hydrate_llm_row(r) for r in cursor.fetchall()]
        conn.close()
        return rows

    @classmethod
    def get_registered_llm(cls, model_id: str) -> Optional[dict]:
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM registered_llms WHERE model_id = ?", (model_id,))
        row = cursor.fetchone()
        conn.close()
        return cls._hydrate_llm_row(row) if row else None

    @staticmethod
    def save_lora_adapter(adapter_id: str, base_model: str, app_name: str, adapter_path: str = "", config_json: str = "{}", payload_b64: str = "", org_id: str = "default-org") -> dict:
        conn = get_db()
        cursor = conn.cursor()
        now = time.time()
        org = org_id or "default-org"
        cursor.execute("""
        INSERT INTO lora_adapters (adapter_id, org_id, base_model, app_name, adapter_path, config_json, created_at, payload_b64)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ON CONFLICT (adapter_id) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            base_model = EXCLUDED.base_model,
            app_name = EXCLUDED.app_name,
            adapter_path = EXCLUDED.adapter_path,
            config_json = EXCLUDED.config_json,
            created_at = EXCLUDED.created_at,
            payload_b64 = EXCLUDED.payload_b64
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
        ON CONFLICT (domain) DO UPDATE SET
            org_id = EXCLUDED.org_id,
            app_name = EXCLUDED.app_name,
            endpoint_name = EXCLUDED.endpoint_name,
            ssl_status = EXCLUDED.ssl_status,
            cert_expires_at = EXCLUDED.cert_expires_at,
            created_at = EXCLUDED.created_at,
            cert_path = EXCLUDED.cert_path,
            key_path = EXCLUDED.key_path,
            cert_fingerprint = EXCLUDED.cert_fingerprint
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
            """
            INSERT INTO acme_challenges (token, domain, key_authorization, created_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT (token) DO UPDATE SET
                domain = EXCLUDED.domain,
                key_authorization = EXCLUDED.key_authorization,
                created_at = EXCLUDED.created_at
            """,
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
