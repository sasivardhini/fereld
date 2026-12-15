# Fereld Benchmarks

Reproducible local benchmarks measuring Fereld control-plane operations with raw sample timings and `p50` / `p95` / `p99` latencies.

## Run

```bash
PYTHONPATH=.:sdk python benchmarks/run_benchmarks.py
```

Outputs:
- `benchmarks/results/mac_baseline.json` — full environment metadata, summary percentiles, and raw per-iteration latency samples (`raw_samples_ms`).
- `benchmarks/results/mac_baseline.csv` — summary table (`min`, `p50`, `p95`, `p99`, `max`, `mean`).

Note: These measure Fereld's own control-plane paths on local hardware. Head-to-head comparisons against Coolify, Modal, or Beam require running each platform on the same machine under identical workloads.
