"""Databases and other services started from templates."""

from __future__ import annotations

import json
import os
import secrets
import shutil
import subprocess
import time
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from .db_backend import db_transaction, get_db
from .security import encrypt_secret_payload

SERVICE_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "postgres": {"image": "postgres:17-alpine", "port": 5432, "scheme": "postgresql", "category": "database", "description": "Managed PostgreSQL 17 relational database"},
    "redis": {"image": "redis:7-alpine", "port": 6379, "scheme": "redis", "category": "database", "description": "Managed Redis 7 in-memory cache and broker"},
    "mysql": {"image": "mysql:8.4", "port": 3306, "scheme": "mysql", "category": "database", "description": "Managed MySQL 8.4 relational database"},
    "mongodb": {"image": "mongo:8.0", "port": 27017, "scheme": "mongodb", "category": "database", "description": "Managed MongoDB 8.0 document database"},
    "qdrant": {"image": "qdrant/qdrant:v1.12.6", "port": 6333, "scheme": "http", "category": "vector-db", "description": "Qdrant vector search database for RAG"},
    "minio": {"image": "minio/minio:RELEASE.2025-01-20T14-49-07Z", "port": 9000, "scheme": "http", "category": "storage", "description": "S3-compatible object storage"},
    "ollama": {"image": "ollama/ollama:0.5.7", "port": 11434, "scheme": "http", "category": "inference", "description": "Private local LLM serving with Ollama"},
    "open-webui": {"image": "ghcr.io/open-webui/open-webui:v0.5.10", "port": 8080, "scheme": "http", "category": "ai-ui", "description": "Self-hosted AI chat interface"},
    "vllm": {"image": "vllm/vllm-openai:v0.7.2", "port": 8000, "scheme": "http", "category": "inference", "description": "High-throughput OpenAI-compatible vLLM server"},
    "comfyui": {"image": "yanwk/comfyui-boot:cu124-slim", "port": 8188, "scheme": "http", "category": "media", "description": "Node-based image generation workflows"},
    "n8n": {"image": "n8nio/n8n:1.76.1", "port": 5678, "scheme": "http", "category": "automation", "description": "AI workflow and webhook automation"},
    "dify": {"image": "langgenius/dify-web:0.15.3", "port": 3000, "scheme": "http", "category": "agent-builder", "description": "LLM application and RAG workflow builder"},
    "flowise": {"image": "flowiseai/flowise:2.2.3", "port": 3000, "scheme": "http", "category": "agent-builder", "description": "Visual AI agent flow builder"},
    "langfuse": {"image": "langfuse/langfuse:2.95.2", "port": 3000, "scheme": "http", "category": "observability", "description": "LLM tracing, evaluation, and prompt analytics"},
    "pgvector": {"image": "pgvector/pgvector:pg17", "port": 5432, "scheme": "postgresql", "category": "vector-db", "description": "PostgreSQL 17 with pgvector extension"},
    "sglang": {"image": "lmsysorg/sglang:v0.4.3.post2-cu124", "port": 30000, "scheme": "http", "category": "inference", "description": "High-throughput SGLang inference server"},
    "mariadb": {"image": "mariadb:11.4", "port": 3306, "scheme": "mysql", "category": "database", "description": "Managed MariaDB 11.4 relational database"},
    "valkey": {"image": "valkey/valkey:8.0-alpine", "port": 6379, "scheme": "redis", "category": "database", "description": "Managed Valkey 8 in-memory store"},
    "fastapi": {"image": "tiangolo/uvicorn-gunicorn-fastapi:python3.11", "port": 80, "scheme": "http", "category": "app", "description": "Python FastAPI web backend starter"},
    "nextjs": {"image": "node:22-alpine", "port": 3000, "scheme": "http", "category": "app", "description": "Next.js full-stack AI frontend starter"},
}


