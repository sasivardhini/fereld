# Testing

## What is tested

Every push to `main` runs [CI](../.github/workflows/ci.yml) on GitHub-hosted Ubuntu runners:

| CI job | What it exercises |
| --- | --- |
| test-and-lint (Python 3.10, 3.11) | Unit and integration tests against PostgreSQL 17, a 95% coverage gate on core modules, Ruff, package build |
| Real Docker worker smoke test | SDK call, control plane and a Docker worker, end to end |
| Real Compose hosting smoke test | Deploying an HTTP app, routing through Caddy, upgrading and rolling back |
| Real gVisor sandbox smoke test | A task running under `runsc`, blocked outbound network, headless Chromium inside gVisor |
| Real PostgreSQL persistence and runtime | Storage, SQLite-to-Postgres migration, task execution backed by Postgres |
| TypeScript SDK and dashboard | Build, plus a Playwright test of the dashboard against a live backend |
| Docker images | Control plane and worker images build |

Tested by hand, not in CI: Ollama inference forwarding on a Mac, and CUDA on one NVIDIA Tesla T4 (Google Colab). See [benchmark results](BENCHMARK_RESULTS.md) and [hardware compatibility](HARDWARE_COMPATIBILITY.md).

Not yet tested: multi-GPU workloads, vLLM and SGLang on real GPUs, Firecracker and Kata, SkyPilot cloud provisioning, Temporal beyond timer workflows, public ACME certificates, clusters with more than a few workers, and long-running soak tests.
