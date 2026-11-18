"""
OpenModal Example 55: Live Two-Worker Loss & Bounded Recovery Demo.

Connects two real workers pinned to an isolated region ("recovery-demo"),
submits a remote function that reports its worker hostname and PID, terminates
the first worker while the task is RUNNING, and verifies the control plane
recovers the task onto the second worker and returns its result.
"""

import json
import os
import subprocess
import sys
import time
import urllib.request
import uuid

import openmodal
from openmodal.config import config

REGION = f"recovery-demo-{uuid.uuid4().hex[:6]}"
app = openmodal.App(name="worker-loss-recovery-demo")


@app.function(region=REGION, image="python:3.10-slim", timeout=90)
def resilient_job(wait_seconds: float = 3.0) -> dict:
    import os
    import platform
    import time

    time.sleep(wait_seconds)
    return {
        "status": "COMPLETED",
        "container_host": platform.node(),
        "pid": os.getpid(),
    }


def _fetch_task(task_id: str) -> dict:
    req = urllib.request.Request(
        f"{config.control_plane_url}/v1/tasks/{task_id}",
        headers={"Authorization": f"Bearer {config.api_key}"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _spawn_worker(region: str, log_file: str) -> subprocess.Popen:
    worker_script = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "agent", "worker.py"))
    cmd = [
        sys.executable,
        "-u",
        worker_script,
        "--server",
        config.control_plane_url,
        "--region",
        region,
        "--max-containers",
        "1",
    ]
    tok = os.environ.get("OPENMODAL_CLUSTER_TOKEN", "")
    if tok:
        cmd.extend(["--token", tok])
    fh = open(log_file, "w")
    return subprocess.Popen(cmd, stdout=fh, stderr=subprocess.STDOUT)


def main():
    print("=" * 70)
    print(f"OpenModal Example 55: Two-Worker Loss Recovery Demo (region={REGION})")
    print("=" * 70)

    log_a = f"/tmp/openmodal_recovery_a_{REGION}.log"
    log_b = f"/tmp/openmodal_recovery_b_{REGION}.log"
    worker_a = _spawn_worker(REGION, log_a)
    worker_b = None

    def _list_region_workers():
        req = urllib.request.Request(
            f"{config.control_plane_url}/api/status",
            headers={"Authorization": f"Bearer {config.api_key}"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return [w for w in data.get("workers", []) if w.get("region") == REGION]

    try:
        wid_to_proc = {}
        deadline = time.time() + 15
        while time.time() < deadline:
            workers = _list_region_workers()
            if workers:
                wid_to_proc[workers[0]["worker_id"]] = worker_a
                break
            time.sleep(0.3)
        else:
            raise RuntimeError("Timed out waiting for worker-a to join the control plane")

        worker_b = _spawn_worker(REGION, log_b)
        deadline = time.time() + 15
        while time.time() < deadline:
            workers = _list_region_workers()
            new_wids = [w["worker_id"] for w in workers if w["worker_id"] not in wid_to_proc]
            if new_wids:
                wid_to_proc[new_wids[0]] = worker_b
                print(f"Connected 2 workers in region {REGION}: {list(wid_to_proc.keys())}")
                break
            time.sleep(0.3)
        else:
            raise RuntimeError("Timed out waiting for worker-b to join the control plane")

        print("Submitting resilient_job(wait_seconds=4.0)...")
        call = resilient_job.spawn(4.0)
        print(f"Task submitted: {call.task_id}")

        assigned_worker = None
        wait_deadline = time.time() + 30
        while time.time() < wait_deadline:
            snap = _fetch_task(call.task_id)
            if snap.get("status") == "RUNNING" and snap.get("worker_id"):
                assigned_worker = snap["worker_id"]
                print(f"Task RUNNING on worker {assigned_worker}; killing owning worker now...")
                break
            if snap.get("status") in ("COMPLETED", "FAILED"):
                raise RuntimeError(f"Task finished before worker loss could be induced: {snap}")
            time.sleep(0.2)

        if not assigned_worker:
            raise RuntimeError("Task did not enter RUNNING state before timeout")

        target_proc = wid_to_proc[assigned_worker]
        target_proc.kill()
        target_proc.wait(timeout=5)
        print(f"Killed owning worker ({assigned_worker}). Awaiting re-dispatch to survivor...")

        result = call.get(timeout=90)
        final_snap = _fetch_task(call.task_id)
        print(f"Task recovered and completed: result={result}")
        print(f"Control plane final worker_id={final_snap.get('worker_id')}, status={final_snap.get('status')}")
        assert result["status"] == "COMPLETED"
        assert final_snap.get("worker_id") != assigned_worker, "Task must finish on the surviving worker"
        print("Two-worker loss recovery demo PASSED!")
    finally:
        for proc in (worker_a, worker_b):
            if proc and proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
        for path in (log_a, log_b):
            if os.path.exists(path):
                os.remove(path)


if __name__ == "__main__":
    main()