class ManagedServices:
    # In-container readiness probes: a real login with the container's own credentials (never on the host argv).
    _READY_PROBES: Dict[str, Tuple[str, str]] = {
        "postgres": ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select 1"', "1"),
        "pgvector": ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select 1"', "1"),
        "mysql": ('MYSQL_PWD="$MYSQL_PASSWORD" mysql -h127.0.0.1 -u"$MYSQL_USER" -N -e "select 1" "$MYSQL_DATABASE"', "1"),
        "mariadb": ('MYSQL_PWD="$MARIADB_PASSWORD" mariadb -h127.0.0.1 -u"$MARIADB_USER" -N -e "select 1" "$MARIADB_DATABASE"', "1"),
        "mongodb": ("mongosh --quiet --eval 'db.getSiblingDB(\"admin\")"
                    ".auth(process.env.MONGO_INITDB_ROOT_USERNAME, process.env.MONGO_INITDB_ROOT_PASSWORD).ok'", "1"),
        "redis": ("redis-cli -h 127.0.0.1 ping", "PONG"),
        "valkey": ("valkey-cli -h 127.0.0.1 ping", "PONG"),
    }

    @staticmethod
    def _password_from_env(server: str) -> List[str]:
        """Starts Redis or Valkey with the password read as config on stdin, because arguments are visible in `ps`."""
        return ["sh", "-c", f'exec docker-entrypoint.sh {server} - <<EOF\nrequirepass $REDISCLI_AUTH\nEOF\n']

    @classmethod
    def _managed_service_ready(cls, container: str, svc_type: str, host_port: Optional[int], timeout: Optional[float] = None) -> bool:
        """Running + Docker health (if any) + a protocol-level ping; a TCP connect alone is not enough
        because Docker's port proxy accepts connections before (and after) the database listens."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return False
        timeout = float(timeout if timeout is not None else os.getenv("FERELD_MANAGED_READY_TIMEOUT", "180"))
        deadline = time.time() + timeout
        probe = cls._READY_PROBES.get(svc_type)
        while time.time() < deadline:
            st = subprocess.run(
                [docker_bin, "inspect", "--format", "{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}", container],
                capture_output=True, text=True, check=False, timeout=10,
            )
            out = (st.stdout or "").strip().split()
            if st.returncode != 0 or not out or out[0] != "true":
                return False  # exited / crashed / removed
            health = out[1] if len(out) > 1 else ""
            if health == "unhealthy":
                return False
            if health == "healthy" and not probe:
                return True
            if probe and health in ("", "healthy"):
                try:
                    res = subprocess.run([docker_bin, "exec", container, "sh", "-c", probe[0]],
                                         capture_output=True, text=True, check=False, timeout=20)
                    lines = (res.stdout or "").strip().splitlines()
                    if res.returncode == 0 and lines and lines[-1].strip() == probe[1]:
                        return True
                except subprocess.TimeoutExpired:
                    pass
            elif not probe and not health:
                return cls._verify_container_health(host_port, healthcheck_path="", timeout=max(1.0, deadline - time.time()))
            time.sleep(1.0)
        return False

    @staticmethod
    def manifest_service_ids(org_id: str) -> Dict[str, Tuple[str, str]]:
        """service_id -> (stack, service name) for every managed service recorded by a manifest stack of the org."""
        conn = get_db()
        try:
            rows = conn.execute("SELECT name, services_json FROM manifest_deployments WHERE org_id = ?", (org_id,)).fetchall()
        finally:
            conn.close()
        out: Dict[str, Tuple[str, str]] = {}
        for row in rows:
            try:
                services = json.loads(dict(row).get("services_json") or "{}")
            except ValueError:
                continue
            for sname, rec in services.items():
                if isinstance(rec, dict) and rec.get("service_id"):
                    out[str(rec["service_id"])] = (dict(row)["name"], sname)
        return out

    @classmethod
    def find_standalone_service(cls, org_id: str, name: str) -> Optional[Dict[str, Any]]:
        """The org's live standalone (non-manifest) managed service called `name`, if any."""
        conn = get_db()
        try:
            rows = conn.execute(
                "SELECT service_id, status FROM managed_services WHERE org_id = ? AND name = ? AND status NOT IN ('REMOVED', 'FAILED')",
                (org_id, name),
            ).fetchall()
        finally:
            conn.close()
        stack_ids = cls.manifest_service_ids(org_id) if rows else {}
        for row in rows:
            if dict(row)["service_id"] not in stack_ids:
                return dict(row)
        return None

    @classmethod
    def provision_managed_service(
        cls,
        org_id: str,
        project_id: str,
        env_id: str,
        template_type: str,
        name: str,
        launch_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        network: Optional[Dict[str, Any]] = None,
        standalone: bool = False,
    ) -> Dict[str, Any]:
        """Provisions a template service. `network` ({name, aliases}) attaches it to a user-defined Docker network
        (a manifest stack's). A `standalone` service (POST /v1/hosting/services) joins the org network instead, with
        its name and `<name>.<org>.internal` as aliases; its name must be unique among the org's standalone services."""
        tpl = SERVICE_TEMPLATES.get(template_type.lower())
        if not tpl:
            raise ValueError(f"Unsupported service template '{template_type}'; supported: {list(SERVICE_TEMPLATES.keys())}")
        sid = f"svc_{uuid.uuid4().hex[:10]}"
        pwd = secrets.token_urlsafe(16)
        internal_host = f"{name}.{org_id}.internal"
        if standalone:
            clash = cls.find_standalone_service(org_id, name)
            if clash:
                raise ValueError(f"A standalone managed service named '{name}' already exists in this organization "
                                 f"({clash['service_id']}); service names are their hostnames on the org network")
            network = cls.org_network(org_id, [name, internal_host])
        svc_type = template_type.lower()
        if tpl["scheme"] == "redis":
            # requirepass sets the password of Redis/Valkey's `default` user; the path is a DB index.
            uri = f"redis://default:{pwd}@{internal_host}:{tpl['port']}/0"
        else:
            uri = f"{tpl['scheme']}://fereld:{pwd}@{internal_host}:{tpl['port']}/{name}"
            if svc_type == "mongodb":
                uri += "?authSource=admin"  # the fereld user is created in the admin database
        enc_uri = encrypt_secret_payload({"uri": uri, "password": pwd})
        now = time.time()

        runtime_mode = os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower()
        error: Optional[str] = None
        svc_env: Dict[str, str] = {}
        svc_cmd: Optional[List[str]] = None
        vol_target = "/data"
        if svc_type in ("postgres", "pgvector"):
            svc_env = {"POSTGRES_USER": "fereld", "POSTGRES_PASSWORD": pwd, "POSTGRES_DB": name}
            vol_target = "/var/lib/postgresql/data"
        elif svc_type == "mysql":
            svc_env = {"MYSQL_ROOT_PASSWORD": pwd, "MYSQL_DATABASE": name, "MYSQL_USER": "fereld", "MYSQL_PASSWORD": pwd}
            vol_target = "/var/lib/mysql"
        elif svc_type == "mariadb":
            svc_env = {"MARIADB_ROOT_PASSWORD": pwd, "MARIADB_DATABASE": name, "MARIADB_USER": "fereld", "MARIADB_PASSWORD": pwd}
            vol_target = "/var/lib/mysql"
        elif svc_type == "mongodb":
            svc_env = {"MONGO_INITDB_ROOT_USERNAME": "fereld", "MONGO_INITDB_ROOT_PASSWORD": pwd}
            vol_target = "/data/db"
        elif svc_type == "minio":
            svc_env = {"MINIO_ROOT_USER": "fereld", "MINIO_ROOT_PASSWORD": pwd}
            svc_cmd = ["server", "/data"]
        elif svc_type == "redis":
            svc_cmd = cls._password_from_env("redis-server")
            svc_env = {"REDISCLI_AUTH": pwd}  # also lets the in-container readiness probe authenticate
        elif svc_type == "valkey":
            svc_cmd = cls._password_from_env("valkey-server")
            svc_env = {"REDISCLI_AUTH": pwd, "VALKEYCLI_AUTH": pwd}

        if launch_runner is not None:
            ok = bool(launch_runner({"service_id": sid, "image": tpl["image"], "port": tpl["port"], "name": name, "env": svc_env}))
            status = "RUNNING" if ok else "FAILED"
        elif runtime_mode == "docker":
            cls.ensure_image(tpl["image"])
            run_res = cls._run_docker_container(
                f"fereld-svc-{sid}",
                tpl["image"],
                int(tpl["port"]),
                env_vars=svc_env,
                volume_mount=f"fereld-svc-{sid}-data:{vol_target}",
                command_args=svc_cmd,
                run_options={"network": network} if network else None,
            )
            ok = bool(run_res.get("ok")) and cls._managed_service_ready(f"fereld-svc-{sid}", svc_type, run_res.get("host_port"))
            status = "RUNNING" if ok else "FAILED"
            if not ok:
                error = (f"container fereld-svc-{sid} did not become ready (exited, unhealthy or failed its {svc_type} "
                         f"login check); see `docker logs fereld-svc-{sid}`") if run_res.get("ok") else "docker run failed"
        else:
            status = "PENDING_PROVISION"

        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO managed_services (
                    service_id, org_id, project_id, env_id, template_type, name, image,
                    status, connection_uri_enc, port, internal_host, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (sid, org_id, project_id, env_id, template_type.lower(), name, tpl["image"], status, enc_uri, tpl["port"], internal_host, now),
            )
        return {
            "service_id": sid,
            "org_id": org_id,
            "template_type": template_type.lower(),
            "name": name,
            "image": tpl["image"],
            "port": tpl["port"],
            "internal_host": internal_host,
            "status": status,
            **({"error": error} if error else {}),
        }
