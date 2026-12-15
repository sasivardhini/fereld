# Local benchmark baseline

Measured on a clean checkout at `0164b9a` on macOS arm64, Python 3.10.20, Docker 29.5.2, and local PostgreSQL (`openmodal_test`). The full machine-readable output is in [benchmark_results.json](benchmark_results.json).

| Measurement | Workload | Observed |
| --- | --- | --- |
| Workflow submission | 100 HTTP requests across eight concurrent clients | p50 12.34 ms, p95 50.58 ms, p99 54.14 ms, 497.7 requests/s |
| Docker task startup | One cold dispatch and one warm dispatch using `python:3.10-slim` | 2220.01 ms cold, 97.16 ms warm |
| Direct `docker run` baseline | 3 runs of `docker run --rm python:3.10-slim python -c "print(1)"` on same host | 287.11 ms median (`218.90`, `287.11`, `316.01` ms) |
| Local `qwen2.5:7b` inference | Direct Ollama vs OpenModal `InferenceEngineAdapter.forward_chat_completion` (`max_tokens=8`, warm) | 189.48 ms direct Ollama vs 171.30 ms via OpenModal (`36` tokens) |
| Scheduler failover | Two local control-plane processes sharing a PostgreSQL database | 0.620 s, fencing token advanced from 1 to 2 |

The Docker calls and the inference comparison are single observations. The inference row shows the proxied call as faster than direct Ollama, which is measurement noise, not a speed-up; it only shows that forwarding adds no large overhead. The failover measurement covers two processes on one host. Independent repetitions, matched competitor runs, GPU throughput, and 1,000-live-worker soak have not been done.

## Reproduce

Use a disposable PostgreSQL database and verify that the `python:3.10-slim` Docker image is locally available. Install the control-plane, worker, and SDK dependencies on Python 3.10.

```bash
git checkout 0164b9a
OPENMODAL_TEST_POSTGRES_URL="$DISPOSABLE_POSTGRES_URL" \
  python scripts/benchmark_suite.py --json-out docs/benchmark_results.json
```
