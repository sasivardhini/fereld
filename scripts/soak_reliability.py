"""Reproducible multi-hour / multi-day Fereld control-plane reliability soak harness."""
from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import time
from pathlib import Path
from typing import Any, Callable, Dict, List
from urllib.parse import urlparse

import requests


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
    if (parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None
            or parsed.query or parsed.fragment):
        raise ValueError("Supply a base HTTP(S) URL without credentials, query or fragment")
    if not all(math.isfinite(t) and t > 0 for t in (interval_seconds, duration_seconds)):
        raise ValueError("Soak duration and interval must be finite positive seconds")

    def _default_probe(url: str, headers: Dict[str, str]) -> int:
        with requests.get(url, headers=headers, timeout=10.0, allow_redirects=False) as resp:
            return resp.status_code

    probe = probe_fn or _default_probe
    headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    paths = ["/health/ready"]
    if api_key:
        paths.append("/v1/cluster/ha/status")
    started = time.monotonic()
    deadline = started + duration_seconds
    failures = 0
    outage = longest = 0
    previous = None
    max_gap = 0.0
    latencies_ms: List[float] = []
    errors: List[Dict[str, Any]] = []
    checks = 0

    while True:
        t0 = time.perf_counter()
        if previous is not None:
            max_gap = max(max_gap, t0 - previous)
        previous = t0
        try:
            for path in paths:
                code = None
                code = probe(base + path, headers)
                if code != 200:
                    raise RuntimeError(f"{path} returned {code}")
            outage = 0
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
        except Exception as exc:
            failures += 1
            outage += 1
            longest = max(outage, longest)
            if len(errors) < 25:
                errors.append({"at_seconds": round(time.monotonic() - started, 2), "error": type(exc).__name__,
                               "path": path, "status_code": code})
        checks += 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        time.sleep(min(interval_seconds, remaining))

    return {
        "base_url": base,
        "duration_seconds": round(time.monotonic() - started, 3),
        "checks": checks,
        "error_count": failures,
        "errors": errors,
        "successful_probe_percent": round(100 * (checks - failures) / checks, 5),
        "longest_failure_streak": longest,
        "max_probe_gap_seconds": round(max_gap, 3),
        "authenticated_ha": bool(api_key),
        "latency": _percentiles(latencies_ms),
        "status": "PASS" if not errors else "FAILED",
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Fereld Reliability Soak Harness")
    parser.add_argument("--url", default="http://127.0.0.1:8080", help="Control-plane base URL")
    auth = parser.add_mutually_exclusive_group()
    auth.add_argument("--api-key", default="", help="Bearer API key")
    auth.add_argument("--authenticated", action="store_true", help="Read FERELD_API_KEY for HA probes")
    parser.add_argument("--duration-seconds", type=float, default=60.0, help="Total soak duration (604800 for 7 days)")
    parser.add_argument("--interval-seconds", type=float, default=5.0, help="Probe interval in seconds")
    parser.add_argument("--out", default="soak_report.json", help="Output JSON report path")
    args = parser.parse_args()

    if args.authenticated and not os.environ.get("FERELD_API_KEY"):
        parser.error("--authenticated requires FERELD_API_KEY")
    report = run_soak(
        args.url,
        os.environ["FERELD_API_KEY"] if args.authenticated else args.api_key,
        duration_seconds=args.duration_seconds,
        interval_seconds=args.interval_seconds,
    )
    Path(args.out).write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))
    return 0 if report["status"] == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())
