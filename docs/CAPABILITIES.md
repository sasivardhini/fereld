# Capabilities and support status

This page is the single source for what Fereld supports. Other docs, the README and release notes should link here rather than restate a status. When a status changes, change it here first.

Fereld 1.8 is a developer preview. Run only code you trust.

## Status levels

| Status | Meaning |
| --- | --- |
| Stable | Supported, and qualified on real infrastructure beyond CI runners |
| Beta | Works on the configurations described, with known limitations; exercised in CI with real Docker and PostgreSQL |
| Experimental | Implemented, but validated only by unit tests, mocks or a single local run |
| Planned | Not implemented |
| Unsupported | Outside the trust or hardware boundary; do not use |

A feature never becomes Stable on unit tests alone. Nothing in Fereld is Stable yet.

## Compute

| Capability | Status | Evidence and limits |
| --- | --- | --- |
| Remote Python functions (`.remote`, `.map`, `.spawn`) | Beta | CI "Real Docker worker smoke test". Execution is at-least-once: a retried function can run twice. |
| Workers joining over outbound WebSocket (behind NAT) | Beta | CI. Workers share one cluster join token; per-worker, revocable credentials are Planned. |
| Two physical worker machines | Experimental | Not yet run on two separate physical machines. |
| Task leases, fencing tokens, retries | Beta | Unit tests and the PostgreSQL CI job; 100,000 queued-task claims measured locally. |
| Scheduler leader failover | Experimental | Two processes on one host only (0.62 s). See [BENCHMARK_RESULTS.md](BENCHMARK_RESULTS.md). |
| Control-plane replicas on separate machines | Experimental | Not tested. See [DEPLOYMENT_PROFILES.md](DEPLOYMENT_PROFILES.md). |
| Durable local DAG workflows | Beta | Recovery verified locally. |
| Temporal integration | Experimental | Timers only, against a local Temporal 1.32.3. |
| Cloud bursting (SkyPilot), Ray and Kubernetes adapters | Experimental | Adapters exist; no cloud provisioning has been run. |
| Large artifact transfer between workers | Planned | Large payloads currently pass through the control plane. |

## GPU

| Capability | Status | Evidence and limits |
| --- | --- | --- |
| NVIDIA detection on a host | Experimental | `nvidia-smi` and PyTorch CUDA on one Tesla T4 (Colab). That was not a Fereld worker dispatch. |
| GPU task in a Docker container (`--gpus`) | Experimental | Not run on real hardware. Use `scripts/qualify_cuda.py` and [COMMUNITY_GPU_TEST_KIT.md](COMMUNITY_GPU_TEST_KIT.md). |
| GPU reservation and release in the scheduler | Experimental | Unit tests with mocked devices. |
| Multi-GPU and multi-node GPU work | Planned | |
| Pooling VRAM across machines for one model | Unsupported | Do not advertise. |
| Apple Silicon, AMD ROCm | Planned | |

## Applications

| Capability | Status | Evidence and limits |
| --- | --- | --- |
| Git and Compose deployments behind Caddy, release history, rollback | Beta | CI "Real Compose hosting smoke test". See [hosting.md](hosting.md). |
| Managed service templates (Postgres, Redis and others) | Beta | Containers next to your apps; no replication. |
| Public ACME certificates for app domains | Experimental | Not tested against a public CA. |
| Preview deployments, GitHub App | Planned | |

## Recovery

| Capability | Status | Evidence and limits |
| --- | --- | --- |
| Per-database backups and restore drills (`fereld host db-backup`, `drill`, `db-restore`) | Beta | Live Docker tests in CI for PostgreSQL, MariaDB, MongoDB and volume archives. MySQL shares the MariaDB code path but has no live test of its own. |
| Whole-application backup and restore (`fereld host backup`, `restore`) | Beta | Restricted profile: digest-pinned images, the official PostgreSQL image and project-owned volumes. See [REHEARSAL.md](REHEARSAL.md). |
| Restore onto a different physical machine | Experimental | Rehearsed on one machine; not yet repeated off-host. |
| Point-in-time recovery | Planned | |

## AI inference

| Capability | Status | Evidence and limits |
| --- | --- | --- |
| OpenAI-compatible forwarding to Ollama with token metering | Beta | Manual run with Ollama 0.32.1 on macOS arm64. |
| Forwarding to llama.cpp, vLLM, SGLang | Experimental | Routes exist; no run against a real vLLM or SGLang server on a GPU. |
| Model registry and version management | Planned | |

## Security and isolation

| Capability | Status | Evidence and limits |
| --- | --- | --- |
| Hashed API keys, organizations, roles, audit log | Beta | Unit and integration tests. No external review. |
| MCP deployment approvals (action-bound, expiring, single-use) | Beta | Unit tests. |
| gVisor (`runsc`) sandboxes with restricted networking | Beta | CI "Real gVisor sandbox smoke test". For trusted code with extra isolation, not hostile code. |
| Firecracker and Kata | Experimental | Not run on a KVM host. |
| Running untrusted or hostile code | Unsupported | Do not offer Fereld as a public code-execution service. |
| Independent security review | Planned | |

## Distribution

| Capability | Status | Evidence and limits |
| --- | --- | --- |
| Install from a Git clone (`install.sh`) | Beta | Measured on macOS arm64; see [RELEASE_QUALIFICATION.md](RELEASE_QUALIFICATION.md). |
| Signed releases with SBOM and provenance | Experimental | Workflow exists; no release has been tagged. |
| PyPI and npm packages under the Fereld name | Planned | |
| Published container images and Helm chart | Planned | The chart in `deploy/k8s/helm/` needs images you build yourself. |
