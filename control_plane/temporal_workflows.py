"""Deterministic workflow and activity definitions loaded by the Temporal worker."""
import asyncio
from datetime import timedelta
from typing import Any, Dict, List

from temporalio import activity, workflow
from temporalio.common import RetryPolicy


@activity.defn
async def execute_fereld_step_activity(step: Dict[str, Any]) -> Dict[str, Any]:
    """Executes a real Fereld workload step inside a Temporal activity and propagates failures."""
    action = step.get("action")
    if action == "http_check":
        import urllib.request
        from urllib.parse import urlparse

        url = str(step.get("url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError("http_check requires a valid http/https url")
        timeout = float(step.get("timeout", 10.0))

        def _fetch() -> int:
            if parsed.hostname in ("127.0.0.1", "localhost", "::1"):
                opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
                with opener.open(url, timeout=timeout) as resp:
                    return int(resp.status)
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                return int(resp.status)

        status_code = await asyncio.to_thread(_fetch)
        if not 200 <= status_code < 300:
            raise RuntimeError(f"http_check failed with status {status_code}")
        return {"action": "http_check", "url": url, "status_code": status_code, "status": "COMPLETED"}

    if action == "run_task":
        import time
        import uuid
        from .database import Database
        from .db_backend import get_db

        org_id = str(step.get("org_id") or "default-org")
        app_name = str(step.get("app_name") or "temporal-workload")
        function_name = str(step.get("function_name") or "task")
        image = str(step.get("image") or "python:3.10-slim")
        payload_b64 = str(step.get("payload_b64") or "")
        if not payload_b64:
            raise ValueError("run_task requires non-empty payload_b64")
        timeout_s = int(step.get("timeout") or 120)
        task_id = str(step.get("task_id") or uuid.uuid4())
        now = time.time()

        Database.save_task({
            "task_id": task_id,
            "org_id": org_id,
            "app_name": app_name,
            "function_name": function_name,
            "image": image,
            "payload_b64": payload_b64,
            "timeout": timeout_s,
            "region": step.get("region"),
            "status": "QUEUED",
            "created_at": now,
        })

        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            conn = get_db()
            cur = conn.cursor()
            try:
                cur.execute("SELECT * FROM tasks WHERE task_id = ? AND org_id = ?", (task_id, org_id))
                row = cur.fetchone()
                current = Database._hydrate_task_row(row) if row is not None else None
            finally:
                cur.close()
                conn.close()
            if current is None:
                raise RuntimeError(f"Fereld task {task_id} disappeared")
            if current["status"] == "COMPLETED":
                return {
                    "action": "run_task",
                    "task_id": task_id,
                    "status": "COMPLETED",
                    "result_json": current.get("result_json"),
                }
            if current["status"] in ("FAILED", "CANCELLED", "DEAD_LETTERED"):
                raise RuntimeError(f"Fereld task {task_id} failed: {current.get('error') or current['status']}")
            await asyncio.sleep(0.05)
        raise TimeoutError(f"Fereld task {task_id} timed out after {timeout_s}s")

    raise ValueError(f"Unsupported Temporal activity action: {action!r}")


@workflow.defn
class FereldTimerWorkflow:
    @workflow.run
    async def run(self, durations: List[int]) -> List[int]:
        for seconds in durations:
            await asyncio.sleep(seconds)
        return durations


@workflow.defn
class FereldWorkloadWorkflow:
    @workflow.run
    async def run(self, steps: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        results: List[Dict[str, Any]] = []
        for step in steps:
            if step.get("action") == "sleep":
                await asyncio.sleep(int(step["seconds"]))
                results.append({"action": "sleep", "seconds": int(step["seconds"]), "status": "COMPLETED"})
            else:
                res = await workflow.execute_activity(
                    execute_fereld_step_activity,
                    step,
                    start_to_close_timeout=timedelta(seconds=int(step.get("timeout") or 300)),
                    retry_policy=RetryPolicy(maximum_attempts=int(step.get("max_attempts") or 3)),
                )
                results.append(res)
        return results


async def main() -> None:
    import signal
    from .agent_platform import TemporalWorkflowAdapter

    worker = await TemporalWorkflowAdapter.create_temporal_worker()
    shutdown = asyncio.Event()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(signum, shutdown.set)
    async with worker:
        await shutdown.wait()


if __name__ == "__main__":
    asyncio.run(main())
