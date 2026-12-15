"""Reproducible Fereld local micro-benchmarks with raw samples and p50/p95/p99 latency."""
from __future__ import annotations

import csv
import json
import os
import platform
import statistics
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Callable, Dict, List

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane import config  # noqa: E402
from control_plane.database import Database, init_db  # noqa: E402
from control_plane.manifest import parse_manifest, plan_manifest  # noqa: E402


def _percentiles(samples_ms: List[float]) -> Dict[str, float]:
    ordered = sorted(samples_ms)
    n = len(ordered)

    def _pct(p: float) -> float:
        idx = min(n - 1, max(0, int(round((p / 100.0) * (n - 1)))))
        return round(ordered[idx], 4)

    return {
        "count": n,
        "min_ms": round(ordered[0], 4),
        "p50_ms": _pct(50),
        "p95_ms": _pct(95),
        "p99_ms": _pct(99),
        "max_ms": round(ordered[-1], 4),
        "mean_ms": round(statistics.fmean(ordered), 4),
    }


def _measure(name: str, iterations: int, fn: Callable[[int], None]) -> Dict[str, object]:
    # Warmup
    for i in range(min(5, iterations)):
        fn(i)
    samples_ms: List[float] = []
    for i in range(iterations):
        t0 = time.perf_counter()
        fn(i)
        samples_ms.append(round((time.perf_counter() - t0) * 1000.0, 4))
    return {"benchmark": name, "summary": _percentiles(samples_ms), "raw_samples_ms": samples_ms}


def main() -> int:
    iterations = int(os.getenv("FERELD_BENCH_ITERS", "100"))
    sample_yaml = (ROOT / "examples" / "projects" / "04_private_rag" / "fereld.yaml").read_text()

    with tempfile.TemporaryDirectory() as tmpdir:
        config.DB_PATH = Path(tmpdir) / "bench.db"
        init_db()
        org_id = Database.create_organization("bench-org")["org_id"]

        b_manifest = _measure(
            "manifest_parse_and_plan",
            iterations,
            lambda _i: plan_manifest(parse_manifest(sample_yaml)),
        )

        b_task_save = _measure(
            "sqlite_save_task",
            iterations,
            lambda i: Database.save_task({
                "task_id": f"bench-{i}-{uuid.uuid4().hex[:6]}",
                "org_id": org_id,
                "app_name": "bench-app",
                "function_name": "noop",
                "image": "python:3.10-slim",
                "payload_b64": "ZHVtbXk=",
                "status": "QUEUED",
                "created_at": time.time(),
            }),
        )

        b_task_list = _measure(
            "sqlite_get_all_tasks_100",
            iterations,
            lambda _i: Database.get_all_tasks(limit=100, org_id=org_id, include_queued=True),
        )

    results = [b_manifest, b_task_save, b_task_list]
    report = {
        "generated_at_epoch": round(time.time(), 3),
        "host": {
            "system": platform.system(),
            "release": platform.release(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "iterations": iterations,
        "benchmarks": results,
    }

    out_dir = ROOT / "benchmarks" / "results"
    out_dir.mkdir(parents=True, exist_ok=True)
    json_path = out_dir / "mac_baseline.json"
    csv_path = out_dir / "mac_baseline.csv"
    json_path.write_text(json.dumps(report, indent=2) + "\n")

    with csv_path.open("w", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["benchmark", "count", "min_ms", "p50_ms", "p95_ms", "p99_ms", "max_ms", "mean_ms"])
        for b in results:
            s = b["summary"]
            writer.writerow([b["benchmark"], s["count"], s["min_ms"], s["p50_ms"], s["p95_ms"], s["p99_ms"], s["max_ms"], s["mean_ms"]])

    print(f"Wrote {json_path} and {csv_path}")
    for b in results:
        print(b["benchmark"], b["summary"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
