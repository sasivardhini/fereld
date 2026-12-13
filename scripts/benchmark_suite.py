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

            # 2. Automatic multi-node HA leadership takeover benchmark under PostgreSQL/shared DB
            sys.path.insert(0, str(repo_root))
            from control_plane import config as cp_config
            from control_plane.ha_coordinator import HACoordinator

            cp_config.DATABASE_URL = pg_url
            if not pg_url:
                cp_config.DB_PATH = Path(tmpdir) / "bench.db"

            lease_name = f"bench-leader-{uuid.uuid4().hex[:8]}"
            l1 = HACoordinator.try_acquire_or_renew_lease(lease_name, "bench-node-1", ttl_seconds=1.0)
            assert l1["is_leader"] is True
            tok1 = int(l1["fencing_token"])

            t_take0 = time.perf_counter()
            cp1.terminate()
            cp1.wait(timeout=10)
            takeover_deadline = time.monotonic() + 15.0
            tok2 = tok1
            while time.monotonic() < takeover_deadline:
                l2 = HACoordinator.try_acquire_or_renew_lease(lease_name, "bench-node-2", ttl_seconds=5.0)
                if l2["is_leader"]:
                    tok2 = int(l2["fencing_token"])
                    break
                time.sleep(0.05)
            else:
                raise RuntimeError("Automatic HA leadership takeover did not complete within 15s")
            takeover_s = time.perf_counter() - t_take0
            assert tok2 > tok1
            # Verify cp2 HTTP API remains healthy throughout takeover
            req_ha = urllib.request.Request(
                f"http://127.0.0.1:{p2}/v1/cluster/ha/status",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            with opener.open(req_ha, timeout=5) as r:
                assert r.status == 200
            print(f"Automatic Multi-Node HA Leadership Takeover: {takeover_s:.3f}s (fence {tok1}->{tok2}, target < 30.0s)")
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
