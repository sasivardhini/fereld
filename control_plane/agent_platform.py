"""
Phase 8 & 9 — Inference Token Metering, Artifact Integrity, Agent Workspaces, Checkpoints & Approval Gates.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
import time
import uuid
from typing import Any, Dict, List, Optional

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
                       AVG(NULLIF(ttft_ms, 0)) AS avg_ttft_ms,
                       COUNT(NULLIF(ttft_ms, 0)) AS ttft_samples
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
    def _canonical_action_hash(action_name: str, payload: Optional[Dict[str, Any]] = None) -> str:
        import hashlib

        body = {"action_name": str(action_name), "payload": payload or {}}
        canonical = json.dumps(body, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

    @classmethod
    def request_approval(
        cls,
        org_id: str,
        action_name: str,
        payload: Optional[Dict[str, Any]] = None,
        workspace_id: Optional[str] = None,
        task_id: Optional[str] = None,
        ttl_seconds: float = 600.0,
    ) -> Dict[str, Any]:
        gid = f"gate_{uuid.uuid4().hex[:12]}"
        now = time.time()
        expires_at = now + max(1.0, float(ttl_seconds))
        action_hash = cls._canonical_action_hash(action_name, payload)
        stored_payload = {
            "action_payload": payload or {},
            "_meta": {"action_hash": action_hash, "expires_at": expires_at},
        }
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                """
                INSERT INTO approval_gates (
                    gate_id, org_id, workspace_id, task_id, action_name, payload_json, status, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (gid, org_id or "default-org", workspace_id, task_id, action_name, json.dumps(stored_payload), now),
            )
            cur.execute("SELECT * FROM approval_gates WHERE gate_id = ?", (gid,))
            out = dict(cur.fetchone())
            out["action_hash"] = action_hash
            out["expires_at"] = expires_at
            return out

    @classmethod
    def resolve_approval(
        cls,
        gate_id: str,
        org_id: str,
        approved: bool,
        actor_id: str = "admin",
        ttl_seconds: float = 600.0,
    ) -> Dict[str, Any]:
        import hashlib
        import secrets

        new_status = "APPROVED" if approved else "REJECTED"
        plain_token: Optional[str] = None
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM approval_gates WHERE gate_id = ? AND org_id = ? AND status = 'PENDING'" + (" FOR UPDATE" if conn.is_postgres else ""),
                (gate_id, org_id),
            )
            row = cur.fetchone()
            now = time.time()
            if not row:
                raise ValueError("Pending approval gate not found")
            stored = json.loads(row["payload_json"] or "{}")
            meta = stored["_meta"]
            expires = float(meta["expires_at"])
            if expires <= now:
                raise ValueError("Approval request has expired")
            if approved:
                plain_token = f"omappr_{secrets.token_urlsafe(24)}"
                meta["token_hash"] = hashlib.sha256(plain_token.encode("utf-8")).hexdigest()
                meta["expires_at"] = min(expires, now + max(1.0, float(ttl_seconds)))
            cur.execute(
                """
                UPDATE approval_gates
                SET status = ?, approved_by = ?, resolved_at = ?, payload_json = ?
                WHERE gate_id = ? AND org_id = ? AND status = 'PENDING'
                """,
                (new_status, actor_id, now, json.dumps(stored), gate_id, org_id),
            )
            if cur.rowcount == 0:
                raise ValueError("Pending approval gate not found")
            cur.execute("SELECT * FROM approval_gates WHERE gate_id = ?", (gate_id,))
            out = dict(cur.fetchone())
            out["action_hash"] = meta.get("action_hash")
            out["expires_at"] = meta.get("expires_at")
            if plain_token:
                out["approval_token"] = plain_token
            return out

    @classmethod
    def consume_approval(
        cls,
        gate_id: str,
        org_id: str,
        action_name: str,
        payload: Optional[Dict[str, Any]],
        approval_token: str,
    ) -> Dict[str, Any]:
        """Atomically verifies an action-bound, non-expired, single-use admin approval token and marks it CONSUMED."""
        import hashlib
        import hmac

        if not gate_id or not approval_token:
            raise PermissionError("Missing approval gate_id or approval_token")
        expected_hash = cls._canonical_action_hash(action_name, payload)
        presented_tok_hash = hashlib.sha256(str(approval_token).encode("utf-8")).hexdigest()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM approval_gates WHERE gate_id = ? AND org_id = ?" + (" FOR UPDATE" if conn.is_postgres else ""),
                (gate_id, org_id),
            )
            row = cur.fetchone()
            now = time.time()
            if not row:
                raise PermissionError("Approval gate not found for organization")
            if row["status"] != "APPROVED":
                raise PermissionError(f"Approval gate is not usable (status={row['status']})")
            if row["action_name"] != action_name:
                raise PermissionError("Approval gate action mismatch")
            stored = json.loads(row["payload_json"] or "{}")
            meta = stored.get("_meta") or {}
            if float(meta.get("expires_at") or 0) <= now:
                raise PermissionError("Approval gate has expired")
            if not hmac.compare_digest(str(meta.get("action_hash") or ""), expected_hash):
                raise PermissionError("Approval gate action/arguments hash mismatch")
            if not hmac.compare_digest(str(meta.get("token_hash") or ""), presented_tok_hash):
                raise PermissionError("Invalid approval token")
            cur.execute(
                """
                UPDATE approval_gates
                SET status = 'CONSUMED', resolved_at = ?
                WHERE gate_id = ? AND org_id = ? AND status = 'APPROVED'
                """,
                (now, gate_id, org_id),
            )
            if cur.rowcount != 1:
                raise PermissionError("Approval gate already consumed")
            cur.execute("SELECT * FROM approval_gates WHERE gate_id = ?", (gate_id,))
            return dict(cur.fetchone())


