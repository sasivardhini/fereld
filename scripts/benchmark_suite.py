"""Reproducible local performance benchmark suite for OpenModal."""
from __future__ import annotations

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
        port = _free_port()
        env = {
            **os.environ,
            "PYTHONPATH": f"{repo_root}{os.pathsep}{repo_root / 'sdk'}",
            "OPENMODAL_DB_PATH": str(Path(tmpdir) / "bench.db"),
            "OPENMODAL_DATABASE_URL": pg_url,
            "OPENMODAL_API_KEY": api_key,
            "OPENMODAL_CLUSTER_TOKEN": cluster_token,
            "OPENMODAL_HOST": "127.0.0.1",
            "OPENMODAL_PORT": str(port),
            "no_proxy": "127.0.0.1,localhost",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        cp = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(port)],
            cwd=str(repo_root),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        try:
            deadline = time.monotonic() + 25.0
            while time.monotonic() < deadline:
                if cp.poll() is not None:
                    raise RuntimeError(f"Control plane exited early:\n{cp.stdout.read()}")
                try:
                    with opener.open(f"http://127.0.0.1:{port}/health/ready", timeout=2) as r:
                        if r.status == 200:
                            break
                except Exception:
                    time.sleep(0.1)
            else:
                raise RuntimeError("Control plane failed to become ready")

            latencies_ms: List[float] = []
            for path in ("/health/ready", "/api/status", "/v1/hosting/templates", "/v1/cluster/ha/status"):
                req = urllib.request.Request(
                    f"http://127.0.0.1:{port}{path}",
                    headers={"Authorization": f"Bearer {api_key}"},
                )
                for _ in range(25):
                    t0 = time.perf_counter()
                    with opener.open(req, timeout=5) as r:
                        r.read()
                        assert r.status == 200
                    latencies_ms.append((time.perf_counter() - t0) * 1000.0)

            p50 = statistics.median(latencies_ms)
            p95 = _percentile(latencies_ms, 95.0)
            p99 = _percentile(latencies_ms, 99.0)
            print(f"API Latency ({len(latencies_ms)} reqs, backend={'postgres' if pg_url else 'sqlite'}): p50={p50:.2f}ms p95={p95:.2f}ms p99={p99:.2f}ms")

            # Failover measurement: terminate cp1 and measure cp2 startup to /health/ready
            t_fail0 = time.perf_counter()
            cp.terminate()
            cp.wait(timeout=10)
            port2 = _free_port()
            cp2 = subprocess.Popen(
                [sys.executable, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(port2)],
                cwd=str(repo_root),
                env={**env, "OPENMODAL_PORT": str(port2)},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            try:
                while time.monotonic() < time.monotonic() + 25.0:
                    try:
                        with opener.open(f"http://127.0.0.1:{port2}/health/ready", timeout=2) as r:
                            if r.status == 200:
                                break
                    except Exception:
                        time.sleep(0.05)
                failover_s = time.perf_counter() - t_fail0
                print(f"Control-Plane Failover Time: {failover_s:.3f}s (target < 30.0s)")
            finally:
                if cp2.poll() is None:
                    cp2.terminate()
                    cp2.wait(timeout=5)
                if cp2.stdout:
                    cp2.stdout.close()
        finally:
            if cp.poll() is None:
                cp.terminate()
                cp.wait(timeout=5)
            if cp.stdout:
                cp.stdout.close()

    if shutil.which("docker") and subprocess.run(["docker", "info"], capture_output=True).returncode == 0:
        print("Docker runtime reachable for benchmark suite.")


if __name__ == "__main__":
    main()
