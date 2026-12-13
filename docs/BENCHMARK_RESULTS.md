# OpenModal — Measured Benchmark Results

All numbers below are reproduced locally via `scripts/benchmark_suite.py --json-out docs/benchmark_results.json` against live **PostgreSQL 17.11** and **Docker 29.5.2** (machine-readable output stored in `docs/benchmark_results.json`).

## Reproduction Command

```bash
OPENMODAL_TEST_POSTGRES_URL="postgresql://sasivardhini@localhost:5432/openmodal_test" \
  .venv/bin/python scripts/benchmark_suite.py --json-out docs/benchmark_results.json
```

## Latest Measured Results

| Benchmark | Workload / Conditions | Target | Measured Result | Status |
| --- | --- | --- | --- | --- |
| Concurrent API Submission | 100 `POST /v1/workflows/dag` requests, 8 threads, PostgreSQL 17.11 | p95 < 200 ms | `p50=57.93ms`, `p95=164.58ms`, `p99=166.43ms`, `120.8 req/s` | Measured |
| Cold Docker Compute Execution | Real `openmodal.App` task on `agent/worker.py` (`python:3.10-slim`) | — | `2085.86ms` | Measured |
| Warm Docker Compute Execution | Warm container (`keep_warm=15`) via `openmodal.App` | p95 < 100 ms | `83.27ms` | Measured |
| Automatic `scheduler_leader` Takeover | Two live `uvicorn` control planes sharing PostgreSQL 17.11 | < 30.0 s | `1.754s` (`fence 1 -> 2`) | Measured |
| PostgreSQL Queue Scale | 1,000 registered workers + 100,000 queued tasks (`SKIP LOCKED`) | 100,000+ queued | Verified in `tests/test_phase10_to_14_complete.py` | DB-scale only |

## Benchmarks Still Pending External Hardware / Sustained Environment

- 1,000 simultaneously connected live WebSocket worker processes & 1,000 concurrent executing workloads
- 100,000 completed remote container executions & 7-day reliability soak test
- Real NVIDIA CUDA, multi-GPU, vLLM / SGLang TTFT, TPOT, and tokens/sec benchmarks
- Live gVisor (`runsc`) / Kata / Firecracker sandbox startup p95 & snapshot restoration benchmarks
