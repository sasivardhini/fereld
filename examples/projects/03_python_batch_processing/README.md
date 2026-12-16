# Python Batch Processing

[`batch.py`](batch.py) fans a CPU job out across Fereld workers with `RemoteFunction.starmap`: it splits `[0, chunks × chunk_size)` into chunks, sums the squares of each chunk in its own container, and checks every chunk against the closed-form result computed locally. It exits with status 1 if any chunk is wrong.

No `fereld.yaml` is needed: functions run on whatever workers are joined to the control plane.

## Prerequisites

- A Fereld control plane and at least one worker (`./fereld_up.sh` from the repository root). Join more machines with `fereld worker join --server <url> --token <cluster-token>`.
- The `python:3.10-slim` image (pulled automatically on first use).

## Resource requirements

0.5 CPU and 256 MiB per chunk; `starmap` submits all chunks at once and the scheduler runs as many as the workers have room for. The default (8 × 100,000 numbers) takes well under a second of CPU per chunk.

## Commands

Run from the repository root.

```bash
fereld status                     # at least one worker should be listed
.venv/bin/python examples/projects/03_python_batch_processing/batch.py
.venv/bin/python examples/projects/03_python_batch_processing/batch.py --chunks 32 --chunk-size 1000000
fereld ps                         # running tasks, from another terminal
```

## Expected output

A progress bar, then (recorded run; container names and timings vary):

```json
{
  "first_result": {
    "chunk_id": 0, "start": 0, "stop": 100000,
    "sum_of_squares": 333328333350000, "seconds": 0.004, "container": "a6902a6090a4"
  },
  "summary": {
    "chunks": 8, "numbers": 800000,
    "total_sum_of_squares": 170666346666800000,
    "distinct_containers": 8, "wall_seconds": 1.28,
    "verified": true, "mismatched_chunks": []
  }
}
```

## Verification

- `"verified": true` and exit status 0. `total_sum_of_squares` for the defaults is always `170666346666800000`.
- What was checked: the default run above, end to end on a local cluster (`./fereld_up.sh`: control plane plus one worker, macOS arm64, Docker Desktop): 8 tasks in 8 containers, `"verified": true`.
- Not yet checked: several workers on different machines.
- `tests/test_example_projects.py` checks the closed form and chunk bounds against brute force.

## Troubleshooting

- `Could not connect to Control Plane`: start it, or set `FERELD_CONTROL_PLANE_URL`.
- `Missing API key` / 401: run `fereld login`.
- `No matching worker capacity available (503)`: `fereld status`; join a worker or lower `--chunks`.
- A chunk that fails is retried twice (`retries=2`). See its output with `fereld logs <task_id>`.

## Cleanup

Nothing persists. Cancel a running chunk with `fereld cancel <task_id>`.

## Known limitations

- Inputs and results travel through the control plane as pickled arguments; pass references (paths, object keys) rather than large data.
- `starmap` waits for every chunk and returns results in input order; there is no streaming of partial results.
