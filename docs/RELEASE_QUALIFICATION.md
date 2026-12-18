# Test evidence

This page lists what has been tested and how. The earlier, longer qualification log is in the git history of this file.

## Automated on pull requests and pushes to main

GitHub Actions runs [ci.yml](../.github/workflows/ci.yml) on GitHub-hosted Ubuntu runners. All jobs must pass before a pull request is merged. The jobs are listed in the [README](../README.md#what-is-tested). They use real Docker, PostgreSQL 17, Caddy and gVisor (`runsc`) inside the runner. Nothing is mocked at the container level.

The Compose hosting workflow also includes a disposable encrypted application recovery gate (`scripts/ci_application_recovery.py`). It checks exact database and file contents after source-project removal and rejects a deliberately failing verification command. This is a same-host CI exercise, not proof of physical-machine, GPU, model or database-host failover. Consult the workflow result for the release under test.

The real Docker worker workflow includes a crash-recovery gate that waits for an actual container workload to start, terminates its worker process, and requires a newer fenced attempt and exactly one durable completed attempt on another worker. The two workers share a CI host. This does not guarantee exactly-once external effects or physical-host availability. Check the workflow result for the release under test.

## Manual checks

Each of these was a one-off run on the maintainer's own hardware. None is repeated automatically.

| Check | Environment | Result |
| --- | --- | --- |
| README quickstart (`install.sh`, `fereld_up.sh`, `hello.py`) | macOS arm64, Docker Desktop, warm pip cache and cached `python:3.10-slim` image, 15 Dec 2026 | install 23 s, start 3 s, first task returned `144` in 0.8 s |
| Ollama forwarding and token metering | macOS arm64, Ollama 0.32.1, `smollm2:135m` and `qwen2.5:7b` | Completion returned through `/v1/inference/chat/completions`; recorded token count matched the upstream response |
| CUDA hardware check (not a Fereld worker dispatch) | Google Colab, Linux x86_64, one Tesla T4, driver 580.82.07, CUDA 13.0 | `nvidia-smi` detected, PyTorch 1024x1024 matmul ran |
| Scheduler failover | Two control-plane processes on one host sharing PostgreSQL | Leadership moved in 0.62 s, fencing token went from 1 to 2 |
| Enrolled worker | Ubuntu ARM64 control plane and separate worker VM over an SSH tunnel, 17 Dec 2026 | A reused single-use token returned 401. The remote Docker job returned 144. Revocation removed the active worker, closed its socket with 4003 and rejected reconnects with 403. |
| Scheduler VM loss | Two Ubuntu guests sharing PostgreSQL, 17 Dec 2026 | After the active guest stopped, the standby took the lease in 12.982 s and dispatched a Docker job. The database survived. |
| Encrypted [application recovery](REHEARSAL.md) | Two Ubuntu ARM64 VMs on one Mac, PostgreSQL 17 and Restic 0.18.1, 17 Dec 2026 | After transfer of the encrypted repository and shutdown of the source VM, the target restored a row and upload. The RAG example separately retrieved the same reference from recovered documents using the existing host model. No physical HA or model recovery was exercised. |
| Temporal timers | Local Temporal 1.32.3, SDK 1.35.0 | A timer workflow completed; a cancelled timer returned `CANCELED` |

Measured numbers and how to reproduce them are in [BENCHMARK_RESULTS.md](BENCHMARK_RESULTS.md).

## Not tested

Multi-GPU and multi-node GPU work, vLLM and SGLang on GPUs, Firecracker and Kata, SkyPilot provisioning on any cloud, Temporal for anything beyond timers, public ACME certificates, clusters larger than a few workers, long soak tests, and an independent security review.
