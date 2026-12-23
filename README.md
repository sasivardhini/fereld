# Fereld

Fereld checks your AI assistant before every release. It asks a fixed set of questions as each kind of user, and fails if an answer, a source or a permission is wrong.

```sh
uvx fereld@1.10.0 verify-ai ai-suite.yaml
```

It works with any assistant that answers JSON requests over HTTP, and exits 1 on failure so it can block a release in CI. [Try the two-minute demo](examples/ai-release-check/README.md), which needs no Docker or API key.

For source builds, see [approved release checks and recovery evidence](docs/AI_RELEASE_APPROVAL.md). Build the dashboard with `cd dashboard-ui && npm ci && npm run build` before starting the control plane from source.

Fereld is also a self-hosted platform for [deploying apps and running Python jobs](#run-apps-and-python-jobs) on machines you control, with [application backup and restore](#application-recovery).

Status: [developer preview](docs/DEPLOYMENT_PROFILES.md). Run only code you trust. See [Limitations](docs/LIMITATIONS.md).

License: Apache 2.0.

[![CI](https://github.com/sasivardhini/fereld/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/sasivardhini/fereld/actions/workflows/ci.yml)
[![OpenSSF Scorecard](https://api.scorecard.dev/projects/github.com/sasivardhini/fereld/badge)](https://scorecard.dev/viewer/?uri=github.com/sasivardhini/fereld)

Governance and continuity: [GOVERNANCE.md](GOVERNANCE.md), [MAINTAINERS.md](MAINTAINERS.md), [continuity kit](docs/CONTINUITY.md).

## Run apps and Python jobs

You run a control plane on one machine and connect workers from your servers or workstations. Fereld schedules tasks onto those workers, runs them in Docker containers, and manages application deployments behind a Caddy reverse proxy.

![The Fereld dashboard with one local worker, after running hello.py and examples/02_parallel_map.py](docs/images/dashboard.png)

The dashboard after running the quickstart example and `examples/02_parallel_map.py` on one Mac.

## Application recovery

[Rehearse an encrypted restore](docs/REHEARSAL.md) for a Git-backed Compose app with PostgreSQL and named volumes. Capture requires a writer outage. The verification command runs inside the restored app.

## Quickstart

On Linux or macOS with Docker running and [uv](https://docs.astral.sh/uv/) installed, start a control plane and a local worker with one command.

```sh
uvx fereld@1.10.0 setup
```

Open [the dashboard](http://127.0.0.1:8080/dashboard). Run `uvx fereld@1.10.0 worker verify` to check Docker execution. Stop with `uvx fereld@1.10.0 stop`.

### Add a second machine

1. On the first machine, run `uvx fereld@1.10.0 worker invite`.
2. On the second machine, run `uvx fereld@1.10.0 worker join --ssh user@machine-a --region remote`. Use a trusted SSH destination with working key access and paste the invitation at the prompt.
3. On the first machine, run `uvx fereld@1.10.0 worker verify --region remote`. Expect 144 from the remote Docker worker.

See [worker enrollment and revocation](https://github.com/sasivardhini/fereld/blob/main/docs/production-operations.md#join-and-revoke-a-trusted-worker) for requirements and the HTTPS option. Use only trusted machines.

### Develop from source

Use Python 3.10 or later and Docker. Stop the packaged instance before starting from a checkout.

```bash
git clone https://github.com/sasivardhini/fereld.git
cd fereld
./install.sh
./fereld_up.sh
```

This starts the control plane and one local worker on `http://127.0.0.1:8080`. The dashboard is at `http://127.0.0.1:8080/dashboard`.

Save this as `hello.py` and run it with `.venv/bin/python hello.py`:

```python
import fereld

app = fereld.App("hello")

@app.function(cpu=1.0, memory=512)
def square(x: int) -> int:
    return x * x

if __name__ == "__main__":
    print(square.remote(12))  # runs in a container on a worker, prints 144
```

Stop everything with `./fereld_down.sh`.

On a MacBook (arm64) with the pip cache and the `python:3.10-slim` image already present, `install.sh` took 23 seconds, `fereld_up.sh` took 3 seconds, and `hello.py` returned in under a second. A first run on a fresh machine also downloads Python packages and the Docker image, so it takes longer.

## What it does

- Remote Python functions: decorate a function with `@app.function` and call `.remote()`, `.map()` or `.spawn()`. Examples are in [examples/](examples/).
- Workers: connect another machine with `fereld worker join`. Workers open an outbound WebSocket to the control plane, so they can sit behind NAT.
- Application hosting: deploy a Git repository or Docker Compose project, keep a release history, and roll back to an earlier image digest. See the [hosting guide](docs/hosting.md).
- Managed services: Postgres, Redis and other templates run as containers next to your apps.
- Sandboxes: run trusted workloads with additional gVisor (`runsc`) isolation and restricted networking. Hostile multi-tenant workloads are not qualified. See [sandbox runtimes](docs/sandbox-runtimes.md).
- Inference forwarding: an OpenAI-compatible `/v1/inference/chat/completions` route that forwards to a local Ollama, llama.cpp, vLLM or SGLang server and records token usage per organization.
- Coding agents: an MCP server (`fereld-mcp`) that lets an agent plan deployments, with a human approval required before changes run. See [agent integrations](docs/AGENT_INTEGRATIONS.md).
- Access control: API keys stored hashed, organizations, roles and an audit log.

## What is tested

Every push to `main` runs [CI](.github/workflows/ci.yml) on GitHub-hosted Ubuntu runners:

| CI job | What it exercises |
| --- | --- |
| test-and-lint (Python 3.10, 3.11) | Unit and integration tests against PostgreSQL 17, a 95% coverage gate on core modules, Ruff, package build |
| Real Docker worker smoke test | SDK call, control plane and a Docker worker, end to end |
| Real Compose hosting smoke test | Deploying an HTTP app, routing through Caddy, upgrading and rolling back |
| Real gVisor sandbox smoke test | A task running under `runsc`, blocked outbound network, headless Chromium inside gVisor |
| Real PostgreSQL persistence and runtime | Storage, SQLite-to-Postgres migration, task execution backed by Postgres |
| TypeScript SDK and dashboard | Build, plus a Playwright test of the dashboard against a live backend |
| Docker images | Control plane and worker images build |

Tested by hand, not in CI: Ollama inference forwarding on a Mac, and CUDA on one NVIDIA Tesla T4 (Google Colab). See [benchmark results](docs/BENCHMARK_RESULTS.md) and [hardware compatibility](docs/HARDWARE_COMPATIBILITY.md).

Not yet tested: multi-GPU workloads, vLLM and SGLang on real GPUs, Firecracker and Kata, SkyPilot cloud provisioning, Temporal beyond timer workflows, public ACME certificates, clusters with more than a few workers, and long-running soak tests.

## Architecture

```
SDK / CLI / MCP client / OpenAI-compatible client
                    |
                    v
Control plane: FastAPI, PostgreSQL or SQLite, Caddy
  scheduler with leases and fencing, hosting, inference gateway, RBAC, audit log
                    |  outbound WebSocket from each worker
                    v
Workers: Docker, optional gVisor, optional NVIDIA GPUs
```

More detail: [architecture](docs/ARCHITECTURE.md), [API and SDK](docs/API_AND_SDK.md), [deployment profiles](docs/DEPLOYMENT_PROFILES.md), [production operations](docs/production-operations.md), [disaster recovery](docs/DISASTER_RECOVERY.md).

## Contributing and security

See [CONTRIBUTING.md](CONTRIBUTING.md) and the [roadmap](ROADMAP.md). Report vulnerabilities privately as described in [SECURITY.md](SECURITY.md), not in public issues.
