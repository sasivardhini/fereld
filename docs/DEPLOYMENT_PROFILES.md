# Deployment profiles and support boundaries

Fereld is a developer preview for trusted operators. This is the support reference for the [architecture](ARCHITECTURE.md), [operations guide](production-operations.md) and [qualification record](RELEASE_QUALIFICATION.md). No profile currently carries a production availability guarantee.

| Capability | Status | Scope and evidence required for wider support |
|---|---|---|
| Local compute | Beta | One control plane, SQLite WAL and trusted Docker workers. Use the [quickstart](../README.md#quickstart). Run the Linux install and worker CI gates for every release. |
| PostgreSQL persistence | Beta | PostgreSQL 17 and one control plane. CI covers database migration, task recovery and a Docker workload. Back up the database independently of worker storage. |
| Scheduler leadership transfer | Experimental | A standby can acquire a fenced lease while the shared PostgreSQL server survives. Qualify loss of the database, worker routing and gateway before relying on service continuity. |
| Git-backed Compose recovery | Beta | [Supported profile](hosting.md#application-backup-and-verified-restore) with one official PostgreSQL service, pinned images and local named volumes. Require a [rehearsal](REHEARSAL.md) on the actual workload. |
| Local inference | Experimental | Ollama forwarding has been exercised. Independently qualify the model, weights, runtime, permissions and recovery for each deployment. |
| NVIDIA workers | Experimental | A standalone CUDA check does not qualify a Fereld worker. Require a real scheduled task on each declared hardware profile. See the [hardware matrix](HARDWARE_COMPATIBILITY.md). |
| Compose hosting with `fereld host` | Beta | One Docker host. CI deploys, upgrades and rolls back an HTTP service and a Git release, and runs a database backup and restore drill. Rollback restores source and configuration, not data. |
| `fereld.yaml` stacks (`deploy`, `plan`, `drift`, `rollback`, `teardown`) | Experimental | Covered by unit and local Docker tests, not by a CI smoke job. Rollback does not roll back data. |
| Image app hosting API (`/v1/hosting/apps`) | Experimental | Digest-pinned deploy and rollback behind Caddy, covered by unit tests. Managed service templates (`postgres`, `redis`, `qdrant`, `ollama`, `open-webui`, `vllm`, `n8n`) run as containers on the same host. |
| gVisor sandboxes | Beta | `fereld.Sandbox` with `runtime="gvisor"` on trusted Linux workers with `runsc`. CI runs a real sandbox and a headless Chromium session with blocked egress. Not a guarantee for hostile code. |
| Kata and Firecracker runtimes | Experimental | `sandbox="kata"`, `"firecracker"` and `"microvm"` select those Docker runtimes and fail closed when they are missing. Never run on a KVM host. See the [hardware matrix](HARDWARE_COMPATIBILITY.md). |
| vLLM, SGLang and llama.cpp forwarding | Experimental | Same OpenAI-compatible routes as Ollama. Not exercised against real servers or GPUs. |
| MCP server (`fereld-mcp`) | Experimental | Deploy and rollback need a server-issued, single-use approval from an org admin. Covered by unit tests. |
| Access control and audit log | Beta | Hashed API keys, organizations, roles and a hash-chained audit log. Covered by API tests. No external security review. |
| Wallet billing and Stripe webhooks | Experimental | Wallet adjustments from two control planes on one PostgreSQL reconciled with the ledger in a stress test. Stripe live mode has not been exercised. Only the `/v1/chat/completions` gateway debits the wallet. `/v1/inference/chat/completions` and task compute are not billed. |
| SDK primitives (Volume, Secret, Dict, Queue, Cron, `@app.cls`, web endpoints) | Experimental | Covered by unit tests against a local control plane. No load or durability qualification. |
| DAG workflows and Temporal timers | Experimental | Local DAG recovery is tested. Temporal is limited to timer workflows on an operator-run service. |
| Distributed and multi-GPU functions (`workers=N`, `distributed=True`) | Experimental | Not tested on multiple GPUs or nodes. |
| SkyPilot provisioning and autoscaler | Experimental | Paid launches need `FERELD_ALLOW_CLOUD_PROVISION=1`. Never exercised against a cloud provider. |
| Custom domains and TLS | Experimental | Caddy routing and ACME HTTP challenges. Public ACME issuance has not been tested. |
| LoRA adapters and model artifacts | Experimental | Registry and blob storage, covered by unit tests. |
| Remote shell, port tunnel, remote debugger and `fereld launch` | Experimental | Interactive tools for trusted operators, covered by unit tests. |
| Compose import (`fereld import`) | Experimental | Converts a Compose file to `fereld.yaml`. A live test runs when Docker and the cached images are present. |
| TypeScript SDK and dashboard | Beta | CI builds both and runs a Playwright test of the dashboard against a live backend. |
| Hostile public workloads | Unsupported | Docker and trusted internal execution do not provide a public tenant isolation guarantee. See the [threat model](THREAT_MODEL.md). |

Beta means exercised under the listed conditions. Experimental means a partial implementation or a limited demonstration. Stable requires repeated independent real-infrastructure qualification and a documented upgrade and recovery process. No capability has been promoted to stable.

## PostgreSQL example

The [Compose deployment](../deploy/docker-compose.postgres.yml) starts one PostgreSQL instance and one control plane. It does not provide a replicated database, a gateway or workers. Set FERELD_PG_PASSWORD to a high-entropy URL-safe secret and supply FERELD_API_KEY, FERELD_CLUSTER_TOKEN and FERELD_MASTER_KEY through a private environment. Run from the repository root.

```sh
docker compose -f deploy/docker-compose.postgres.yml config --quiet
docker compose -f deploy/docker-compose.postgres.yml up --build --detach --wait
```

Keep the service private and enroll trusted workers separately. Validate restore and upgrade on disposable infrastructure first. Do not switch an existing SQLite installation by changing the database URL alone.