class TemporalWorkflowAdapter:
    """Run platform-defined workflows on the operator's Temporal service."""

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
            "backend": "temporal",
            "temporalio_installed": cls.is_temporal_available(),
            "address": address,
            "namespace": namespace,
            "task_queue": task_queue.strip(),
        }

    @classmethod
    async def _connect(cls, namespace: str) -> Any:
        import os

        address = os.getenv("FERELD_TEMPORAL_ADDRESS", "").strip()
        if not (address and cls.is_temporal_available()):
            raise RuntimeError("Temporal service address and temporalio SDK are required")
        from temporalio.client import Client
        from temporalio.service import RPCError

        try:
            return await Client.connect(address, namespace=namespace)
        except RPCError as exc:
            raise RuntimeError("Temporal connection failed") from exc

    @classmethod
    async def execute_workflow(
        cls,
        *,
        org_id: str,
        workflow_name: str,
        steps: List[Dict[str, Any]],
    ) -> Dict[str, Any]:
        import os
        from .database import Database

        if not isinstance(workflow_name, str) or not workflow_name.strip() or len(workflow_name) > 200:
            raise ValueError("Temporal workflow_name must contain 1 to 200 characters")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 100:
            raise ValueError("Temporal workflows require 1 to 100 steps")
        durations: List[int] = []
        all_sleep = True
        for step in steps:
            if not isinstance(step, dict) or "action" not in step:
                raise ValueError("Temporal steps must be objects with an 'action'")
            action = step["action"]
            if action == "sleep":
                if set(step) != {"action", "seconds"}:
                    raise ValueError("Temporal sleep steps must specify only action and seconds")
                duration = step["seconds"]
                if type(duration) is not int or not 1 <= duration <= 86400:
                    raise ValueError("Temporal sleep duration must be an integer from 1 to 86400 seconds")
                durations.append(duration)
            elif action in ("http_check", "run_task"):
                all_sleep = False
                if action == "http_check" and not str(step.get("url") or "").startswith(("http://", "https://")):
                    raise ValueError("Temporal http_check step requires an http/https url")
                if action == "run_task" and not str(step.get("payload_b64") or "").strip():
                    raise ValueError("Temporal run_task step requires payload_b64")
            else:
                raise ValueError("Temporal steps must use action 'sleep', 'http_check', or 'run_task'")

        namespace = os.getenv("FERELD_TEMPORAL_NAMESPACE", "default")
        task_queue = os.getenv("FERELD_TEMPORAL_TASK_QUEUE", "fereld-workflows")
        client = await cls._connect(namespace)
        from temporalio.common import WorkflowIDReusePolicy
        from temporalio.service import RPCError
        from .temporal_workflows import FereldTimerWorkflow, FereldWorkloadWorkflow

        workflow_id = f"om-wf-{uuid.uuid4().hex}"
        resource = {"namespace": namespace, "task_queue": task_queue, "workflow_name": workflow_name}
        Database.save_provider_resource("temporal", workflow_id, org_id, resource)
        try:
            if all_sleep:
                handle = await client.start_workflow(
                    FereldTimerWorkflow.run,
                    durations,
                    id=workflow_id,
                    task_queue=task_queue,
                    id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                )
            else:
                tenant_steps = [{**s, "org_id": org_id} if s.get("action") == "run_task" else s for s in steps]
                handle = await client.start_workflow(
                    FereldWorkloadWorkflow.run,
                    tenant_steps,
                    id=workflow_id,
                    task_queue=task_queue,
                    id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                )
        except RPCError as exc:
            raise RuntimeError(f"Temporal workflow start failed for {workflow_id}") from exc
        return {
            "backend": "temporal",
            "org_id": org_id,
            "workflow_id": workflow_id,
            "run_id": handle.result_run_id,
            "namespace": namespace,
            "task_queue": task_queue,
            "status": "STARTED",
        }

    @classmethod
    async def create_temporal_worker(cls) -> Any:
        import os

        namespace = os.getenv("FERELD_TEMPORAL_NAMESPACE", "default")
        client = await cls._connect(namespace)
        from temporalio.worker import Worker
        from .temporal_workflows import (
            FereldTimerWorkflow,
            FereldWorkloadWorkflow,
            execute_fereld_step_activity,
        )

        return Worker(
            client,
            task_queue=os.getenv("FERELD_TEMPORAL_TASK_QUEUE", "fereld-workflows"),
            workflows=[FereldTimerWorkflow, FereldWorkloadWorkflow],
            activities=[execute_fereld_step_activity],
        )

    @classmethod
    async def _get_workflow_handle(cls, workflow_id: str, org_id: str) -> Any:
        from .database import Database

        resource = Database.get_provider_resource("temporal", workflow_id, org_id)
        if resource is None:
            raise PermissionError("Temporal workflow not found for organization")
        client = await cls._connect(resource["namespace"])
        return client.get_workflow_handle(workflow_id)

    @classmethod
    async def get_workflow_status(cls, workflow_id: str, *, org_id: str) -> Dict[str, Any]:
        handle = await cls._get_workflow_handle(workflow_id, org_id)
        from temporalio.service import RPCError

        try:
            desc = await handle.describe()
        except RPCError as exc:
            raise RuntimeError(f"Temporal workflow status failed for {workflow_id}") from exc
        return {"workflow_id": workflow_id, "org_id": org_id, "status": desc.status.name}

    @classmethod
    async def cancel_workflow(cls, workflow_id: str, *, org_id: str) -> Dict[str, Any]:
        handle = await cls._get_workflow_handle(workflow_id, org_id)
        from temporalio.service import RPCError

        try:
            await handle.cancel()
        except RPCError as exc:
            raise RuntimeError(f"Temporal workflow cancellation failed for {workflow_id}") from exc
        return {"workflow_id": workflow_id, "org_id": org_id, "status": "CANCEL_REQUESTED"}


