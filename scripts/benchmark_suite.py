"""Reproducible local performance benchmark suite for OpenModal."""
from __future__ import annotations

import json
import os
import shutil
import socket
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.request
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import List


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _percentile(values: List[float], pct: float) -> float:
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int((pct / 100.0) * len(ordered))))
    return ordered[idx]


def _wait_ready(proc: subprocess.Popen[str], port: int, timeout: float = 25.0) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            out = proc.stdout.read() if proc.stdout else ""
            raise RuntimeError(f"Control plane on port {port} exited early ({proc.returncode}):\n{out}")
        try:
            with opener.open(f"http://127.0.0.1:{port}/health/ready", timeout=2) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.05)
    raise RuntimeError(f"Control plane on port {port} never became ready within {timeout}s")


def main() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    api_key = f"om_bench_{uuid.uuid4().hex}"
    cluster_token = f"om_cluster_{uuid.uuid4().hex}"
    pg_url = (
        os.getenv("OPENMODAL_TEST_POSTGRES_URL")
        or os.getenv("OPENMODAL_POSTGRES_TEST_URL")
        or os.getenv("OPENMODAL_DATABASE_URL")
        or ""
    ).strip()

    with tempfile.TemporaryDirectory() as tmpdir:
        p1 = _free_port()
        p2 = _free_port()
        env = {
            **os.environ,
            "PYTHONPATH": f"{repo_root}{os.pathsep}{repo_root / 'sdk'}",
            "OPENMODAL_DB_PATH": str(Path(tmpdir) / "bench.db"),
            "OPENMODAL_DATABASE_URL": pg_url,
            "OPENMODAL_API_KEY": api_key,
            "OPENMODAL_CLUSTER_TOKEN": cluster_token,
            "OPENMODAL_HOST": "127.0.0.1",
            "no_proxy": "127.0.0.1,localhost",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cp1 = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(p1)],
            cwd=str(repo_root),
            env={**env, "OPENMODAL_PORT": str(p1)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        cp2 = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(p2)],
            cwd=str(repo_root),
            env={**env, "OPENMODAL_PORT": str(p2)},
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            _wait_ready(cp1, p1, timeout=25.0)
            _wait_ready(cp2, p2, timeout=25.0)

            # 1. Concurrent task/DAG workflow submission under load (8 concurrent clients, 100 submissions)
            def _submit_one(idx: int) -> float:
                body = json.dumps(
                    {"workflow_name": f"bench-dag-{idx}", "steps": [{"step_id": "s1", "action": "noop"}]}
                ).encode("utf-8")
                req = urllib.request.Request(
                    f"http://127.0.0.1:{p1}/v1/workflows/dag",
                    data=body,
                    headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
                    method="POST",
                )
                t0 = time.perf_counter()
                with opener.open(req, timeout=10) as r:
                    r.read()
                    assert r.status == 200
                return (time.perf_counter() - t0) * 1000.0

            t_load0 = time.perf_counter()
            with ThreadPoolExecutor(max_workers=8) as pool:
                latencies_ms = list(pool.map(_submit_one, range(100)))
            total_s = time.perf_counter() - t_load0

            p50 = statistics.median(latencies_ms)
            p95 = _percentile(latencies_ms, 95.0)
            p99 = _percentile(latencies_ms, 99.0)
            print(
                f"Concurrent Task Submission (100 reqs @ 8 workers, backend={'postgres' if pg_url else 'sqlite'}): "
                f"p50={p50:.2f}ms p95={p95:.2f}ms p99={p99:.2f}ms throughput={100.0 / total_s:.1f} req/s"
            )

            # 2. Automatic multi-node HA leadership takeover benchmark using the REAL production `scheduler_leader` lease
            def _get_ha_status(port: int) -> dict:
                req_ha = urllib.request.Request(
                    f"http://127.0.0.1:{port}/v1/cluster/ha/status",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                with opener.open(req_ha, timeout=5) as r:
                    return json.loads(r.read().decode("utf-8"))

            leader_wait_deadline = time.monotonic() + 10.0
            ha1 = {}
            while time.monotonic() < leader_wait_deadline:
                ha1 = _get_ha_status(p1)
                if (ha1.get("scheduler_lease") or {}).get("holder_id"):
                    break
                time.sleep(0.1)
            lead1 = ha1.get("scheduler_lease") or {}
            holder1 = lead1.get("holder_id")
            tok1 = int(lead1.get("fencing_token") or 0)
            assert holder1, f"Expected active scheduler_leader holder on cp1, got {ha1}"

            # Pick whichever control plane currently holds leadership and terminate it under active load
            cp1_node = ha1.get("current_node_id")
            victim_proc, survivor_proc, survivor_port = (cp1, cp2, p2) if holder1 == cp1_node else (cp2, cp1, p1)

            t_take0 = time.perf_counter()
            victim_proc.terminate()
            victim_proc.wait(timeout=10)
            takeover_deadline = time.monotonic() + 25.0
            tok2 = tok1
            holder2 = holder1
            while time.monotonic() < takeover_deadline:
                ha_surv = _get_ha_status(survivor_port)
                lead2 = ha_surv.get("scheduler_lease") or {}
                if lead2.get("holder_id") and lead2.get("holder_id") != holder1 and int(lead2.get("fencing_token") or 0) > tok1:
                    holder2 = lead2["holder_id"]
                    tok2 = int(lead2["fencing_token"])
                    break
                time.sleep(0.1)
            else:
                raise RuntimeError("Automatic production scheduler_leader takeover did not complete within 25s")
            takeover_s = time.perf_counter() - t_take0
            print(f"Automatic Production scheduler_leader Takeover: {takeover_s:.3f}s ({holder1} fence={tok1} -> {holder2} fence={tok2}, target < 30.0s)")
        finally:
            for proc in (cp1, cp2):
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                if proc.stdout:
                    proc.stdout.close()

    if shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0:
        print("Docker runtime reachable for benchmark suite.")


if __name__ == "__main__":
    main()
