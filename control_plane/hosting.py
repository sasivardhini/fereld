"""
Application hosting.

Provides:
- Projects, Environments, and Encrypted Environment Variables
- Hosted Applications (Dockerfile, Compose, Buildpacks, Static)
- Signed, replay-resistant GitHub webhooks + PR Preview Environments
- Immutable image-digest deployments, health-aware rollout, and exact rollback
- Managed Database & Marketplace Service Templates (PostgreSQL, Redis, MySQL, MongoDB, Qdrant, MinIO)
- Persistent Application Volumes
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import socket
import subprocess
import tempfile
import threading
import time
import urllib.request
import uuid
from typing import Any, Callable, Dict, List, Optional, Tuple

from .db_backend import db_transaction, get_db
from .security import decrypt_secret_payload, encrypt_secret_payload

log = logging.getLogger("fereld.hosting")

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


class HostingPlatform:
    """Persistent application, deployment, service template, and webhook manager."""

    _app_locks_guard = threading.Lock()
    _app_locks: Dict[str, threading.Lock] = {}
    _gateway_lock = threading.Lock()
    _shutdown_event = threading.Event()

    @classmethod
    def _get_app_lock(cls, app_id: str) -> threading.Lock:
        with cls._app_locks_guard:
            if app_id not in cls._app_locks:
                cls._app_locks[app_id] = threading.Lock()
            return cls._app_locks[app_id]

    @staticmethod
    def create_project(org_id: str, name: str, description: str = "") -> Dict[str, Any]:
        pid = f"prj_{uuid.uuid4().hex[:10]}"
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "INSERT INTO projects (project_id, org_id, name, description, created_at) VALUES (?, ?, ?, ?, ?)",
                (pid, org_id or "default-org", name, description, now),
            )
            env_id = f"env_{uuid.uuid4().hex[:10]}"
            cur.execute(
                "INSERT INTO environments (env_id, project_id, org_id, name, variables_enc, created_at) VALUES (?, ?, ?, 'production', ?, ?)",
                (env_id, pid, org_id or "default-org", encrypt_secret_payload({}), now),
            )
        return {"project_id": pid, "org_id": org_id or "default-org", "name": name, "default_env_id": env_id, "created_at": now}

    @staticmethod
    def create_environment(org_id: str, project_id: str, name: str, variables: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        eid = f"env_{uuid.uuid4().hex[:10]}"
        now = time.time()
        enc = encrypt_secret_payload(variables or {})
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "INSERT INTO environments (env_id, project_id, org_id, name, variables_enc, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (eid, project_id, org_id or "default-org", name, enc, now),
            )
        return {"env_id": eid, "project_id": project_id, "org_id": org_id or "default-org", "name": name, "created_at": now}

    @staticmethod
    def get_environment_variables(env_id: str, org_id: str) -> Dict[str, str]:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT variables_enc FROM environments WHERE env_id = ? AND org_id = ?", (env_id, org_id))
            row = cur.fetchone()
            if not row or not row["variables_enc"]:
                return {}
            return decrypt_secret_payload(row["variables_enc"])
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def _domain_belongs_to_another_org(cur, domain: str, org_id: str) -> bool:
        # Apps without a custom domain are served at <app>.<org>.fereld.local.
        parts = domain.split(".")
        if domain.endswith(".fereld.local") and len(parts) > 3 and parts[-3] != org_id.lower():
            return True
        for sql in (
            "SELECT 1 FROM custom_domains WHERE LOWER(domain) = ? AND COALESCE(org_id, 'default-org') != ?",
            "SELECT 1 FROM hosted_apps WHERE LOWER(custom_domain) = ? AND org_id != ?",
        ):
            cur.execute(sql, (domain, org_id))
            if cur.fetchone():
                return True
        return False

    @staticmethod
    def create_app(
        org_id: str,
        project_id: str,
        env_id: str,
        name: str,
        git_url: str = "",
        git_branch: str = "main",
        build_type: str = "dockerfile",
        port: int = 8080,
        healthcheck_path: str = "/health",
        custom_domain: Optional[str] = None,
    ) -> Dict[str, Any]:
        from .networking import validate_route

        aid = f"app_{uuid.uuid4().hex[:10]}"
        now = time.time()
        org = org_id or "default-org"
        validate_route(custom_domain or "unset", healthcheck_path or "/health")
        if custom_domain:
            custom_domain = custom_domain.lower()
        with db_transaction(immediate=True) as (conn, cur):
            if custom_domain and HostingPlatform._domain_belongs_to_another_org(cur, custom_domain, org):
                raise ValueError(f"Domain '{custom_domain}' is already in use")
            cur.execute(
                """
                INSERT INTO hosted_apps (
                    app_id, org_id, project_id, env_id, name, git_url, git_branch,
                    build_type, port, custom_domain, status, healthcheck_path, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'CREATED', ?, ?, ?)
                """,
                (aid, org_id or "default-org", project_id, env_id, name, git_url, git_branch, build_type, port, custom_domain, healthcheck_path, now, now),
            )
            cur.execute("SELECT * FROM hosted_apps WHERE app_id = ?", (aid,))
            return dict(cur.fetchone())

    @staticmethod
    def resolve_oci_image_digest(image_tag: str, _pull_attempted: bool = False) -> str:
        """Resolves a real OCI image digest from local Docker/OCI runtime; fails closed if unavailable."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise ValueError(f"Cannot resolve real OCI digest for '{image_tag}': docker binary unavailable and image_digest not provided")
        res = subprocess.run(
            [docker_bin, "image", "inspect", "--format={{index .RepoDigests 0}}", image_tag],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        raw = (res.stdout or "").strip()
        if res.returncode == 0 and "@" in raw:
            return raw.split("@", 1)[1].strip()
        res_id = subprocess.run(
            [docker_bin, "image", "inspect", "--format={{.Id}}", image_tag],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        raw_id = (res_id.stdout or "").strip()
        if res_id.returncode == 0 and raw_id.startswith("sha256:"):
            return raw_id
        if os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() == "docker" and not _pull_attempted:
            HostingPlatform.ensure_image(image_tag)  # not local: pull it (raises a clear error if the pull fails)
            return HostingPlatform.resolve_oci_image_digest(image_tag, _pull_attempted=True)
        raise ValueError(f"Cannot resolve real OCI digest for '{image_tag}': {res_id.stderr.strip() or 'image not found'}")

    @staticmethod
    def ensure_image(image: str, timeout: float = 900.0) -> None:
        """Pulls `image` unless it is already present locally. Raises RuntimeError when the pull fails."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError(f"Cannot pull image '{image}': docker binary unavailable")
        if subprocess.run([docker_bin, "image", "inspect", image], capture_output=True, text=True, check=False, timeout=15).returncode == 0:
            return
        try:
            pull = subprocess.run([docker_bin, "pull", image], capture_output=True, text=True, check=False, timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError(f"Pulling image '{image}' timed out after {int(timeout)}s") from exc
        if pull.returncode != 0:
            detail = (pull.stderr or pull.stdout or "").strip().splitlines()
            raise RuntimeError(f"Image '{image}' is not available locally and could not be pulled: {detail[-1] if detail else 'docker pull failed'}")

    @staticmethod
    def ensure_network(name: str, labels: Optional[Dict[str, str]] = None) -> None:
        """Creates a user-defined bridge network unless it exists (safe under concurrent creators)."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError(f"Cannot create network '{name}': docker binary unavailable")
        if subprocess.run([docker_bin, "network", "inspect", name], capture_output=True, text=True, check=False, timeout=10).returncode == 0:
            return
        cmd = [docker_bin, "network", "create", "--driver", "bridge"]
        for key, value in sorted((labels or {}).items()):
            cmd.extend(["--label", f"{key}={value}"])
        res = subprocess.run([*cmd, name], capture_output=True, text=True, check=False, timeout=20)
        if res.returncode != 0 and "already exists" not in (res.stderr or ""):
            raise RuntimeError(f"Could not create Docker network '{name}': {(res.stderr or '').strip()}")

    @staticmethod
    def connect_network(container: str, network: str, aliases: List[str]) -> None:
        """Attaches a running container to `network` with `aliases` (no restart). Idempotent."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError("docker binary unavailable")
        cmd = [docker_bin, "network", "connect"]
        for alias in aliases:
            cmd.extend(["--alias", alias])
        res = subprocess.run([*cmd, network, container], capture_output=True, text=True, check=False, timeout=20)
        if res.returncode != 0 and "already exists" not in (res.stderr or ""):
            raise RuntimeError(f"Could not attach {container} to network '{network}': {(res.stderr or '').strip()}")

    @staticmethod
    def remove_network_if_empty(name: str) -> bool:
        """Removes `name` only when no container is attached to it. Returns True when it is gone."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return False
        res = subprocess.run([docker_bin, "network", "inspect", "--format", "{{len .Containers}}", name],
                             capture_output=True, text=True, check=False, timeout=10)
        if res.returncode != 0:
            return "not found" in (res.stderr or "").lower()
        if (res.stdout or "").strip() != "0":
            return False
        return subprocess.run([docker_bin, "network", "rm", name], capture_output=True, check=False, timeout=20).returncode == 0

    @staticmethod
    def org_network_name(org_id: str) -> str:
        """Org-scoped Docker network for standalone managed services (POST /v1/hosting/services).

        Every hosted app container of the org joins it, so standalone services are reachable by name.
        The digest input differs from a stack network's, so no stack name can collide with it."""
        digest = hashlib.sha256(f"{org_id}\0\0org-services".encode("utf-8")).hexdigest()[:10]
        return f"fereld-net-{digest}-org"

    @classmethod
    def org_network(cls, org_id: str, aliases: Optional[List[str]] = None) -> Dict[str, Any]:
        return {"name": cls.org_network_name(org_id), "aliases": list(aliases or []),
                "labels": {"fereld.org": org_id, "fereld.scope": "org"}}

    @classmethod
    def _with_org_network(cls, org_id: str, run_options: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """App containers join the org network: as their only network, or next to their stack network."""
        opts = dict(run_options or {})
        org_net = cls.org_network(org_id)
        primary = opts.get("network")
        if not primary:
            opts["network"] = org_net
        elif primary.get("name") != org_net["name"]:
            extras = [n for n in opts.get("extra_networks") or [] if n.get("name") != org_net["name"]]
            opts["extra_networks"] = [*extras, org_net]
        return opts

    # In-container readiness probes: a real login with the container's own credentials (never on the host argv).
    _READY_PROBES: Dict[str, Tuple[str, str]] = {
        "postgres": ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select 1"', "1"),
        "pgvector": ('PGPASSWORD="$POSTGRES_PASSWORD" psql -h 127.0.0.1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -tAc "select 1"', "1"),
        "mysql": ('MYSQL_PWD="$MYSQL_PASSWORD" mysql -h127.0.0.1 -u"$MYSQL_USER" -N -e "select 1" "$MYSQL_DATABASE"', "1"),
        "mariadb": ('MYSQL_PWD="$MARIADB_PASSWORD" mariadb -h127.0.0.1 -u"$MARIADB_USER" -N -e "select 1" "$MARIADB_DATABASE"', "1"),
        "mongodb": ('mongosh --quiet -u "$MONGO_INITDB_ROOT_USERNAME" -p "$MONGO_INITDB_ROOT_PASSWORD" '
                    '--authenticationDatabase admin --eval "db.runCommand({ping:1}).ok"', "1"),
        "redis": ("redis-cli -h 127.0.0.1 ping", "PONG"),
        "valkey": ("valkey-cli -h 127.0.0.1 ping", "PONG"),
    }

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
    def _env_args(env: Dict[str, str]) -> tuple[List[str], Dict[str, str]]:
        """Passes values through the Docker CLI's environment, because its arguments are visible in `ps`."""
        args: List[str] = []
        cli_env = dict(os.environ)
        for key, value in env.items():
            # A name the CLI itself reads cannot be borrowed without changing how the CLI behaves.
            if key in os.environ or key.startswith(("DOCKER_", "LD_", "DYLD_")) or key.lower().endswith("_proxy"):
                args.extend(["-e", f"{key}={value}"])
            else:
                args.extend(["-e", key])
                cli_env[key] = str(value)
        return args, cli_env

    @staticmethod
    def _run_docker_container(
        container_name: str,
        image_ref: str,
        port: int,
        env_vars: Optional[Dict[str, str]] = None,
        volume_mount: Optional[str] = None,
        command_args: Optional[List[str]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return {"ok": False, "host_port": None}
        network = (run_options or {}).get("network")
        if network:
            HostingPlatform.ensure_network(network["name"], network.get("labels"))
        extra_networks = list((run_options or {}).get("extra_networks") or [])
        for extra in extra_networks:
            HostingPlatform.ensure_network(extra["name"], extra.get("labels"))
        # With extra networks: create, attach, then start, so the process never runs without them.
        verb = ["create"] if extra_networks else ["run", "-d"]
        cmd = [docker_bin, *verb, "--name", container_name, "-p", f"127.0.0.1::{port}"]
        if volume_mount:
            cmd.extend(["-v", volume_mount])
        merged_env = dict(env_vars or {})
        merged_env.update((run_options or {}).get("env") or {})
        env_args, cli_env = HostingPlatform._env_args(merged_env)
        cmd.extend(env_args)
        cmd.extend(HostingPlatform._run_option_args(run_options))
        cmd.append(image_ref)
        if run_options and run_options.get("command") is not None:
            cmd.extend(list(run_options["command"]))
        elif command_args:
            cmd.extend(command_args)
        proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=30, env=cli_env)
        if proc.returncode != 0:
            return {"ok": False, "host_port": None}
        if extra_networks:
            try:
                for extra in extra_networks:
                    HostingPlatform.connect_network(container_name, extra["name"], list(extra.get("aliases") or []))
                started = subprocess.run([docker_bin, "start", container_name], capture_output=True, text=True, check=False, timeout=30)
                if started.returncode != 0:
                    raise RuntimeError((started.stderr or "").strip() or "docker start failed")
            except Exception:
                subprocess.run([docker_bin, "rm", "-f", container_name], capture_output=True, check=False, timeout=15)
                return {"ok": False, "host_port": None}
        port_proc = subprocess.run([docker_bin, "port", container_name, str(port)], capture_output=True, text=True, check=False, timeout=10)
        host_port: Optional[int] = None
        if port_proc.returncode == 0:
            last_line = (port_proc.stdout or "").strip().splitlines()[-1] if (port_proc.stdout or "").strip() else ""
            if ":" in last_line:
                try:
                    host_port = int(last_line.rsplit(":", 1)[1].strip())
                except ValueError:
                    host_port = None
        return {"ok": True, "host_port": host_port}

    @staticmethod
    def _run_option_args(run_options: Optional[Dict[str, Any]]) -> List[str]:
        """Translates normalized manifest run options (see control_plane.manifest) into `docker run` flags."""
        if not run_options:
            return []
        args: List[str] = []
        network = run_options.get("network")
        if network:
            args.extend(["--network", str(network["name"])])
            for alias in network.get("aliases") or []:
                args.extend(["--network-alias", str(alias)])
        for vol in run_options.get("volumes") or []:
            spec = f"{vol['source']}:{vol['target']}"
            args.extend(["-v", spec + (":ro" if vol.get("read_only") else "")])
        if run_options.get("entrypoint") is not None:
            args.extend(["--entrypoint", str(run_options["entrypoint"])])
        if run_options.get("working_dir"):
            args.extend(["-w", str(run_options["working_dir"])])
        if run_options.get("user"):
            args.extend(["-u", str(run_options["user"])])
        hc = run_options.get("healthcheck") or {}
        if hc.get("disable"):
            args.append("--no-healthcheck")
        elif hc.get("cmd"):
            args.extend(["--health-cmd", str(hc["cmd"])])
            for key, flag in (("interval", "--health-interval"), ("timeout", "--health-timeout"), ("start_period", "--health-start-period")):
                if hc.get(key):
                    args.extend([flag, str(hc[key])])
            if hc.get("retries") is not None:
                args.extend(["--health-retries", str(int(hc["retries"]))])
        if run_options.get("cpus") is not None:
            args.extend(["--cpus", str(run_options["cpus"])])
        if run_options.get("memory") is not None:
            args.extend(["--memory", str(run_options["memory"])])
        for key, value in sorted((run_options.get("labels") or {}).items()):
            args.extend(["--label", f"{key}={value}"])
        return args

    @staticmethod
    def _wait_docker_health(container_name: str, timeout: float) -> bool:
        """Waits for a container's own Docker HEALTHCHECK to report healthy."""
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return False
        deadline = time.time() + max(5.0, float(timeout))
        while time.time() < deadline:
            res = subprocess.run(
                [docker_bin, "inspect", "--format", "{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}", container_name],
                capture_output=True, text=True, check=False, timeout=10,
            )
            out = (res.stdout or "").strip().split()
            if res.returncode != 0 or not out or out[0] != "true":
                return False
            if len(out) > 1 and out[1] == "healthy":
                return True
            if len(out) > 1 and out[1] == "unhealthy":
                return False
            time.sleep(0.5)
        return False

    @classmethod
    def _launch_and_check(cls, candidate_name: str, image_ref: str, app: Dict[str, Any], env_vars: Dict[str, str],
                          run_options: Optional[Dict[str, Any]], healthcheck_fn: Optional[Callable[[], bool]]) -> Dict[str, Any]:
        run_options = cls._with_org_network(str(app.get("org_id") or "default-org"), run_options)
        run_res = cls._run_docker_container(candidate_name, image_ref, int(app.get("port") or 8080), env_vars, run_options=run_options)
        if not run_res.get("ok"):
            return {**run_res, "healthy": False}
        if healthcheck_fn is not None:
            healthy = bool(healthcheck_fn())
        elif run_options and (run_options.get("healthcheck") or {}).get("cmd"):
            healthy = cls._wait_docker_health(candidate_name, float(run_options.get("health_timeout") or 60.0))
        else:
            healthy = cls._verify_container_health(run_res.get("host_port"), str(app.get("healthcheck_path") or "/health"))
        return {**run_res, "healthy": healthy}

    @staticmethod
    def _verify_container_health(host_port: Optional[int], healthcheck_path: str = "/health", timeout: float = 10.0) -> bool:
        if not host_port:
            return False
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if healthcheck_path:
                    req = urllib.request.Request(f"http://127.0.0.1:{host_port}{healthcheck_path}", method="GET")
                    with urllib.request.urlopen(req, timeout=2.0) as resp:
                        if 200 <= resp.status < 400:
                            return True
                else:
                    with socket.create_connection(("127.0.0.1", host_port), timeout=2.0):
                        return True
            except Exception:
                time.sleep(0.25)
        return False

    @staticmethod
    def _retire_other_app_containers(app_id: str, keep_container_name: str) -> None:
        docker_bin = shutil.which("docker")
        if not docker_bin:
            return
        prefix = f"fereld-app-{app_id}-"
        ps = subprocess.run([docker_bin, "ps", "-a", "--format", "{{.Names}}"], capture_output=True, text=True, check=False, timeout=10)
        if ps.returncode != 0:
            return
        for name in (ps.stdout or "").splitlines():
            cname = name.strip()
            if cname.startswith(prefix) and cname != keep_container_name:
                subprocess.run([docker_bin, "rm", "-f", cname], capture_output=True, check=False, timeout=10)

    @staticmethod
    def _immutable_image_ref(image_tag: str, digest: str) -> str:
        """
        Distinguishes registry OCI manifest digests (`repo@sha256:...`) from local Docker image IDs (`sha256:...`).
        """
        if "@" in digest:
            return digest
        if digest.startswith("sha256:"):
            docker_bin = shutil.which("docker")
            if docker_bin:
                chk = subprocess.run(
                    [docker_bin, "image", "inspect", "--format={{.Id}}", image_tag],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                if chk.returncode == 0 and (chk.stdout or "").strip() == digest:
                    return digest
            repo = image_tag.split("@", 1)[0]
            if repo.rfind(":") > repo.rfind("/"):
                repo = repo.rsplit(":", 1)[0]
            return f"{repo}@{digest}" if repo else digest
        return image_tag

    @staticmethod
    def _assert_lease_held(lock_name: str, holder: str, expected_token: int) -> None:
        from .ha_coordinator import HACoordinator

        cur_lease = HACoordinator.get_lease_status(lock_name)
        if (
            not cur_lease
            or not cur_lease.get("is_active")
            or cur_lease.get("holder_id") != holder
            or int(cur_lease.get("fencing_token", 0)) != int(expected_token)
        ):
            raise RuntimeError(f"Deployment fencing token {expected_token} lost for '{lock_name}'")

    @classmethod
    def _execute_with_lease_renewal(
        cls,
        lock_name: str,
        holder: str,
        initial_token: int,
        fn: Callable[[Callable[[], None]], Dict[str, Any]],
    ) -> Dict[str, Any]:
        """Executes `fn(fence_check)` while renewing `lock_name` and enforcing fencing before side effects."""
        from .ha_coordinator import HACoordinator

        stop_ev = threading.Event()
        lost_flag = {"lost": False}

        def _renewer() -> None:
            while not stop_ev.wait(15.0):
                res = HACoordinator.try_acquire_or_renew_lease(lock_name, holder_id=holder, ttl_seconds=60.0)
                if not res["is_leader"] or int(res["fencing_token"]) != int(initial_token):
                    lost_flag["lost"] = True
                    return

        def _fence_check() -> None:
            if cls._shutdown_event.is_set():
                raise RuntimeError(f"Deployment aborted due to control-plane shutdown for '{lock_name}'")
            if lost_flag["lost"]:
                raise RuntimeError(f"Deployment fencing token {initial_token} lost for lock '{lock_name}'")
            cls._assert_lease_held(lock_name, holder, initial_token)

        t = threading.Thread(target=_renewer, daemon=True)
        t.start()
        try:
            out = fn(_fence_check)
        finally:
            stop_ev.set()
            t.join(timeout=1.0)
        _fence_check()
        return out

    @staticmethod
    def _atomic_write_text(path_obj: Any, content: str) -> None:
        path_obj.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = path_obj.parent / f".{path_obj.name}.tmp.{uuid.uuid4().hex[:8]}"
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(str(tmp_path), str(path_obj))

    @classmethod
    def _switch_gateway_traffic(
        cls,
        app: Dict[str, Any],
        candidate_name: str,
        host_port: Optional[int],
        deployment_id: Optional[str] = None,
    ) -> None:
        """
        Atomically updates complete multi-app gateway routes under a distributed + local lock,
        reloads gateway, and rolls back config on reload failure or timeout.
        """
        if not host_port:
            return
        from pathlib import Path
        from .ha_coordinator import HACoordinator
        from .networking import generate_caddyfile, validate_route

        domain = app.get("custom_domain") or f"{app['name']}.{app['org_id']}.fereld.local"
        cfg_path_str = os.getenv("FERELD_GATEWAY_CONFIG_PATH", "").strip()
        if not cfg_path_str:
            if os.getenv("FERELD_GATEWAY_REQUIRE", "").strip() == "1":
                raise RuntimeError("FERELD_GATEWAY_CONFIG_PATH is required when FERELD_GATEWAY_REQUIRE=1")
            return

        gw_holder = f"gw:{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
        with cls._gateway_lock:
            gw_lease = HACoordinator.try_acquire_or_renew_lease("gateway_config_lock", holder_id=gw_holder, ttl_seconds=30.0)
            for _ in range(10):
                if gw_lease["is_leader"]:
                    break
                time.sleep(0.05)
                gw_lease = HACoordinator.try_acquire_or_renew_lease("gateway_config_lock", holder_id=gw_holder, ttl_seconds=30.0)
            if not gw_lease["is_leader"]:
                raise RuntimeError(f"Could not acquire distributed gateway_config_lock (held by {gw_lease.get('holder_id')})")
            try:
                cfg_path = Path(cfg_path_str)
                routes_path = Path(f"{cfg_path_str}.routes.json")
                prev_cfg = cfg_path.read_text(encoding="utf-8") if cfg_path.exists() else None
                prev_routes = routes_path.read_text(encoding="utf-8") if routes_path.exists() else None
                routes_map: Dict[str, Dict[str, Any]] = {}
                if prev_routes:
                    try:
                        routes_map = json.loads(prev_routes)
                    except Exception:
                        routes_map = {}
                for known, route in list(routes_map.items()):
                    try:
                        validate_route(route.get("domain"), route.get("health_uri", "/health"))
                    except ValueError:
                        log.warning("Dropping an invalid gateway route saved by an earlier version: %r", known)
                        del routes_map[known]
                validate_route(domain, app.get("healthcheck_path") or "/health")
                routes_map[domain] = {
                    "domain": domain,
                    "upstream": f"127.0.0.1:{host_port}",
                    "health_uri": app.get("healthcheck_path") or "/health",
                }
                caddy_cfg = generate_caddyfile(list(routes_map.values()))
                if not caddy_cfg.strip():
                    raise RuntimeError("Generated empty gateway configuration")
                cls._atomic_write_text(routes_path, json.dumps(routes_map, indent=2, sort_keys=True))
                cls._atomic_write_text(cfg_path, caddy_cfg)

                def _restore_prev_cfg() -> None:
                    if prev_cfg is not None:
                        cls._atomic_write_text(cfg_path, prev_cfg)
                    elif cfg_path.exists():
                        cfg_path.unlink(missing_ok=True)
                    if prev_routes is not None:
                        cls._atomic_write_text(routes_path, prev_routes)
                    elif routes_path.exists():
                        routes_path.unlink(missing_ok=True)

                caddy_bin = shutil.which("caddy")
                if caddy_bin:
                    val = subprocess.run(
                        [caddy_bin, "validate", "--config", str(cfg_path), "--adapter", "caddyfile"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=15,
                    )
                    if val.returncode != 0:
                        _restore_prev_cfg()
                        raise RuntimeError(f"Caddy validation failed: {val.stderr.strip()}")

                reload_cmd = os.getenv("FERELD_GATEWAY_RELOAD_CMD", "").strip()
                if reload_cmd:
                    try:
                        proc = subprocess.run(reload_cmd.split(), capture_output=True, text=True, check=False, timeout=15)
                        rc = proc.returncode
                        err = proc.stderr.strip()
                    except (subprocess.TimeoutExpired, OSError) as exc:
                        rc = -1
                        err = str(exc)
                    if rc != 0:
                        _restore_prev_cfg()
                        raise RuntimeError(f"Gateway reload failed (rc={rc}): {err}")

                probe_base = os.getenv("FERELD_GATEWAY_PROBE_URL", "").strip().rstrip("/")
                if probe_base:
                    class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
                        def redirect_request(self, req, fp, code, msg, headers, newurl):
                            raise urllib.error.HTTPError(req.full_url, code, f"Unexpected gateway redirect ({code}) to {newurl}", headers, fp)

                    hc_path = app.get("healthcheck_path") or "/"
                    if not hc_path.startswith("/"):
                        hc_path = f"/{hc_path}"
                    domain_hdr = str(domain or "localhost")
                    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirectHandler())
                    expect_dep = os.getenv("FERELD_GATEWAY_PROBE_EXPECT_DEPLOYMENT", "").strip() == "1"
                    probe_ok = False
                    last_err = ""
                    for _ in range(10):
                        try:
                            req = urllib.request.Request(f"{probe_base}{hc_path}", headers={"Host": domain_hdr})
                            with opener.open(req, timeout=2.5) as r:
                                resp_dep = r.headers.get("X-Fereld-Deployment")
                                dep_match = True
                                if deployment_id and (expect_dep or resp_dep is not None):
                                    dep_match = resp_dep == deployment_id
                                if 200 <= r.status < 300 and dep_match:
                                    probe_ok = True
                                    break
                                last_err = f"status={r.status} deployment_header={resp_dep!r} expected={deployment_id!r}"
                        except Exception as exc:
                            last_err = str(exc)
                            time.sleep(0.2)
                    if not probe_ok:
                        _restore_prev_cfg()
                        if reload_cmd:
                            subprocess.run(reload_cmd.split(), capture_output=True, text=True, check=False, timeout=15)
                        raise RuntimeError(f"Gateway traffic probe failed for Host '{domain_hdr}' at {probe_base}{hc_path}: {last_err}")
            finally:
                HACoordinator.release_lease("gateway_config_lock", holder_id=gw_holder)

    @classmethod
    def deploy_app(
        cls,
        app_id: str,
        org_id: str,
        commit_sha: str,
        image_tag: str,
        image_digest: Optional[str] = None,
        branch: str = "main",
        is_preview: bool = False,
        pr_number: Optional[int] = None,
        healthcheck_fn: Optional[Callable[[], bool]] = None,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        fence_check: Optional[Callable[[], None]] = None,
        extra_fence_check: Optional[Callable[[], None]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .ha_coordinator import HACoordinator

        lock_name = f"app_deploy:{app_id}"
        holder = f"{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
        with cls._get_app_lock(app_id):
            lease = HACoordinator.try_acquire_or_renew_lease(lock_name, holder_id=holder, ttl_seconds=60.0)
            if not lease["is_leader"]:
                raise RuntimeError(
                    f"Deployment already in progress for app '{app_id}' (held by {lease.get('holder_id')})"
                )
            try:
                def _combined_fence(fc: Callable[[], None]) -> Dict[str, Any]:
                    def _both() -> None:
                        fc()
                        if fence_check:
                            fence_check()
                        if extra_fence_check:
                            extra_fence_check()
                    return cls._deploy_app_locked(
                        app_id=app_id,
                        org_id=org_id,
                        commit_sha=commit_sha,
                        image_tag=image_tag,
                        image_digest=image_digest,
                        branch=branch,
                        is_preview=is_preview,
                        pr_number=pr_number,
                        healthcheck_fn=healthcheck_fn,
                        deploy_runner=deploy_runner,
                        fence_check=_both,
                        run_options=run_options,
                    )

                return cls._execute_with_lease_renewal(
                    lock_name,
                    holder,
                    int(lease["fencing_token"]),
                    _combined_fence,
                )
            finally:
                HACoordinator.release_lease(lock_name, holder_id=holder)

    @classmethod
    def _deploy_app_locked(
        cls,
        app_id: str,
        org_id: str,
        commit_sha: str,
        image_tag: str,
        image_digest: Optional[str] = None,
        branch: str = "main",
        is_preview: bool = False,
        pr_number: Optional[int] = None,
        healthcheck_fn: Optional[Callable[[], bool]] = None,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        fence_check: Optional[Callable[[], None]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Records an immutable image-digest deployment, launches the replacement container alongside
        the existing container, verifies healthcheck before cutting over, and fails closed if no
        runtime execution is available.
        """
        dep_id = f"dep_{uuid.uuid4().hex[:10]}"
        digest = image_digest or cls.resolve_oci_image_digest(image_tag)
        now = time.time()

        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT * FROM hosted_apps WHERE app_id = ? AND org_id = ?", (app_id, org_id))
            app_row = cur.fetchone()
            if not app_row:
                raise ValueError("Hosted application not found")
            app = dict(app_row)

            cur.execute(
                """
                INSERT INTO app_deployments (
                    deployment_id, app_id, org_id, commit_sha, branch, image_tag, image_digest,
                    status, build_logs, is_preview, pr_number, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'DEPLOYING', 'Deployment initiated', ?, ?, ?)
                """,
                (dep_id, app_id, org_id, commit_sha, branch, image_tag, digest, 1 if is_preview else 0, pr_number, now),
            )

        runtime_mode = os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower()
        candidate_name = f"fereld-app-{app_id}-{dep_id}"
        launched = False
        healthy = False

        if deploy_runner is not None:
            launched = bool(deploy_runner({"app": app, "deployment_id": dep_id, "image_tag": image_tag, "image_digest": digest}))
            healthy = launched and (True if healthcheck_fn is None else bool(healthcheck_fn()))
        elif runtime_mode == "docker":
            env_vars = cls.get_environment_variables(app["env_id"], org_id)
            image_ref = cls._immutable_image_ref(image_tag, digest)
            run_res = cls._launch_and_check(candidate_name, image_ref, app, env_vars, run_options, healthcheck_fn)
            launched = bool(run_res.get("ok"))
            if launched:
                healthy = bool(run_res.get("healthy"))
                if healthy:
                    try:
                        if fence_check:
                            fence_check()
                        cls._switch_gateway_traffic(app, candidate_name, run_res.get("host_port"), deployment_id=dep_id)
                        if fence_check:
                            fence_check()
                        cls._retire_other_app_containers(app_id, candidate_name)
                    except Exception:
                        docker_bin = shutil.which("docker")
                        if docker_bin:
                            subprocess.run([docker_bin, "rm", "-f", candidate_name], capture_output=True, check=False, timeout=10)
                        raise
                else:
                    docker_bin = shutil.which("docker")
                    if docker_bin:
                        subprocess.run([docker_bin, "rm", "-f", candidate_name], capture_output=True, check=False, timeout=10)
        else:
            launched = False
            healthy = False

        if fence_check:
            fence_check()
        done_ts = time.time()

        with db_transaction(immediate=True) as (conn, cur):
            if not healthy:
                if not launched and deploy_runner is None and runtime_mode != "docker":
                    reason = "Runtime unavailable: configure FERELD_HOSTING_RUNTIME=docker or supply deploy_runner"
                elif not launched:
                    reason = "Container launch failed; active deployment preserved"
                else:
                    reason = "Healthcheck failed; active deployment preserved"
                cur.execute(
                    "UPDATE app_deployments SET status = 'FAILED', build_logs = ?, completed_at = ? WHERE deployment_id = ?",
                    (reason, done_ts, dep_id),
                )
                cur.execute("SELECT * FROM app_deployments WHERE deployment_id = ?", (dep_id,))
                return dict(cur.fetchone())

            cur.execute(
                "UPDATE app_deployments SET status = 'ACTIVE', build_logs = 'Deployed and verified', completed_at = ? WHERE deployment_id = ?",
                (done_ts, dep_id),
            )
            cur.execute(
                """
                UPDATE hosted_apps
                SET active_deployment_id = ?, active_image_digest = ?, status = 'RUNNING', updated_at = ?
                WHERE app_id = ?
                """,
                (dep_id, digest, done_ts, app_id),
            )
            cur.execute("SELECT * FROM app_deployments WHERE deployment_id = ?", (dep_id,))
            return dict(cur.fetchone())

    @classmethod
    def rollback_app(
        cls,
        app_id: str,
        org_id: str,
        target_deployment_id: str,
        healthcheck_fn: Optional[Callable[[], bool]] = None,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        fence_check: Optional[Callable[[], None]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        from .ha_coordinator import HACoordinator

        lock_name = f"app_deploy:{app_id}"
        holder = f"{HACoordinator.get_node_id()}:{uuid.uuid4().hex[:8]}"
        with cls._get_app_lock(app_id):
            lease = HACoordinator.try_acquire_or_renew_lease(lock_name, holder_id=holder, ttl_seconds=60.0)
            if not lease["is_leader"]:
                raise RuntimeError(
                    f"Rollback/deployment already in progress for app '{app_id}' (held by {lease.get('holder_id')})"
                )
            try:
                return cls._execute_with_lease_renewal(
                    lock_name,
                    holder,
                    int(lease["fencing_token"]),
                    lambda fc: cls._rollback_app_locked(
                        app_id=app_id,
                        org_id=org_id,
                        target_deployment_id=target_deployment_id,
                        healthcheck_fn=healthcheck_fn,
                        deploy_runner=deploy_runner,
                        fence_check=fc,
                        run_options=run_options,
                    ),
                )
            finally:
                HACoordinator.release_lease(lock_name, holder_id=holder)

    @classmethod
    def _rollback_app_locked(
        cls,
        app_id: str,
        org_id: str,
        target_deployment_id: str,
        healthcheck_fn: Optional[Callable[[], bool]] = None,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        fence_check: Optional[Callable[[], None]] = None,
        run_options: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Atomically rolls back a hosted app to a previously verified immutable OCI image digest and verifies health."""
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM app_deployments WHERE deployment_id = ? AND app_id = ? AND org_id = ? AND status IN ('ACTIVE', 'SUPERSEDED')",
                (target_deployment_id, app_id, org_id),
            )
            target_row = cur.fetchone()
            if not target_row:
                raise ValueError("Target verified deployment not found")
            target = dict(target_row)
            cur.execute("SELECT * FROM hosted_apps WHERE app_id = ? AND org_id = ?", (app_id, org_id))
            app = dict(cur.fetchone())

        rb_id = f"dep_{uuid.uuid4().hex[:10]}"
        candidate_name = f"fereld-app-{app_id}-{rb_id}"
        runtime_mode = os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower()
        redeployed = False

        if deploy_runner is not None:
            redeployed = bool(
                deploy_runner({
                    "app": app,
                    "deployment_id": target_deployment_id,
                    "image_tag": target["image_tag"],
                    "image_digest": target["image_digest"],
                    "rollback": True,
                })
            )
            if redeployed and healthcheck_fn is not None:
                redeployed = bool(healthcheck_fn())
        elif runtime_mode == "docker":
            env_vars = cls.get_environment_variables(app["env_id"], org_id)
            immutable_ref = cls._immutable_image_ref(target["image_tag"], target["image_digest"])
            run_res = cls._launch_and_check(candidate_name, immutable_ref, app, env_vars, run_options, healthcheck_fn)
            if run_res.get("ok"):
                redeployed = bool(run_res.get("healthy"))
                if redeployed:
                    try:
                        if fence_check:
                            fence_check()
                        cls._switch_gateway_traffic(app, candidate_name, run_res.get("host_port"), deployment_id=rb_id)
                        if fence_check:
                            fence_check()
                        cls._retire_other_app_containers(app_id, candidate_name)
                    except Exception:
                        docker_bin = shutil.which("docker")
                        if docker_bin:
                            subprocess.run([docker_bin, "rm", "-f", candidate_name], capture_output=True, check=False, timeout=10)
                        raise
                else:
                    docker_bin = shutil.which("docker")
                    if docker_bin:
                        subprocess.run([docker_bin, "rm", "-f", candidate_name], capture_output=True, check=False, timeout=10)

        if not redeployed:
            raise RuntimeError(f"Rollback container redeployment failed for {app_id} -> {target['image_digest']}")
        if fence_check:
            fence_check()

        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO app_deployments (
                    deployment_id, app_id, org_id, commit_sha, branch, image_tag, image_digest,
                    status, build_logs, rollback_from_id, created_at, completed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?, ?, ?)
                """,
                (
                    rb_id,
                    app_id,
                    org_id,
                    target["commit_sha"],
                    target["branch"],
                    target["image_tag"],
                    target["image_digest"],
                    f"Rolled back and redeployed immutable digest {target['image_digest']}",
                    target_deployment_id,
                    now,
                    now,
                ),
            )
            cur.execute(
                "UPDATE hosted_apps SET active_deployment_id = ?, active_image_digest = ?, status = 'RUNNING', updated_at = ? WHERE app_id = ?",
                (rb_id, target["image_digest"], now, app_id),
            )
            cur.execute("SELECT * FROM hosted_apps WHERE app_id = ?", (app_id,))
            return dict(cur.fetchone())

    @staticmethod
    def record_webhook_delivery_once(delivery_id: str, provider: str, event_type: str) -> bool:
        """Persists delivery_id atomically and returns False if replayed or missing."""
        if not delivery_id or not delivery_id.strip():
            return False
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT delivery_id FROM webhook_deliveries WHERE delivery_id = ?", (delivery_id.strip(),))
            if cur.fetchone():
                return False
            cur.execute(
                "INSERT INTO webhook_deliveries (delivery_id, provider, event_type, processed_at) VALUES (?, ?, ?, ?)",
                (delivery_id.strip(), provider, event_type, now),
            )
        return True

    @classmethod
    def verify_github_webhook(cls, raw_body: bytes, signature_header: str, secret: str, delivery_id: str, event_type: str) -> bool:
        """Verifies HMAC-SHA256 GitHub webhook signature and enforces replay resistance."""
        if not signature_header or not signature_header.startswith("sha256="):
            return False
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected, signature_header.strip()):
            return False
        return cls.record_webhook_delivery_once(delivery_id, "github", event_type)

    @classmethod
    def verify_gitlab_webhook(cls, token_header: str, secret: str, delivery_id: str, event_type: str) -> bool:
        """Verifies GitLab secret token and enforces replay resistance via X-Gitlab-Event-UUID."""
        if not token_header or not secret or not hmac.compare_digest(token_header.strip(), secret.strip()):
            return False
        return cls.record_webhook_delivery_once(delivery_id, "gitlab", event_type)

    @classmethod
    def trigger_webhook_deployments(cls, event_type: str, payload: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Matches incoming GitHub push/PR events to hosted apps and enqueues durable deployment jobs."""
        from .durable_scheduler import DurableScheduler

        repo = payload.get("repository") or {}
        repo_urls = {
            str(repo.get("html_url") or "").rstrip("/"),
            str(repo.get("clone_url") or "").rstrip("/").removesuffix(".git"),
            str(repo.get("ssh_url") or "").rstrip("/").removesuffix(".git"),
        } - {""}
        if not repo_urls:
            return []

        ref = str(payload.get("ref") or "")
        branch = ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else ref
        commit_sha = str(payload.get("after") or (payload.get("pull_request") or {}).get("head", {}).get("sha") or "")
        if event_type == "pull_request":
            branch = str((payload.get("pull_request") or {}).get("base", {}).get("ref") or branch)

        triggered: List[Dict[str, Any]] = []
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM hosted_apps")
            apps = [dict(r) for r in cur.fetchall()]
        finally:
            cur.close()
            conn.close()

        for app in apps:
            app_git = str(app.get("git_url") or "").rstrip("/").removesuffix(".git")
            if app_git not in repo_urls:
                continue
            if event_type == "push" and branch and app.get("git_branch") and app["git_branch"] != branch:
                continue
            tid = f"depjob_{uuid.uuid4().hex[:12]}"
            DurableScheduler.enqueue_task({
                "task_id": tid,
                "org_id": app["org_id"],
                "app_name": "hosting.deploy",
                "function_name": "deploy_from_webhook",
                "payload_b64": "",
                "invocation": {
                    "app_id": app["app_id"],
                    "commit_sha": commit_sha,
                    "branch": branch or app.get("git_branch", "main"),
                    "event_type": event_type,
                    "pr_number": (payload.get("pull_request") or {}).get("number"),
                },
            })
            triggered.append({"task_id": tid, "app_id": app["app_id"], "org_id": app["org_id"], "branch": branch})
        return triggered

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
            svc_cmd = ["redis-server", "--requirepass", pwd]
            svc_env = {"REDISCLI_AUTH": pwd}  # lets the in-container readiness probe authenticate
        elif svc_type == "valkey":
            svc_cmd = ["valkey-server", "--requirepass", pwd]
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

    @classmethod
    def select_target_worker(cls, region: Optional[str] = None) -> Optional[Dict[str, Any]]:
        """Select the least-loaded ONLINE worker for multi-host application placement."""
        conn = get_db()
        cur = conn.cursor()
        try:
            if region:
                cur.execute(
                    """
                    SELECT worker_id, hostname, region, cpu_count, ram_gb, max_containers, active_tasks
                    FROM workers_state
                    WHERE status = 'ONLINE' AND region = ?
                    ORDER BY active_tasks ASC, ram_gb DESC, worker_id ASC
                    LIMIT 1
                    """,
                    (region,),
                )
            else:
                cur.execute(
                    """
                    SELECT worker_id, hostname, region, cpu_count, ram_gb, max_containers, active_tasks
                    FROM workers_state
                    WHERE status = 'ONLINE'
                    ORDER BY active_tasks ASC, ram_gb DESC, worker_id ASC
                    LIMIT 1
                    """
                )
            row = cur.fetchone()
            return dict(row) if row is not None else None
        finally:
            cur.close()
            conn.close()

    @classmethod
    def execute_webhook_deploy_task(
        cls,
        payload: Dict[str, Any],
        org_id: str,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
        extra_fence_check: Optional[Callable[[], None]] = None,
    ) -> Dict[str, Any]:
        """Executes a durable webhook deployment job by cloning, building, and deploying the app."""
        from .build_runner import run_build_if_available

        app_id = payload["app_id"]
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT * FROM hosted_apps WHERE app_id = ? AND org_id = ?", (app_id, org_id))
            row = cur.fetchone()
            if not row:
                raise ValueError(f"Hosted app '{app_id}' not found for webhook deployment")
            app = dict(row)
        finally:
            cur.close()
            conn.close()

        commit_sha = str(payload.get("commit_sha") or "").strip()
        branch = str(payload.get("branch") or app.get("git_branch") or "main")
        tag_ref = (commit_sha[:12] if commit_sha and commit_sha != "HEAD" else branch) or "latest"
        image_tag = f"fereld/{app['name']}:{tag_ref}"
        with tempfile.TemporaryDirectory() as tmpdir:
            if app.get("git_url"):
                from .database import Database

                git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
                creds = Database.get_secret("git-credentials", org_id) or {}
                http_tok = str(creds.get("token") or os.getenv("FERELD_GIT_HTTP_TOKEN", "")).strip()
                ssh_key_path = str(creds.get("ssh_key_path") or os.getenv("FERELD_GIT_SSH_KEY_PATH", "")).strip()
                askpass_file: Optional[str] = None
                if http_tok and str(app["git_url"]).startswith("http"):
                    fd, askpass_file = tempfile.mkstemp(prefix="fereld_git_askpass_", suffix=".sh")
                    try:
                        os.write(
                            fd,
                            b'#!/bin/sh\ncase "$1" in\n  *Username*|*username*) printf "%s\\n" "x-access-token" ;;\n  *) printf "%s\\n" "$FERELD_GIT_ASKPASS_TOKEN" ;;\nesac\n',
                        )
                    finally:
                        os.close(fd)
                    os.chmod(askpass_file, 0o700)
                    git_env["GIT_ASKPASS"] = askpass_file
                    git_env["FERELD_GIT_ASKPASS_TOKEN"] = http_tok
                if ssh_key_path and os.path.exists(ssh_key_path):
                    git_env["GIT_SSH_COMMAND"] = f"ssh -i {ssh_key_path} -o IdentitiesOnly=yes -o StrictHostKeyChecking=accept-new"

                def _redact_git(text: str) -> str:
                    return text.replace(http_tok, "[REDACTED]") if http_tok else text

                try:
                    clone_proc = subprocess.run(
                        ["git", "clone", "--no-checkout", app["git_url"], tmpdir],
                        env=git_env,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=60,
                    )
                    if clone_proc.returncode != 0:
                        raise RuntimeError(f"Git clone failed for {app['git_url']}: {_redact_git(clone_proc.stderr.strip())}")
                    target_ref = commit_sha if commit_sha and commit_sha != "HEAD" else branch
                    co_proc = subprocess.run(
                        ["git", "-C", tmpdir, "checkout", "--detach", target_ref],
                        env=git_env,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=30,
                    )
                    if co_proc.returncode != 0:
                        fetch_proc = subprocess.run(
                            ["git", "-C", tmpdir, "fetch", "--depth", "1", "origin", target_ref],
                            env=git_env,
                            capture_output=True,
                            text=True,
                            check=False,
                            timeout=60,
                        )
                        if fetch_proc.returncode != 0:
                            raise RuntimeError(f"Git fetch failed for {target_ref}: {_redact_git(fetch_proc.stderr.strip())}")
                        co2 = subprocess.run(
                            ["git", "-C", tmpdir, "checkout", "--detach", "FETCH_HEAD"],
                            capture_output=True,
                            text=True,
                            check=False,
                            timeout=30,
                        )
                        if co2.returncode != 0:
                            raise RuntimeError(f"Git checkout failed for {target_ref}: {_redact_git(co2.stderr.strip())}")
                finally:
                    if askpass_file and os.path.exists(askpass_file):
                        os.unlink(askpass_file)
                if commit_sha and commit_sha != "HEAD":
                    rev = subprocess.run(
                        ["git", "-C", tmpdir, "rev-parse", "HEAD"],
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=10,
                    )
                    resolved = (rev.stdout or "").strip()
                    if rev.returncode != 0 or not resolved.startswith(commit_sha):
                        raise RuntimeError(f"Checked out commit '{resolved}' does not match requested '{commit_sha}'")

            build_res = run_build_if_available(
                repo_dir=tmpdir,
                image_tag=image_tag,
                build_type=app.get("build_type") or "dockerfile",
                cancel_event=cls._shutdown_event,
                fencing_check=extra_fence_check,
            )
            if build_res.get("status") == "CANCELLED":
                raise RuntimeError(f"Image build cancelled during shutdown for {image_tag}")
            if build_res.get("status") == "FAILED":
                raise RuntimeError(f"Image build failed for {image_tag}: {build_res.get('stderr', '')}")
            if build_res.get("status") == "BINARY_UNAVAILABLE" and deploy_runner is None:
                raise RuntimeError(f"Build aborted for {image_tag}: container build binary unavailable")
        return cls.deploy_app(
            app_id=app_id,
            org_id=org_id,
            commit_sha=commit_sha or "HEAD",
            image_tag=image_tag,
            branch=branch,
            is_preview=bool(payload.get("pr_number")),
            pr_number=payload.get("pr_number"),
            deploy_runner=deploy_runner,
            extra_fence_check=extra_fence_check,
        )

    @staticmethod
    def _assert_webhook_task_lease(task_id: str, lease_owner: str, fencing_token: int) -> None:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(
                "SELECT status, lease_owner, fencing_token, lease_expires_at FROM tasks WHERE task_id = ?",
                (task_id,),
            )
            row = cur.fetchone()
            if (
                not row
                or row["status"] != "RUNNING"
                or row["lease_owner"] != lease_owner
                or int(row["fencing_token"] or 0) != int(fencing_token)
                or (row["lease_expires_at"] is not None and float(row["lease_expires_at"]) <= time.time())
            ):
                raise RuntimeError(f"Webhook task lease/fencing lost for '{task_id}' (fence={fencing_token})")
        finally:
            cur.close()
            conn.close()

    @classmethod
    def process_pending_webhook_deployments(
        cls,
        limit: int = 5,
        deploy_runner: Optional[Callable[[Dict[str, Any]], bool]] = None,
    ) -> int:
        """
        Reclaims expired `hosting.deploy` leases once, then claims and executes queued webhook
        deployment jobs ONE at a time so leases are immediately renewed and fenced throughout.
        """
        from .ha_coordinator import HACoordinator

        now = time.time()
        lease_owner = f"deployer:{HACoordinator.get_node_id()}"
        processed = 0

        # 1. Crash recovery: reclaim expired RUNNING hosting.deploy leases
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                SELECT task_id, worker_recovery_count, max_worker_recoveries, COALESCE(fencing_token, 0) AS fencing_token
                FROM tasks
                WHERE status = 'RUNNING'
                  AND app_name = 'hosting.deploy'
                  AND lease_expires_at IS NOT NULL
                  AND lease_expires_at <= ?
                """,
                (now,),
            )
            for exp in cur.fetchall():
                rec = int(exp["worker_recovery_count"] or 0)
                max_rec = int(exp["max_worker_recoveries"] if exp["max_worker_recoveries"] is not None else 2)
                exp_fence = int(exp["fencing_token"] or 0)
                if rec < max_rec:
                    cur.execute(
                        """
                        UPDATE tasks
                        SET status = 'QUEUED', lease_owner = NULL, lease_expires_at = NULL,
                            attempt_id = NULL, worker_recovery_count = ?
                        WHERE task_id = ? AND status = 'RUNNING' AND COALESCE(fencing_token, 0) = ? AND lease_expires_at <= ?
                        """,
                        (rec + 1, exp["task_id"], exp_fence, now),
                    )
                else:
                    cur.execute(
                        """
                        UPDATE tasks
                        SET status = 'FAILED', completed_at = ?, lease_owner = NULL,
                            lease_expires_at = NULL, error = 'Webhook deployment lease expired; retries exhausted'
                        WHERE task_id = ? AND status = 'RUNNING' AND COALESCE(fencing_token, 0) = ? AND lease_expires_at <= ?
                        """,
                        (now, exp["task_id"], exp_fence, now),
                    )

        # 2. Claim and execute one job at a time (no batch claiming without active lease renewal)
        for _ in range(limit):
            claimed: Optional[Dict[str, Any]] = None
            claim_now = time.time()
            with db_transaction(immediate=True) as (conn, cur):
                cur.execute(
                    """
                    SELECT task_id, org_id, invocation_json, COALESCE(fencing_token, 0) AS fencing_token
                    FROM tasks
                    WHERE status = 'QUEUED' AND app_name = 'hosting.deploy' AND function_name = 'deploy_from_webhook'
                    ORDER BY created_at ASC
                    LIMIT 1
                    """
                )
                r = cur.fetchone()
                if r:
                    new_fence = int(r["fencing_token"] or 0) + 1
                    att_id = f"att_{uuid.uuid4().hex[:12]}"
                    cur.execute(
                        """
                        UPDATE tasks
                        SET status = 'RUNNING',
                            started_at = ?,
                            lease_owner = ?,
                            lease_expires_at = ?,
                            attempt_id = ?,
                            fencing_token = ?
                        WHERE task_id = ? AND status = 'QUEUED' AND COALESCE(fencing_token, 0) = ?
                        """,
                        (claim_now, lease_owner, claim_now + 120.0, att_id, new_fence, r["task_id"], int(r["fencing_token"] or 0)),
                    )
                    if cur.rowcount == 1:
                        claimed = dict(r)
                        claimed["fencing_token"] = new_fence

            if not claimed:
                break

            tid = claimed["task_id"]
            fence = claimed["fencing_token"]
            stop_renew = threading.Event()

            def _renew_job_lease(_tid: str = tid, _fence: int = fence, _ev: threading.Event = stop_renew) -> None:
                while not _ev.wait(20.0):
                    with db_transaction(immediate=True) as (_c, c2):
                        c2.execute(
                            "UPDATE tasks SET lease_expires_at = ? WHERE task_id = ? AND fencing_token = ? AND status = 'RUNNING'",
                            (time.time() + 120.0, _tid, _fence),
                        )

            rt = threading.Thread(target=_renew_job_lease, daemon=True)
            rt.start()
            try:
                payload = json.loads(claimed.get("invocation_json") or "{}")
                dep = cls.execute_webhook_deploy_task(
                    payload,
                    claimed["org_id"],
                    deploy_runner=deploy_runner,
                    extra_fence_check=lambda _t=tid, _o=lease_owner, _f=fence: cls._assert_webhook_task_lease(_t, _o, _f),
                )
                status_final = "COMPLETED" if dep.get("status") == "ACTIVE" else "FAILED"
                err_msg = None if status_final == "COMPLETED" else dep.get("build_logs")
                with db_transaction(immediate=True) as (conn, cur):
                    cur.execute(
                        """
                        UPDATE tasks
                        SET status = ?, completed_at = ?, error = ?, lease_owner = NULL, lease_expires_at = NULL
                        WHERE task_id = ? AND fencing_token = ?
                        """,
                        (status_final, time.time(), err_msg, tid, fence),
                    )
            except Exception as exc:
                with db_transaction(immediate=True) as (conn, cur):
                    cur.execute(
                        """
                        UPDATE tasks
                        SET status = 'FAILED', completed_at = ?, error = ?, lease_owner = NULL, lease_expires_at = NULL
                        WHERE task_id = ? AND fencing_token = ?
                        """,
                        (time.time(), str(exc)[:500], tid, fence),
                    )
            finally:
                stop_renew.set()
                rt.join(timeout=1.0)
            processed += 1
        return processed

    @staticmethod
    def attach_volume(app_id: str, org_id: str, name: str, mount_path: str, size_mb: int = 1024) -> Dict[str, Any]:
        vid = f"vol_{uuid.uuid4().hex[:10]}"
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "INSERT INTO app_volumes (volume_id, app_id, org_id, name, mount_path, size_mb, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (vid, app_id, org_id, name, mount_path, size_mb, now),
            )
        return {"volume_id": vid, "app_id": app_id, "name": name, "mount_path": mount_path, "size_mb": size_mb}
