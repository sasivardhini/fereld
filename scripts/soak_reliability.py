"""Reproducible multi-hour / multi-day Fereld control-plane reliability soak harness."""
from __future__ import annotations

import argparse
import json
import statistics
import time
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List
from urllib.parse import urlparse


def _percentiles(samples_ms: List[float]) -> Dict[str, float]:
    if not samples_ms:
        return {"count": 0, "p50_ms": 0.0, "p95_ms": 0.0, "p99_ms": 0.0, "max_ms": 0.0}
    ordered = sorted(samples_ms)
    n = len(ordered)

    def _pct(p: float) -> float:
        idx = min(n - 1, max(0, int(round((p / 100.0) * (n - 1)))))
        return round(ordered[idx], 3)

    return {
        "count": n,
        "p50_ms": _pct(50),
        "p95_ms": _pct(95),
        "p99_ms": _pct(99),
        "max_ms": round(ordered[-1], 3),
        "mean_ms": round(statistics.fmean(ordered), 3),
    }


def run_soak(
    base_url: str,
    api_key: str = "",
    *,
    duration_seconds: float = 60.0,
    interval_seconds: float = 2.0,
    probe_fn: Callable[[str, Dict[str, str]], int] | None = None,
) -> Dict[str, Any]:
    base = base_url.rstrip("/")
    parsed = urlparse(base)
    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if parsed.hostname in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )

    def _default_probe(url: str, headers: Dict[str, str]) -> int:
        req = urllib.request.Request(url, headers=headers)
        with opener.open(req, timeout=10.0) as resp:
            return int(resp.status)

    probe = probe_fn or _default_probe
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    started = time.monotonic()
    deadline = started + max(0.1, duration_seconds)
    latencies_ms: List[float] = []
    errors: List[Dict[str, Any]] = []
    checks = 0

    while True:
        t0 = time.perf_counter()
        try:
            ready_code = probe(f"{base}/health/ready", headers)
            if ready_code != 200:
                raise RuntimeError(f"/health/ready returned {ready_code}")
            if api_key:
                ha_code = probe(f"{base}/v1/cluster/ha/status", headers)
                if ha_code != 200:
                    raise RuntimeError(f"/v1/cluster/ha/status returned {ha_code}")
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        except Exception as exc:
            errors.append({"at_seconds": round(time.monotonic() - started, 2), "error": str(exc)})
        checks += 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval_seconds, remaining))

    return {
        "base_url": base,
        "duration_seconds": round(time.monotonic() - started, 3),
        "checks": checks,
        "error_count": len(errors),
        "errors": errors[:25],
        "latency": _percentiles(latencies_ms),
        "status": "PASS" if not errors else "FAILED",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fereld Reliability Soak Harness")
    parser.add_argument("--url", default="http://127.0.0.1:8080", help="Control-plane base URL")
    parser.add_argument("--api-key", default="", help="Bearer API key")
    parser.add_argument("--duration-seconds", type=float, default=60.0, help="Total soak duration (604800 for 7 days)")
    parser.add_argument("--interval-seconds", type=float, default=5.0, help="Probe interval in seconds")
    parser.add_argument("--out", default="soak_report.json", help="Output JSON report path")
    args = parser.parse_args()

    report = run_soak(
        args.url,
        args.api_key,
        duration_seconds=args.duration_seconds,
        interval_seconds=args.interval_seconds,
    )
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
