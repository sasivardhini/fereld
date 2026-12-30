# Testing

## What is tested

Every push to `main` runs [CI](../.github/workflows/ci.yml) on GitHub-hosted Ubuntu runners:

| CI job | What it exercises |
| --- | --- |
| test-and-lint (Python 3.10, 3.11) | Unit and integration tests against PostgreSQL 17, a 95% coverage gate on core modules, Ruff, package build |
| Real Docker worker smoke test | SDK call, control plane and a Docker worker, end to end |
| Second machine over SSH, with a power cut | Joining with a single-use invitation, running jobs on both machines, finishing them after one loses power, reconnecting, and withdrawing access. The second machine is a container with its own Docker daemon and network |
| Worker on rootless Docker | The same test with a Docker daemon that has no root, including CPU and memory limits |
| Helm chart on a Kubernetes cluster | Installing the chart on a one-node kind cluster, running a task, and keeping data across a control plane restart |
| Real Compose hosting smoke test | Deploying an HTTP app, routing through Caddy, upgrading and rolling back. A Git push that becomes a running app |
| Real gVisor sandbox smoke test | A task running under `runsc`, blocked outbound network, headless Chromium inside gVisor |
| Real PostgreSQL persistence and runtime | Storage, SQLite-to-Postgres migration, task execution backed by Postgres |
| TypeScript SDK and dashboard | Build, plus a Playwright test of the dashboard against a live backend |
| Docker images | Control plane and worker images build |

Tested by hand, not in CI: Ollama inference forwarding on a Mac, and CUDA on one NVIDIA Tesla T4 (Google Colab).

Not yet tested: multi-GPU workloads, vLLM and SGLang on real GPUs, public ACME certificates, Kubernetes clusters with several nodes, GPUs or a cloud provider, clusters with more than a few workers, and long-running soak tests.
