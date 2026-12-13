"""Reproducible local performance benchmark suite for OpenModal with machine-readable JSON output."""
from __future__ import annotations

import argparse
import json
import math
import os
import platform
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
from typing import Any, Dict, List


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _percentile(values: List[float], pct: float) -> float:
    ordered = sorted(values)
    idx = math.ceil(pct / 100 * len(ordered)) - 1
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


def _wait_workers(port: int, api_key: str, region: str, timeout: float = 25.0) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(f"http://127.0.0.1:{port}/api/status", headers={"Authorization": f"Bearer {api_key}"})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with opener.open(req, timeout=2) as r:
                if r.status == 200:
                    data = json.loads(r.read().decode("utf-8"))
                    if any(w.get("region") == region for w in data.get("workers", [])):
                        return
        except Exception:
            pass
        time.sleep(0.1)
    raise RuntimeError(f"Worker in region '{region}' did not register on port {port}")


def main() -> None:
    parser = argparse.ArgumentParser(description="OpenModal reproducible benchmark suite")
    parser.add_argument("--json-out", default="", help="Optional path to write machine-readable JSON results")
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parent.parent
    commit_sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo_root, text=True).strip()
    dirty = bool(subprocess.check_output(["git", "status", "--porcelain"], cwd=repo_root, text=True).strip())
    api_key = f"om_bench_{uuid.uuid4().hex}"
    cluster_token = f"om_cluster_{uuid.uuid4().hex}"
    pg_url = (
        os.getenv("OPENMODAL_TEST_POSTGRES_URL")
        or os.getenv("OPENMODAL_POSTGRES_TEST_URL")
        or os.getenv("OPENMODAL_DATABASE_URL")
        or ""
    ).strip()

    report: Dict[str, Any] = {
        "commit": commit_sha,
        "dirty_worktree": dirty,
        "timestamp_utc": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "hardware": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "cpu_count": os.cpu_count(),
            "python": platform.python_version(),
        },
        "backend": "postgresql" if pg_url else "sqlite",
        "benchmarks": {},
    }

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
        worker_proc = None
        try:
            _wait_ready(cp1, p1, timeout=25.0)
            _wait_ready(cp2, p2, timeout=25.0)

            # 1. Concurrent API workflow submission under load (8 concurrent clients, 100 requests)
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

            api_stats = {
                "requests": 100,
                "concurrency": 8,
                "p50_ms": round(statistics.median(latencies_ms), 2),
                "p95_ms": round(_percentile(latencies_ms, 95.0), 2),
                "p99_ms": round(_percentile(latencies_ms, 99.0), 2),
                "throughput_rps": round(100.0 / total_s, 1),
            }
            report["benchmarks"]["concurrent_api_submission"] = api_stats
            print(
                f"Concurrent API Submission (100 reqs @ 8 workers, backend={report['backend']}): "
                f"p50={api_stats['p50_ms']}ms p95={api_stats['p95_ms']}ms p99={api_stats['p99_ms']}ms throughput={api_stats['throughput_rps']} req/s"
            )

            # 2. Real Docker worker compute task execution latency (cold + warm container)
            if (
                shutil.which("docker")
                and subprocess.run(["docker", "info"], capture_output=True).returncode == 0
                and subprocess.run(["docker", "image", "inspect", "python:3.10-slim"], capture_output=True).returncode == 0
            ):
                worker_proc = subprocess.Popen(
                    [sys.executable, "-u", "agent/worker.py", "--server", f"http://127.0.0.1:{p1}", "--region", "bench-dkr", "--max-containers", "1"],
                    cwd=str(repo_root),
                    env=env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                _wait_workers(p1, api_key, "bench-dkr")
                sdk_code = (
                    "import time, openmodal\n"
                    "app = openmodal.App('bench-docker')\n"
                    "@app.function(image='python:3.10-slim', region='bench-dkr', timeout=45, keep_warm=15)\n"
                    "def sq(n):\n"
                    "    return n * n\n"
                    "t0 = time.perf_counter()\n"
                    "r1 = sq.remote(6)\n"
                    "t1 = time.perf_counter()\n"
                    "r2 = sq.remote(7)\n"
                    "t2 = time.perf_counter()\n"
                    "assert r1 == 36 and r2 == 49\n"
                    "print(f'{(t1-t0)*1000:.2f},{(t2-t1)*1000:.2f}')\n"
                )
                out = subprocess.run(
                    [sys.executable, "-c", sdk_code],
                    cwd=str(repo_root),
                    env={**env, "OPENMODAL_CONTROL_PLANE_URL": f"http://127.0.0.1:{p1}"},
                    capture_output=True,
                    text=True,
                    check=True,
                    timeout=60,
                )
                cold_ms, warm_ms = [float(x) for x in out.stdout.strip().splitlines()[-1].split(",")]
                report["benchmarks"]["docker_compute_task"] = {
                    "image": "python:3.10-slim",
                    "cold_ms": round(cold_ms, 2),
                    "warm_ms": round(warm_ms, 2),
                }
                print(f"Real Docker Compute Task Execution: cold={cold_ms:.2f}ms warm={warm_ms:.2f}ms")

            # 3. Automatic multi-node HA leadership takeover using REAL `scheduler_leader` lease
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

            cp1_node = ha1.get("current_node_id")
            victim_proc, _, survivor_port = (cp1, cp2, p2) if holder1 == cp1_node else (cp2, cp1, p1)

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
            report["benchmarks"]["ha_scheduler_takeover"] = {
                "duration_s": round(takeover_s, 3),
                "from_holder": holder1,
                "to_holder": holder2,
                "from_fence": tok1,
                "to_fence": tok2,
            }
            print(f"Automatic Production scheduler_leader Takeover: {takeover_s:.3f}s ({holder1} fence={tok1} -> {holder2} fence={tok2}, target < 30.0s)")
        finally:
            for proc in (worker_proc, cp1, cp2):
                if proc is None:
                    continue
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                if proc.stdout:
                    proc.stdout.close()

    if args.json_out:
        out_path = Path(args.json_out)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(report, indent=2) + "\n")
        print(f"Wrote JSON benchmark report to {out_path}")


if __name__ == "__main__":
    main()
