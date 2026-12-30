"""Git provider webhooks and the queue of deployments they start."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import subprocess
import tempfile
import threading
import time
import uuid
from typing import Any, Callable, Dict, List, Optional

from .db_backend import db_transaction, get_db
from .git_source import checked_git_ref, checked_git_url, git_protocols


class WebhookDeployments:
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

                git_url = checked_git_url(app["git_url"])
                target_ref = checked_git_ref(commit_sha if commit_sha and commit_sha != "HEAD" else branch)
                git_env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ALLOW_PROTOCOL": git_protocols()}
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
                        ["git", "clone", "--no-checkout", "--", git_url, tmpdir],
                        env=git_env,
                        capture_output=True,
                        text=True,
                        check=False,
                        timeout=60,
                    )
                    if clone_proc.returncode != 0:
                        raise RuntimeError(f"Git clone failed for {app['git_url']}: {_redact_git(clone_proc.stderr.strip())}")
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
                            ["git", "-C", tmpdir, "fetch", "--depth", "1", "--", "origin", target_ref],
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
