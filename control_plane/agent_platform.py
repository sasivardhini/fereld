"""
Phase 8 & 9 — Inference Token Metering, Artifact Integrity, Agent Workspaces, Checkpoints & Approval Gates.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import time
import uuid
from typing import Any, Dict, Optional

from .db_backend import db_transaction, get_db


class InferenceMeter:
    """Tracks token usage, TTFT latency, and model artifact SHA-256 integrity."""

    @staticmethod
    def record_token_usage(
        org_id: str,
        model_id: str,
        prompt_tokens: int,
        completion_tokens: int,
        ttft_ms: float = 0.0,
    ) -> Dict[str, Any]:
        total = int(prompt_tokens) + int(completion_tokens)
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO token_usage_logs (
                    org_id, model_id, prompt_tokens, completion_tokens, total_tokens, ttft_ms, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (org_id or "default-org", model_id, int(prompt_tokens), int(completion_tokens), total, float(ttft_ms), now),
            )
        return {
            "org_id": org_id or "default-org",
            "model_id": model_id,
            "prompt_tokens": int(prompt_tokens),
            "completion_tokens": int(completion_tokens),
            "total_tokens": total,
            "ttft_ms": float(ttft_ms),
        }

    @staticmethod
    def get_usage_summary(org_id: str) -> Dict[str, Any]:
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute(
                """
                SELECT COUNT(*) AS requests,
                       COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                       COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                       COALESCE(SUM(total_tokens), 0) AS total_tokens,
                       COALESCE(AVG(ttft_ms), 0.0) AS avg_ttft_ms
                FROM token_usage_logs
                WHERE org_id = ?
                """,
                (org_id,),
            )
            return dict(cur.fetchone())
        finally:
            cur.close()
            conn.close()

    @staticmethod
    def verify_artifact_sha256(content: bytes, expected_sha256: str) -> bool:
        actual = hashlib.sha256(content).hexdigest()
        return hmac.compare_digest(actual.lower(), expected_sha256.lower().strip())


class AgentPlatform:
    """Persistent agent workspaces, pause/resume checkpoints, and human approval gates."""

    @staticmethod
    def create_workspace(org_id: str, sandbox_id: Optional[str] = None, ttl_seconds: float = 3600.0) -> Dict[str, Any]:
        wid = f"ws_{uuid.uuid4().hex[:12]}"
        now = time.time()
        expires_at = now + ttl_seconds
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO agent_workspaces (
                    workspace_id, org_id, sandbox_id, status, checkpoint_json, expires_at, created_at, updated_at
                )
                VALUES (?, ?, ?, 'RUNNING', '{}', ?, ?, ?)
                """,
                (wid, org_id or "default-org", sandbox_id, expires_at, now, now),
            )
            cur.execute("SELECT * FROM agent_workspaces WHERE workspace_id = ?", (wid,))
            return dict(cur.fetchone())

    @staticmethod
    def save_checkpoint(workspace_id: str, org_id: str, checkpoint: Dict[str, Any]) -> Dict[str, Any]:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE agent_workspaces SET checkpoint_json = ?, updated_at = ? WHERE workspace_id = ? AND org_id = ?",
                (json.dumps(checkpoint), now, workspace_id, org_id),
            )
            if cur.rowcount == 0:
                raise ValueError("Workspace not found")
            cur.execute("SELECT * FROM agent_workspaces WHERE workspace_id = ?", (workspace_id,))
            return dict(cur.fetchone())

    @staticmethod
    def pause_workspace(workspace_id: str, org_id: str) -> Dict[str, Any]:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "UPDATE agent_workspaces SET status = 'PAUSED', updated_at = ? WHERE workspace_id = ? AND org_id = ?",
                (now, workspace_id, org_id),
            )
            if cur.rowcount == 0:
                raise ValueError("Workspace not found")
            cur.execute("SELECT * FROM agent_workspaces WHERE workspace_id = ?", (workspace_id,))
            return dict(cur.fetchone())

    @staticmethod
    def resume_workspace(workspace_id: str, org_id: str) -> Dict[str, Any]:
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute("SELECT * FROM agent_workspaces WHERE workspace_id = ? AND org_id = ?", (workspace_id, org_id))
            row = cur.fetchone()
            if not row:
                raise ValueError("Workspace not found")
            if row["expires_at"] and float(row["expires_at"]) < now:
                raise ValueError("Workspace expired")
            cur.execute(
                "UPDATE agent_workspaces SET status = 'RUNNING', updated_at = ? WHERE workspace_id = ?",
                (now, workspace_id),
            )
            cur.execute("SELECT * FROM agent_workspaces WHERE workspace_id = ?", (workspace_id,))
            res = dict(cur.fetchone())
            res["checkpoint"] = json.loads(res["checkpoint_json"])
            return res

    @staticmethod
    def request_approval(
        org_id: str,
        action_name: str,
        payload: Optional[Dict[str, Any]] = None,
        workspace_id: Optional[str] = None,
        task_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        gid = f"gate_{uuid.uuid4().hex[:12]}"
        now = time.time()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO approval_gates (
                    gate_id, org_id, workspace_id, task_id, action_name, payload_json, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (gid, org_id or "default-org", workspace_id, task_id, action_name, json.dumps(payload or {}), now),
            )
            cur.execute("SELECT * FROM approval_gates WHERE gate_id = ?", (gid,))
            return dict(cur.fetchone())

    @staticmethod
    def resolve_approval(gate_id: str, org_id: str, approved: bool, actor_id: str = "admin") -> Dict[str, Any]:
        now = time.time()
        new_status = "APPROVED" if approved else "REJECTED"
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                UPDATE approval_gates
                SET status = ?, approved_by = ?, resolved_at = ?
                WHERE gate_id = ? AND org_id = ? AND status = 'PENDING'
                """,
                (new_status, actor_id, now, gate_id, org_id),
            )
            if cur.rowcount == 0:
                raise ValueError("Pending approval gate not found")
            cur.execute("SELECT * FROM approval_gates WHERE gate_id = ?", (gate_id,))
            return dict(cur.fetchone())


class TemporalWorkflowAdapter:
    """
    Optional Temporal workflow bridge (`temporalio`) with local PersistentWorkflowEngine fallback.
    """

    @staticmethod
    def is_temporal_available() -> bool:
        try:
            import temporalio  # noqa: F401
            return True
        except ImportError:
            return False

    @classmethod
    def build_worker_config(cls, task_queue: str, namespace: str = "default", address: str = "127.0.0.1:7233") -> Dict[str, Any]:
        if not task_queue or not task_queue.strip():
            raise ValueError("task_queue is required")
        return {
            "backend": "temporal" if cls.is_temporal_available() else "persistent_local_dag",
            "temporalio_installed": cls.is_temporal_available(),
            "address": address,
            "namespace": namespace,
            "task_queue": task_queue.strip(),
        }


class BrowserSandboxRunner:
    """
    Isolated headless browser automation session builder with SSRF & scheme guards.
    """

    @staticmethod
    def validate_target_url(url: str, allow_loopback: bool = False) -> str:
        from urllib.parse import urlparse
        import ipaddress
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Unsupported browser URL: {url}")
        host = parsed.hostname.lower()
        if not allow_loopback:
            if host in ("localhost", "127.0.0.1", "::1") or host.endswith(".local") or host.endswith(".internal"):
                raise ValueError(f"Blocked internal browser target: {host}")
            try:
                ip = ipaddress.ip_address(host)
                if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                    raise ValueError(f"Blocked non-public IP for browser sandbox: {host}")
            except ValueError as exc:
                if "Blocked" in str(exc):
                    raise
        return url

    @classmethod
    def create_session_spec(
        cls,
        org_id: str,
        workspace_id: str,
        target_url: str,
        runtime: str = "gvisor",
        timeout_seconds: int = 120,
        allow_loopback: bool = False,
    ) -> Dict[str, Any]:
        safe_url = cls.validate_target_url(target_url, allow_loopback=allow_loopback)
        if runtime not in ("gvisor", "kata", "firecracker"):
            raise ValueError(f"Browser sandbox requires isolated runtime, got '{runtime}'")
        return {
            "session_id": f"brw_{uuid.uuid4().hex[:12]}",
            "org_id": org_id or "default-org",
            "workspace_id": workspace_id,
            "target_url": safe_url,
            "runtime": runtime,
            "network_egress": "controlled-https-only",
            "headless": True,
            "timeout_seconds": max(5, min(int(timeout_seconds), 900)),
            "chromium_flags": ["--no-sandbox", "--disable-dev-shm-usage", "--headless=new"],
        }

    @staticmethod
    def _find_browser_executable() -> Optional[str]:
        import os
        import shutil

        candidates = [
            os.getenv("OPENMODAL_BROWSER_EXECUTABLE", "").strip(),
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/usr/bin/chromium",
            "/usr/bin/chromium-browser",
            "/usr/bin/google-chrome",
            shutil.which("chromium") or "",
            shutil.which("google-chrome") or "",
        ]
        for candidate in candidates:
            if candidate and os.path.exists(candidate):
                return candidate
        return None

    @classmethod
    def execute_session(
        cls,
        org_id: str,
        workspace_id: str,
        target_url: str,
        runtime: str = "gvisor",
        timeout_seconds: int = 30,
        selector: Optional[str] = None,
        allow_loopback: bool = False,
    ) -> Dict[str, Any]:
        spec = cls.create_session_spec(
            org_id=org_id,
            workspace_id=workspace_id,
            target_url=target_url,
            runtime=runtime,
            timeout_seconds=timeout_seconds,
            allow_loopback=allow_loopback,
        )
        try:
            from playwright.sync_api import sync_playwright
        except ImportError as exc:
            raise RuntimeError("Playwright is not installed for live browser sandbox execution") from exc

        timeout_ms = spec["timeout_seconds"] * 1000
        exec_path = cls._find_browser_executable()
        with sync_playwright() as p:
            launch_kwargs: Dict[str, Any] = {
                "headless": True,
                "args": spec["chromium_flags"],
            }
            try:
                browser = p.chromium.launch(**launch_kwargs)
            except Exception:
                if not exec_path:
                    raise
                browser = p.chromium.launch(executable_path=exec_path, **launch_kwargs)
            try:
                context = browser.new_context()
                page = context.new_page()
                resp = page.goto(spec["target_url"], wait_until="domcontentloaded", timeout=timeout_ms)
                title = page.title()
                target_sel = selector or "body"
                excerpt = (page.text_content(target_sel, timeout=timeout_ms) or "").strip()[:512]
                return {
                    "status": "COMPLETED",
                    "session": spec,
                    "http_status": resp.status if resp else None,
                    "title": title,
                    "content_excerpt": excerpt,
                }
            finally:
                browser.close()