class InferenceEngineAdapter:
    """
    Fail-closed adapter for real vLLM, SGLang, llama.cpp, and Ollama OpenAI-compatible inference servers.
    """

    _process_lock = threading.RLock()
    _managed_processes: Dict[str, tuple[Any, dict]] = {}

    @classmethod
    def _managed_endpoint(cls, engine: str) -> Optional[str]:
        with cls._process_lock:
            managed = cls._managed_processes.get(engine)
            if managed is not None and managed[0].poll() is None:
                return managed[1]["endpoint"]
        return None

    @classmethod
    def probe_engines(cls) -> Dict[str, Dict[str, Any]]:
        import importlib.util
        import os
        import shutil

        return {
            "vllm": {
                "installed": importlib.util.find_spec("vllm") is not None,
                "endpoint": cls._managed_endpoint("vllm") or os.getenv("FERELD_VLLM_URL", "").strip() or None,
            },
            "sglang": {
                "installed": importlib.util.find_spec("sglang") is not None,
                "endpoint": cls._managed_endpoint("sglang") or os.getenv("FERELD_SGLANG_URL", "").strip() or None,
            },
            "llama_cpp": {
                "installed": (importlib.util.find_spec("llama_cpp") is not None) or bool(shutil.which("llama-server")),
                "endpoint": cls._managed_endpoint("llama_cpp") or os.getenv("FERELD_LLAMA_CPP_URL", "").strip() or None,
            },
            "ollama": {
                "installed": bool(shutil.which("ollama")),
                "endpoint": cls._managed_endpoint("ollama") or os.getenv("FERELD_OLLAMA_URL", "").strip() or None,
            },
        }

    @classmethod
    def start_local_server(
        cls,
        engine: str,
        *,
        model_path: str = "",
        port: int = 11435,
        host: str = "127.0.0.1",
        ready_timeout: float = 15.0,
        log_dir: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Launches a local `llama-server` or `ollama serve` process, waits for HTTP readiness, and persists state."""
        import ipaddress
        import os
        from pathlib import Path
        import shutil
        import socket
        import subprocess
        from .database import Database

        addr = ipaddress.ip_address(host)
        if not addr.is_loopback or not 1 <= port <= 65535:
            raise ValueError("Inference children require a loopback address and a valid port")
        url_host = f"[{addr}]" if addr.version == 6 else str(addr)
        key = engine.strip().lower().replace("-", "_")
        env = dict(os.environ)
        if key == "llama_cpp":
            bin_path = shutil.which("llama-server")
            if not bin_path:
                raise RuntimeError("llama-server binary not found on PATH")
            if not model_path:
                raise ValueError("model_path is required for llama_cpp server")
            cmd = [bin_path, "-m", model_path, "--host", host, "--port", str(int(port))]
        elif key == "ollama":
            bin_path = shutil.which("ollama")
            if not bin_path:
                raise RuntimeError("ollama binary not found on PATH")
            env["OLLAMA_HOST"] = f"{url_host}:{port}"
            cmd = [bin_path, "serve"]
        else:
            raise ValueError(f"Unsupported local inference server engine: {engine}")

        with cls._process_lock:
            managed = cls._managed_processes.get(key)
            if managed is not None:
                if managed[0].poll() is None:
                    raise RuntimeError(f"Inference engine '{key}' already has a managed process")
                cls.stop_local_server(managed[1]["process_id"])
            try:
                with socket.socket(socket.AF_INET6 if addr.version == 6 else socket.AF_INET) as listener:
                    listener.bind((str(addr), port))
            except OSError as exc:
                raise RuntimeError(f"Inference listen address {url_host}:{port} is unavailable") from exc

            log_root = Path(log_dir) if log_dir else Path("logs")
            log_root.mkdir(parents=True, exist_ok=True)
            log_path = log_root / f"inference_{key}_{port}.log"
            with log_path.open("ab") as log_fh:
                proc = subprocess.Popen(cmd, env=env, stdout=log_fh, stderr=subprocess.STDOUT)

            endpoint = f"http://{url_host}:{port}/v1"
            deadline = time.monotonic() + max(0.1, float(ready_timeout))
            try:
                while proc.poll() is None and time.monotonic() < deadline:
                    if cls.check_server_health(endpoint, timeout=1.0) and proc.poll() is None:
                        break
                    time.sleep(0.1)
                else:
                    raise RuntimeError(f"Inference server '{key}' failed readiness at {endpoint} (log={log_path})")

                process_id = f"{key}:{port}"
                record = {
                    "process_id": process_id,
                    "pid": proc.pid,
                    "engine": key,
                    "endpoint": endpoint,
                    "model_path": model_path,
                    "log_path": str(log_path),
                    "status": "RUNNING",
                    "started_at": time.time(),
                }
                Database.save_provider_resource("inference", process_id, "default-org", record)
                cls._managed_processes[key] = (proc, record)
                return dict(record)
            except BaseException:
                cls._stop_child(proc)
                raise

    @staticmethod
    def _stop_child(proc: Any) -> None:
        from subprocess import TimeoutExpired

        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except TimeoutExpired:
                proc.kill()
                proc.wait()

    @classmethod
    def check_server_health(cls, endpoint: str, timeout: float = 2.0) -> bool:
        import urllib.request

        base = endpoint.rstrip("/")
        root = base[:-3] if base.endswith("/v1") else base
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for url in (f"{base}/health", f"{base}/models", f"{root}/health", f"{root}/api/tags"):
            try:
                with opener.open(url, timeout=timeout) as resp:
                    if 200 <= resp.status < 300:
                        return True
            except Exception:
                continue
        return False

    @staticmethod
    def _is_expected_inference_pid(pid: int, engine: str) -> bool:
        """Verifies a persisted PID still belongs to a Fereld-managed inference binary before signaling."""
        import subprocess

        if pid <= 1:
            return False
        expected_tokens = ("ollama",) if engine == "ollama" else ("llama-server", "llama_cpp")
        try:
            res = subprocess.run(
                ["ps", "-p", str(int(pid)), "-o", "command="],
                capture_output=True,
                text=True,
                check=False,
                timeout=3,
            )
            if res.returncode != 0:
                return False
            cmdline = res.stdout.strip().lower()
            return any(tok in cmdline for tok in expected_tokens)
        except Exception:
            return False

    @classmethod
    def recover_local_servers(cls) -> List[Dict[str, Any]]:
        """Refresh the state of inference children owned by this control-plane process and persisted PIDs."""
        import os
        from .database import Database

        healthy: List[Dict[str, Any]] = []
        seen_ids = set()
        with cls._process_lock:
            for proc, record in list(cls._managed_processes.values()):
                seen_ids.add(record["process_id"])
                if proc.poll() is not None:
                    cls.stop_local_server(record["process_id"])
                elif cls.check_server_health(record["endpoint"], timeout=1.0):
                    healthy.append(dict(record))

        for proc_id, rec in Database.kv_get_all("inference_servers", "default-org").items():
            if proc_id in seen_ids or not isinstance(rec, dict) or rec.get("status") != "RUNNING":
                continue
            pid = int(rec.get("pid") or 0)
            alive = False
            if pid > 0 and cls._is_expected_inference_pid(pid, str(rec.get("engine") or "")):
                try:
                    os.kill(pid, 0)
                    alive = cls.check_server_health(str(rec.get("endpoint") or ""), timeout=1.0)
                except OSError:
                    alive = False
            if alive:
                healthy.append(rec)
            else:
                rec["status"] = "STOPPED"
                Database.kv_set("inference_servers", proc_id, rec, "default-org")
        return healthy

    @classmethod
    def stop_local_server(cls, process_id: str) -> bool:
        import os
        import signal
        from .database import Database

        with cls._process_lock:
            for engine, (proc, record) in list(cls._managed_processes.items()):
                if record["process_id"] == process_id:
                    cls._stop_child(proc)
                    del cls._managed_processes[engine]
                    Database.save_provider_resource("inference", process_id, "default-org", {**record, "status": "STOPPED"})
                    return True

        rec = Database.kv_get("inference_servers", process_id, "default-org")
        stopped = False
        if isinstance(rec, dict) and rec.get("status") == "RUNNING" and rec.get("pid"):
            pid = int(rec["pid"])
            if cls._is_expected_inference_pid(pid, str(rec.get("engine") or "")):
                try:
                    os.kill(pid, signal.SIGTERM)
                    stopped = True
                except OSError:
                    stopped = False
        if isinstance(rec, dict):
            rec["status"] = "STOPPED"
            Database.kv_set("inference_servers", process_id, rec, "default-org")
        return stopped

    @classmethod
    def resolve_endpoint(cls, engine: str) -> str:
        key = (engine or "").strip().lower()
        engines = cls.probe_engines()
        if key not in engines:
            raise ValueError(f"Unsupported inference engine '{engine}'; expected one of {list(engines.keys())}")
        endpoint = engines[key].get("endpoint")
        if not endpoint:
            raise RuntimeError(f"Inference engine '{key}' is not configured with a live runtime endpoint")
        return endpoint

    @classmethod
    def _resolve_api_key(cls, engine: str, api_key: Optional[str] = None) -> str:
        import os

        key = (api_key or "").strip()
        if key:
            return key
        env_prefix = engine.strip().upper().replace(".", "_")
        return (
            os.getenv(f"FERELD_{env_prefix}_API_KEY", "").strip()
            or os.getenv("FERELD_INFERENCE_API_KEY", "").strip()
        )

    @classmethod
    def _build_chat_request(
        cls,
        *,
        engine: str,
        request_body: Dict[str, Any],
        api_key: Optional[str] = None,
    ):
        import json
        import urllib.request

        endpoint = cls.resolve_endpoint(engine).rstrip("/")
        url = f"{endpoint}/chat/completions"
        headers = {"Content-Type": "application/json"}
        tok = cls._resolve_api_key(engine, api_key)
        if tok:
            headers["Authorization"] = f"Bearer {tok}"
        return urllib.request.Request(
            url,
            data=json.dumps(request_body).encode("utf-8"),
            headers=headers,
            method="POST",
        )

    @classmethod
    def forward_chat_completion(
        cls,
        *,
        org_id: str,
        engine: str,
        request_body: Dict[str, Any],
        api_key: Optional[str] = None,
        timeout: float = 30.0,
    ) -> Dict[str, Any]:
        """Forwards an OpenAI-compatible chat completion to a live inference engine and meters token usage."""
        import json
        import urllib.error
        import urllib.request

        req = cls._build_chat_request(engine=engine, request_body=request_body, api_key=api_key)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(req, timeout=timeout) as resp:
                result = json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:512]
            raise RuntimeError(f"Inference upstream HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Inference upstream connection error: {exc.reason}") from exc
        usage = result.get("usage") or {}
        prompt_toks = int(usage.get("prompt_tokens") or 0)
        comp_toks = int(usage.get("completion_tokens") or 0)
        model_name = str(result.get("model") or request_body.get("model") or engine)
        if prompt_toks or comp_toks:
            InferenceMeter.record_token_usage(
                org_id=org_id,
                model_id=model_name,
                prompt_tokens=prompt_toks,
                completion_tokens=comp_toks,
            )
        return result

    @classmethod
    def stream_chat_completion(
        cls,
        *,
        org_id: str,
        engine: str,
        request_body: Dict[str, Any],
        api_key: Optional[str] = None,
        timeout: float = 60.0,
    ):
        """Streams SSE chat completion chunks from a live inference engine and meters final usage."""
        import json
        import urllib.error
        import urllib.request

        body = {**request_body, "stream": True}
        body.setdefault("stream_options", {"include_usage": True})
        req = cls._build_chat_request(engine=engine, request_body=body, api_key=api_key)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        prompt_toks = 0
        comp_toks = 0
        model_name = str(request_body.get("model") or engine)
        started = time.monotonic()
        ttft_ms = 0.0
        try:
            with opener.open(req, timeout=timeout) as resp:
                for raw_line in resp:
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line.startswith("data:") and line != "data: [DONE]":
                        try:
                            chunk = json.loads(line[5:].strip())
                            if not ttft_ms and any(
                                (choice.get("delta") or {}).get("content") for choice in chunk.get("choices", [])
                            ):
                                ttft_ms = (time.monotonic() - started) * 1000
                            if chunk.get("model"):
                                model_name = str(chunk["model"])
                            usage = chunk.get("usage") or {}
                            if usage:
                                prompt_toks = int(usage.get("prompt_tokens") or prompt_toks)
                                comp_toks = int(usage.get("completion_tokens") or comp_toks)
                        except (ValueError, TypeError, AttributeError):
                            pass
                    yield raw_line
        except urllib.error.HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:512]
            raise RuntimeError(f"Inference upstream HTTP {exc.code}: {detail}") from exc
        except urllib.error.URLError as exc:
            raise RuntimeError(f"Inference upstream connection error: {exc.reason}") from exc
        finally:
            if prompt_toks or comp_toks:
                InferenceMeter.record_token_usage(
                    org_id=org_id,
                    model_id=model_name,
                    prompt_tokens=prompt_toks,
                    completion_tokens=comp_toks,
                    ttft_ms=ttft_ms,
                )


class BrowserSandboxRunner:
    """
    Isolated headless browser automation session builder with SSRF & scheme guards.
    """

    @staticmethod
    def _assert_public_ip(ip_str: str) -> None:
        import ipaddress

        ip = ipaddress.ip_address(ip_str)
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"Blocked non-public IP for browser sandbox: {ip_str}")

    @classmethod
    def validate_target_url(cls, url: str, strict_dns: bool = False) -> str:
        import ipaddress
        import socket
        from urllib.parse import urlparse

        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"Unsupported browser URL: {url}")
        host = parsed.hostname.lower().rstrip(".")
        if (
            host in ("localhost", "127.0.0.1", "::1", "0.0.0.0", "metadata.google.internal")
            or host.endswith(".local")
            or host.endswith(".internal")
            or host.endswith(".localhost")
        ):
            raise ValueError(f"Blocked internal browser target: {host}")
        is_literal_ip = False
        try:
            ipaddress.ip_address(host)
            is_literal_ip = True
            cls._assert_public_ip(host)
        except ValueError as exc:
            if "Blocked" in str(exc):
                raise
        if not is_literal_ip:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            try:
                infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
            except socket.gaierror as exc:
                if strict_dns:
                    raise ValueError(f"Browser DNS resolution failed for '{host}': {exc}") from exc
                infos = []
            for info in infos:
                addr = info[4][0]
                cls._assert_public_ip(addr)
        return url

    @classmethod
    def create_session_spec(
        cls,
        org_id: str,
        workspace_id: str,
        target_url: str,
        runtime: str = "gvisor",
        timeout_seconds: int = 120,
        allowed_domains: Optional[List[str]] = None,
    ) -> Dict[str, Any]:
        safe_url = cls.validate_target_url(target_url)
        if runtime not in ("gvisor", "kata", "firecracker"):
            raise ValueError(f"Browser sandbox requires isolated runtime, got '{runtime}'")
        clean_domains = [d.strip().lower().lstrip(".") for d in (allowed_domains or []) if d and d.strip()]
        return {
            "session_id": f"brw_{uuid.uuid4().hex[:12]}",
            "org_id": org_id or "default-org",
            "workspace_id": workspace_id,
            "target_url": safe_url,
            "runtime": runtime,
            "network_egress": "controlled-https-only",
            "allowed_domains": clean_domains,
            "block_private_dns_and_redirects": True,
            "execution_boundary": "isolated_sandbox_container",
            "headless": True,
            "timeout_seconds": max(5, min(int(timeout_seconds), 900)),
            "chromium_flags": ["--no-sandbox", "--disable-dev-shm-usage", "--headless=new"],
        }

    @staticmethod
    def _resolve_isolated_docker_runtime(runtime: str) -> str:
        import json
        import shutil
        import subprocess

        docker_bin = shutil.which("docker")
        if not docker_bin:
            raise RuntimeError(f"Isolation policy fail-closed: Docker CLI unavailable for '{runtime}' browser sandbox")
        info_proc = subprocess.run(
            [docker_bin, "info", "--format", "{{json .Runtimes}}"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if info_proc.returncode != 0:
            raise RuntimeError("Isolation policy fail-closed: Docker daemon unreachable for browser sandbox")
        try:
            runtimes = json.loads((info_proc.stdout or "").strip() or "{}")
        except json.JSONDecodeError as exc:
            raise RuntimeError("Isolation policy fail-closed: failed to inspect Docker runtimes") from exc

        if runtime == "gvisor":
            if "runsc" not in runtimes:
                raise RuntimeError("Isolation policy fail-closed: gVisor ('runsc') runtime is not available on this host")
            return "runsc"
        if runtime == "kata":
            for candidate in ("kata", "kata-runtime"):
                if candidate in runtimes:
                    return candidate
            raise RuntimeError("Isolation policy fail-closed: Kata ('kata'/'kata-runtime') runtime is not available on this host")
        if runtime == "firecracker":
            if "firecracker" in runtimes:
                return "firecracker"
            raise RuntimeError("Isolation policy fail-closed: Firecracker ('firecracker') runtime is not available on this host")
        raise ValueError(f"Unsupported browser sandbox runtime: '{runtime}'")

    @staticmethod
    def _build_sandbox_browser_script(target_url: str, selector: Optional[str], timeout_ms: int, allowed_domains: List[str]) -> str:
        import json

        cfg = json.dumps(
            {
                "target_url": target_url,
                "selector": selector or "body",
                "timeout_ms": int(timeout_ms),
                "allowed_domains": allowed_domains,
            }
        )
        return (
            "import ipaddress, json, socket, sys\n"
            "from urllib.parse import urljoin, urlparse\n"
            "from playwright.sync_api import sync_playwright\n"
            f"CFG = json.loads({cfg!r})\n"
            "def _check_url(u):\n"
            "    p = urlparse(u)\n"
            "    if p.scheme not in ('http', 'https') or not p.hostname:\n"
            "        raise ValueError(f'Blocked scheme/host: {u}')\n"
            "    h = p.hostname.lower().rstrip('.')\n"
            "    if h in ('localhost', '127.0.0.1', '::1', '0.0.0.0', 'metadata.google.internal') or h.endswith('.local') or h.endswith('.internal') or h.endswith('.localhost'):\n"
            "        raise ValueError(f'Blocked internal host: {h}')\n"
            "    if CFG['allowed_domains'] and not any(h == d or h.endswith('.' + d) for d in CFG['allowed_domains']):\n"
            "        raise ValueError(f'Blocked by egress allowlist: {h}')\n"
            "    port = p.port or (443 if p.scheme == 'https' else 80)\n"
            "    for info in socket.getaddrinfo(h, port, type=socket.SOCK_STREAM):\n"
            "        ip = ipaddress.ip_address(info[4][0])\n"
            "        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_multicast or ip.is_unspecified:\n"
            "            raise ValueError(f'Blocked non-public DNS IP {ip} for {h}')\n"
            "_check_url(CFG['target_url'])\n"
            "with sync_playwright() as pw:\n"
            "    browser = pw.chromium.launch(headless=True, args=['--no-sandbox', '--disable-dev-shm-usage', '--headless=new'])\n"
            "    try:\n"
            "        ctx = browser.new_context()\n"
            "        page = ctx.new_page()\n"
            "        def _guard(route):\n"
            "            req_url = route.request.url\n"
            "            _check_url(req_url)\n"
            "            resp = route.fetch(max_redirects=0)\n"
            "            if 300 <= resp.status < 400:\n"
            "                loc = resp.headers.get('location') or resp.headers.get('Location')\n"
            "                if loc:\n"
            "                    _check_url(urljoin(req_url, loc))\n"
            "            route.fulfill(response=resp)\n"
            "        page.route('**/*', _guard)\n"
            "        r = page.goto(CFG['target_url'], wait_until='domcontentloaded', timeout=CFG['timeout_ms'])\n"
            "        print(json.dumps({'http_status': r.status if r else None, 'title': page.title(), 'content_excerpt': (page.text_content(CFG['selector'], timeout=CFG['timeout_ms']) or '').strip()[:512]}))\n"
            "    finally:\n"
            "        browser.close()\n"
        )

    @classmethod
    def execute_session(
        cls,
        org_id: str,
        workspace_id: str,
        target_url: str,
        runtime: str = "gvisor",
        timeout_seconds: int = 30,
        selector: Optional[str] = None,
        allowed_domains: Optional[List[str]] = None,
        network_mode: str = "restricted",
    ) -> Dict[str, Any]:
        """
        Executes browser navigation strictly outside the control-plane process inside a verified
        gVisor/Kata/Firecracker container with container-level network egress, DNS, and redirect guards.
        """
        import json
        import os
        import shutil
        import subprocess

        cls.validate_target_url(target_url, strict_dns=True)
        spec = cls.create_session_spec(
            org_id=org_id,
            workspace_id=workspace_id,
            target_url=target_url,
            runtime=runtime,
            timeout_seconds=timeout_seconds,
            allowed_domains=allowed_domains,
        )
        isolated_runtime = cls._resolve_isolated_docker_runtime(spec["runtime"])
        docker_bin = shutil.which("docker") or "docker"
        image = os.getenv("FERELD_BROWSER_SANDBOX_IMAGE", "mcr.microsoft.com/playwright/python:v1.50.0-noble").strip()
        script = cls._build_sandbox_browser_script(
            spec["target_url"],
            selector,
            spec["timeout_seconds"] * 1000,
            spec["allowed_domains"],
        )
        net_flags: List[str] = []
        mode = (network_mode or "restricted").strip().lower()
        if mode == "none":
            net_flags.append("--network=none")
        elif mode == "restricted":
            egress_net = os.getenv("FERELD_BROWSER_EGRESS_NETWORK", "").strip()
            egress_proxy = os.getenv("FERELD_BROWSER_EGRESS_PROXY", "").strip()
            allow_unfiltered = os.getenv("FERELD_ALLOW_UNFILTERED_SANDBOX_EGRESS", "").strip() == "1"
            if not allow_unfiltered:
                if not egress_net or not egress_proxy:
                    raise RuntimeError(
                        "Isolation policy fail-closed: genuine network-level egress policy required "
                        "(configure --internal FERELD_BROWSER_EGRESS_NETWORK + FERELD_BROWSER_EGRESS_PROXY, or network_mode='none')"
                    )
                net_chk = subprocess.run(
                    [docker_bin, "network", "inspect", egress_net, "--format", "{{.Internal}}"],
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=10,
                )
                if net_chk.returncode != 0 or (net_chk.stdout or "").strip().lower() != "true":
                    raise RuntimeError(
                        f"Isolation policy fail-closed: Docker network '{egress_net}' must be created with --internal "
                        "so the browser sandbox has zero direct kernel/bridge egress"
                    )
            if egress_net:
                net_flags.append(f"--network={egress_net}")
            if egress_proxy:
                net_flags.extend(["-e", f"HTTP_PROXY={egress_proxy}", "-e", f"HTTPS_PROXY={egress_proxy}"])
        else:
            raise ValueError(f"Unsupported browser network_mode '{network_mode}'; use 'none' or 'restricted'")

        cmd = [
            docker_bin,
            "run",
            "--rm",
            f"--name=om-brw-{spec['session_id']}",
            f"--runtime={isolated_runtime}",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges:true",
            "--read-only",
            "--tmpfs=/tmp:rw,noexec,nosuid,size=256m",
            "--user=65534:65534",
            "--memory=512m",
            "--cpus=1.0",
            "--pids-limit=128",
            *net_flags,
            image,
            "python",
            "-c",
            script,
        ]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            check=False,
            timeout=spec["timeout_seconds"] + 15,
        )
        if proc.returncode != 0:
            raise RuntimeError(f"Isolated browser sandbox failed ({isolated_runtime}): {(proc.stderr or proc.stdout).strip()}")
        payload = json.loads((proc.stdout or "").strip().splitlines()[-1])
        return {
            "status": "COMPLETED",
            "isolated_runtime": isolated_runtime,
            "session": spec,
            "http_status": payload.get("http_status"),
            "title": payload.get("title"),
            "content_excerpt": payload.get("content_excerpt", ""),
        }
