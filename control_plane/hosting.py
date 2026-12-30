"""Hosted apps: projects, environments, deployments, services and volumes."""

from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Dict, Optional

from .db_backend import db_transaction, get_db
from .git_source import checked_git_ref, checked_git_url
from .hosting_containers import ContainerOps
from .hosting_deploy import Deployments
from .hosting_services import SERVICE_TEMPLATES, ManagedServices
from .hosting_webhooks import WebhookDeployments
from .security import decrypt_secret_payload, encrypt_secret_payload

__all__ = ["SERVICE_TEMPLATES", "HostingPlatform"]


class HostingPlatform(Deployments, ContainerOps, ManagedServices, WebhookDeployments):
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

    @classmethod
    def create_app(
        cls,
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
        if git_url:
            checked_git_url(git_url)
        checked_git_ref(git_branch or "main")
        if custom_domain:
            custom_domain = custom_domain.lower()
        with db_transaction(immediate=True) as (conn, cur):
            if custom_domain and cls._domain_belongs_to_another_org(cur, custom_domain, org):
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
    def attach_volume(app_id: str, org_id: str, name: str, mount_path: str, size_mb: int = 1024) -> Dict[str, Any]:
        vid = f"vol_{uuid.uuid4().hex[:10]}"
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "INSERT INTO app_volumes (volume_id, app_id, org_id, name, mount_path, size_mb, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (vid, app_id, org_id, name, mount_path, size_mb, now),
            )
        return {"volume_id": vid, "app_id": app_id, "name": name, "mount_path": mount_path, "size_mb": size_mb}
