"""
Phase 8 & 9 — Inference Token Metering, Artifact Integrity, Agent Workspaces, Checkpoints & Approval Gates.
"""

from __future__ import annotations

import hashlib
import hmac
import json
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

        now = time.time()
        new_status = "APPROVED" if approved else "REJECTED"
        plain_token: Optional[str] = None
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM approval_gates WHERE gate_id = ? AND org_id = ? AND status = 'PENDING'",
                (gate_id, org_id),
            )
            row = cur.fetchone()
            if not row:
                raise ValueError("Pending approval gate not found")
            stored = json.loads(row["payload_json"] or "{}")
            meta = stored.setdefault("_meta", {})
            if approved:
                plain_token = f"omappr_{secrets.token_urlsafe(24)}"
                meta["token_hash"] = hashlib.sha256(plain_token.encode("utf-8")).hexdigest()
                meta["expires_at"] = now + max(1.0, float(ttl_seconds))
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
        now = time.time()
        expected_hash = cls._canonical_action_hash(action_name, payload)
        presented_tok_hash = hashlib.sha256(str(approval_token).encode("utf-8")).hexdigest()
        with db_transaction(immediate=True) as (conn, cur):
            cur.execute(
                "SELECT * FROM approval_gates WHERE gate_id = ? AND org_id = ?",
                (gate_id, org_id),
            )
            row = cur.fetchone()
            if not row:
                raise PermissionError("Approval gate not found for organization")
            if row["status"] != "APPROVED":
                raise PermissionError(f"Approval gate is not usable (status={row['status']})")
            if row["action_name"] != action_name:
                raise PermissionError("Approval gate action mismatch")
            stored = json.loads(row["payload_json"] or "{}")
            meta = stored.get("_meta") or {}
            if float(meta.get("expires_at") or 0) < now:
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

    @classmethod
    async def execute_workflow(
        cls,
        *,
        org_id: str,
        workflow_name: str,
        steps: List[Dict[str, Any]],
        task_queue: str = "openmodal-workflows",
        namespace: str = "default",
        address: Optional[str] = None,
        require_temporal: bool = False,
        payload: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        Executes a workflow on a real Temporal server when `temporalio` + `address` are available;
        if `require_temporal=True`, fails closed instead of falling back to PersistentWorkflowEngine.
        """
        import os

        target_addr = (address or os.getenv("OPENMODAL_TEMPORAL_ADDRESS", "")).strip()
        if cls.is_temporal_available() and target_addr:
            from temporalio.client import Client
            from .database import Database

            wf_id = f"om-wf-{uuid.uuid4().hex[:12]}"
            client = await Client.connect(target_addr, namespace=namespace)
            handle = await client.start_workflow(
                workflow_name,
                {"org_id": org_id, "steps": steps, "payload": payload or {}},
                id=wf_id,
                task_queue=task_queue,
            )
            Database.kv_set(
                "temporal_workflows",
                handle.id,
                {"org_id": org_id, "workflow_name": workflow_name, "namespace": namespace, "task_queue": task_queue},
                org_id,
            )
            return {
                "backend": "temporal",
                "org_id": org_id,
                "workflow_id": handle.id,
                "run_id": handle.result_run_id,
                "namespace": namespace,
                "task_queue": task_queue,
                "status": "STARTED",
            }
        if require_temporal:
            reason = "temporalio SDK not installed" if not cls.is_temporal_available() else "OPENMODAL_TEMPORAL_ADDRESS not configured"
            raise RuntimeError(f"Temporal execution required but unavailable: {reason}")
        from .durable_scheduler import PersistentWorkflowEngine

        dag_run = PersistentWorkflowEngine.create_run(
            org_id=org_id,
            workflow_name=workflow_name,
            steps=steps,
            payload=payload,
        )
        return {
            "backend": "persistent_local_dag", **dag_run}

    @classmethod
    async def create_temporal_worker(
        cls,
        *,
        address: str = "127.0.0.1:7233",
        namespace: str = "default",
        task_queue: str = "openmodal-workflows",
    ) -> Any:
        """Creates a real `temporalio.worker.Worker` with OpenModal workflow & activity definitions."""
        if not cls.is_temporal_available():
            raise RuntimeError("temporalio SDK is not installed; install temporalio to run Temporal workers")
        from temporalio import activity, workflow
        from temporalio.client import Client
        from temporalio.worker import Worker

        @activity.defn(name="execute_openmodal_step")
        async def execute_openmodal_step(step: Dict[str, Any]) -> Dict[str, Any]:
            return await cls._execute_step_real(step)

        @workflow.defn(name="OpenModalDagWorkflow")
        class OpenModalDagWorkflow:
            @workflow.run
            async def run(self, params: Dict[str, Any]) -> Dict[str, Any]:
                results = []
                for step in params.get("steps") or []:
                    res = await workflow.execute_activity(
                        execute_openmodal_step,
                        step,
                        start_to_close_timeout=__import__("datetime").timedelta(seconds=60),
                    )
                    results.append(res)
                return {"org_id": params.get("org_id"), "status": "COMPLETED", "results": results}

        client = await Client.connect(address, namespace=namespace)
        return Worker(
            client,
            task_queue=task_queue,
            workflows=[OpenModalDagWorkflow],
            activities=[execute_openmodal_step],
        )

    @staticmethod
    async def _execute_step_real(step: Dict[str, Any]) -> Dict[str, Any]:
        """Executes a workflow step safely via OpenModal's isolated worker queue or DAG engine (never host shell)."""
        from .database import Database

        step_name = str(step.get("name") or step.get("id") or "step")
        if step.get("fail"):
            raise RuntimeError(f"Step '{step_name}' failed: {step.get('error') or 'explicit failure'}")

        if step.get("command") or step.get("function_name") or step.get("app_name"):
            tid = f"wf-task-{uuid.uuid4().hex[:10]}"
            Database.save_task({
                "task_id": tid,
                "app_name": str(step.get("app_name") or "workflow"),
                "function_name": str(step.get("function_name") or step_name),
                "image": str(step.get("image") or "python:3.10-slim"),
                "org_id": str(step.get("org_id") or "default-org"),
                "region": str(step.get("region") or "local"),
                "payload_b64": str(step.get("payload_b64") or ""),
                "status": "QUEUED",
            })
            return {"step": step_name, "status": "QUEUED", "task_id": tid}

        from .durable_scheduler import PersistentWorkflowEngine
        run = PersistentWorkflowEngine.create_run(
            org_id=str(step.get("org_id") or "default-org"),
            workflow_name=f"activity-{step_name}",
            steps=[{"step_id": step_name, "action": str(step.get("action") or step_name), "name": step_name, "payload": step.get("payload") or {}}],
            payload=step.get("payload") or {},
        )
        return {"step": step_name, "status": "COMPLETED", "run_id": run.get("run_id")}

    @classmethod
    async def get_workflow_status(
        cls,
        workflow_id: str,
        *,
        org_id: str = "default-org",
        namespace: str = "default",
        address: Optional[str] = None,
    ) -> Dict[str, Any]:
        import os
        from .database import Database

        if not Database.kv_get("temporal_workflows", workflow_id, org_id):
            raise PermissionError("Temporal workflow not found for organization")
        target_addr = (address or os.getenv("OPENMODAL_TEMPORAL_ADDRESS", "")).strip()
        if not (cls.is_temporal_available() and target_addr):
            raise RuntimeError("Temporal server is not configured or temporalio is not installed")
        from temporalio.client import Client

        client = await Client.connect(target_addr, namespace=namespace)
        handle = client.get_workflow_handle(workflow_id)
        desc = await handle.describe()
        return {"workflow_id": workflow_id, "org_id": org_id, "status": str(desc.status)}

    @classmethod
    async def cancel_workflow(
        cls,
        workflow_id: str,
        *,
        org_id: str = "default-org",
        namespace: str = "default",
        address: Optional[str] = None,
    ) -> Dict[str, Any]:
        import os
        from .database import Database

        if not Database.kv_get("temporal_workflows", workflow_id, org_id):
            raise PermissionError("Temporal workflow not found for organization")
        target_addr = (address or os.getenv("OPENMODAL_TEMPORAL_ADDRESS", "")).strip()
        if not (cls.is_temporal_available() and target_addr):
            raise RuntimeError("Temporal server is not configured or temporalio is not installed")
        from temporalio.client import Client

        client = await Client.connect(target_addr, namespace=namespace)
        handle = client.get_workflow_handle(workflow_id)
        await handle.cancel()
        return {"workflow_id": workflow_id, "org_id": org_id, "status": "CANCEL_REQUESTED"}


class InferenceEngineAdapter:
    """
    Fail-closed adapter for real vLLM, SGLang, llama.cpp, and Ollama OpenAI-compatible inference servers.
    """

    _managed_processes: Dict[str, Any] = {}
    _runtime_endpoints: Dict[str, str] = {}

    @classmethod
    def probe_engines(cls) -> Dict[str, Dict[str, Any]]:
        import importlib.util
        import os
        import shutil

        return {
            "vllm": {
                "installed": importlib.util.find_spec("vllm") is not None,
                "endpoint": cls._runtime_endpoints.get("vllm") or os.getenv("OPENMODAL_VLLM_URL", "").strip() or None,
            },
            "sglang": {
                "installed": importlib.util.find_spec("sglang") is not None,
                "endpoint": cls._runtime_endpoints.get("sglang") or os.getenv("OPENMODAL_SGLANG_URL", "").strip() or None,
            },
            "llama_cpp": {
                "installed": (importlib.util.find_spec("llama_cpp") is not None) or bool(shutil.which("llama-server")),
                "endpoint": cls._runtime_endpoints.get("llama_cpp") or os.getenv("OPENMODAL_LLAMA_CPP_URL", "").strip() or None,
            },
            "ollama": {
                "installed": bool(shutil.which("ollama")),
                "endpoint": cls._runtime_endpoints.get("ollama") or os.getenv("OPENMODAL_OLLAMA_URL", "").strip() or None,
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
        import os
        from pathlib import Path
        import shutil
        import subprocess
        from .database import Database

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
            env["OLLAMA_HOST"] = f"{host}:{int(port)}"
            cmd = [bin_path, "serve"]
        else:
            raise ValueError(f"Unsupported local inference server engine: {engine}")

        log_root = Path(log_dir) if log_dir else Path("logs")
        log_root.mkdir(parents=True, exist_ok=True)
        log_path = log_root / f"inference_{key}_{int(port)}.log"
        log_fh = open(log_path, "ab")
        proc = subprocess.Popen(cmd, env=env, stdout=log_fh, stderr=subprocess.STDOUT)
        log_fh.close()

        endpoint = f"http://{host}:{int(port)}/v1"
        deadline = time.monotonic() + max(0.1, float(ready_timeout))
        ready = False
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                break
            if cls.check_server_health(endpoint, timeout=1.0):
                ready = True
                break
            time.sleep(0.1)

        if not ready:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:
                proc.kill()
            raise RuntimeError(f"Inference server '{key}' failed readiness at {endpoint} (log={log_path})")

        proc_id = f"{key}:{int(port)}"
        cls._managed_processes[proc_id] = proc
        cls._runtime_endpoints[key] = endpoint
        record = {
            "process_id": proc_id,
            "pid": proc.pid,
            "engine": key,
            "endpoint": endpoint,
            "model_path": model_path,
            "log_path": str(log_path),
            "status": "RUNNING",
            "started_at": time.time(),
        }
        Database.kv_set("inference_servers", proc_id, record, "default-org")
        return record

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
        """Verifies a persisted PID still belongs to an OpenModal-managed inference binary before signaling."""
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
        """Reconciles persisted inference server state after a control-plane restart."""
        import os
        from .database import Database

        recovered: List[Dict[str, Any]] = []
        for proc_id, rec in Database.kv_get_all("inference_servers", "default-org").items():
            if not isinstance(rec, dict) or rec.get("status") != "RUNNING":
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
                cls._runtime_endpoints[str(rec["engine"])] = str(rec["endpoint"])
                recovered.append(rec)
            else:
                rec["status"] = "STOPPED"
                Database.kv_set("inference_servers", proc_id, rec, "default-org")
        return recovered

    @classmethod
    def stop_local_server(cls, process_id: str) -> bool:
        import os
        import signal
        from .database import Database

        proc = cls._managed_processes.pop(process_id, None)
        rec = Database.kv_get("inference_servers", process_id, "default-org")
        stopped = False
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
            stopped = True
        elif isinstance(rec, dict) and rec.get("status") == "RUNNING" and rec.get("pid"):
            pid = int(rec["pid"])
            if cls._is_expected_inference_pid(pid, str(rec.get("engine") or "")):
                try:
                    os.kill(pid, signal.SIGTERM)
                    stopped = True
                except OSError:
                    stopped = False

        if isinstance(rec, dict):
            cls._runtime_endpoints.pop(str(rec.get("engine") or ""), None)
            rec["status"] = "STOPPED"
            Database.kv_set("inference_servers", process_id, rec, "default-org")
        elif ":" in process_id:
            cls._runtime_endpoints.pop(process_id.split(":", 1)[0], None)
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
            os.getenv(f"OPENMODAL_{env_prefix}_API_KEY", "").strip()
            or os.getenv("OPENMODAL_INFERENCE_API_KEY", "").strip()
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
        req = cls._build_chat_request(engine=engine, request_body=body, api_key=api_key)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        prompt_toks = 0
        comp_toks = 0
        model_name = str(request_body.get("model") or engine)
        try:
            with opener.open(req, timeout=timeout) as resp:
                for raw_line in resp:
                    yield raw_line
                    line = raw_line.decode("utf-8", errors="replace").strip()
                    if line.startswith("data:") and line != "data: [DONE]":
                        try:
                            chunk = json.loads(line[5:].strip())
                            if chunk.get("model"):
                                model_name = str(chunk["model"])
                            usage = chunk.get("usage") or {}
                            if usage:
                                prompt_toks = int(usage.get("prompt_tokens") or prompt_toks)
                                comp_toks = int(usage.get("completion_tokens") or comp_toks)
                        except Exception:
                            pass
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
        image = os.getenv("OPENMODAL_BROWSER_SANDBOX_IMAGE", "mcr.microsoft.com/playwright/python:v1.50.0-noble").strip()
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
            egress_net = os.getenv("OPENMODAL_BROWSER_EGRESS_NETWORK", "").strip()
            egress_proxy = os.getenv("OPENMODAL_BROWSER_EGRESS_PROXY", "").strip()
            allow_unfiltered = os.getenv("OPENMODAL_ALLOW_UNFILTERED_SANDBOX_EGRESS", "").strip() == "1"
            if not allow_unfiltered:
                if not egress_net or not egress_proxy:
                    raise RuntimeError(
                        "Isolation policy fail-closed: genuine network-level egress policy required "
                        "(configure --internal OPENMODAL_BROWSER_EGRESS_NETWORK + OPENMODAL_BROWSER_EGRESS_PROXY, or network_mode='none')"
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
