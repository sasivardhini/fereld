# OpenModal local benchmark baseline

Measured on a clean checkout at `f1099dd01c93afd9e5f6511b0a843af52e170860` on macOS arm64 with ten logical CPUs, Python 3.10.20, Docker 29.5.2, and PostgreSQL 17.12 in Docker. The full run is in [benchmark_results.json](benchmark_results.json).

| Measurement | Workload | Observed |
| --- | --- | --- |
| Workflow submission | 100 HTTP requests across eight concurrent clients | p50 25.23 ms, p95 49.08 ms, p99 57.17 ms, 289.1 requests/s |
| Docker task startup | One cold dispatch and one warm dispatch using `python:3.10-slim` | 536.21 ms cold, 80.16 ms warm |
| Scheduler failover | Two local control-plane processes sharing a fresh PostgreSQL database | 2.363 s, fencing token advanced from 1 to 2 |

The Docker calls are single observations. The failover measurement covers two processes on one host. Independent repetitions, matched competitor runs, GPU throughput, and 1,000-live-worker soak remain unqualified.

Competitive qualification is queued behind Phase 1. The baseline above applies to its recorded commit and has no bearing on the current security gate.

## Reproduce

Use a fresh disposable PostgreSQL 17.12 database and verify that the Docker image is locally available. Install the control-plane, worker, and SDK dependencies on Python 3.10.

```bash
git checkout f1099dd01c93afd9e5f6511b0a843af52e170860
docker image inspect python:3.10-slim --format '{{json .RepoDigests}}'
OPENMODAL_TEST_POSTGRES_URL="$DISPOSABLE_POSTGRES_URL" \
  python scripts/benchmark_suite.py --json-out /tmp/openmodal-benchmark.json
```

For an exact image reproduction, the inspected digest must include `sha256:6ff506466f8b1e981719b468cc0023b8ef000b983cdec0eafe119d01f379e31d`.
