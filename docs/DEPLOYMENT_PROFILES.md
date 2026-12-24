# Deployment profiles and support boundaries

Fereld is a developer preview for trusted operators. This is the support reference for the [architecture](ARCHITECTURE.md), [operations guide](production-operations.md) and [qualification record](RELEASE_QUALIFICATION.md). No profile currently carries a production availability guarantee.

| Capability | Status | Scope and evidence required for wider support |
|---|---|---|
| Local compute | Beta | One control plane, SQLite WAL and trusted Docker workers. Use the [quickstart](GETTING_STARTED.md). Run the Linux install and worker CI gates for every release. |
| PostgreSQL persistence | Beta | PostgreSQL 17 and one control plane. CI covers database migration, task recovery and a Docker workload. Back up the database independently of worker storage. |
| Kubernetes | Experimental | The [Helm chart](../deploy/k8s/helm/README.md) with one control plane and SQLite. CI runs a task on a one-node kind cluster. Test GPUs, several nodes and upgrades on your own cluster. |
| Scheduler leadership transfer | Experimental | A standby can acquire a fenced lease while the shared PostgreSQL server survives. Qualify loss of the database, worker routing and gateway before relying on service continuity. |
| Git-backed Compose recovery | Beta | [Supported profile](hosting.md#application-backup-and-verified-restore) with one official PostgreSQL service, pinned images and local named volumes. Require a [rehearsal](REHEARSAL.md) on the actual workload. |
| Local inference | Experimental | Ollama forwarding has been exercised. Independently qualify the model, weights, runtime, permissions and recovery for each deployment. |
| NVIDIA workers | Experimental | A standalone CUDA check does not qualify a Fereld worker. Require a real scheduled task on each declared hardware profile. See the [hardware matrix](HARDWARE_COMPATIBILITY.md). |
| Wallets & Stripe billing | Experimental | Wallet top-ups, Stripe webhook verification, and usage exports are present for pilot workflows without production billing SLAs. |
| LoRA registry & OpenAI-compatible inference endpoint | Experimental | `/v1/models` and `/v1/chat/completions` forwarding and LoRA registration are experimental; qualify per model and runtime. |
| Multiple control planes | Experimental | Multi-replica control plane coordination and leader election require shared PostgreSQL and independent failover qualification. |
| Browser sandbox | Experimental | `/v1/agents/browser/session` runs SSRF-checked headless sessions in isolated `gvisor` containers (`runsc` required on host). |
| Hostile public workloads | Unsupported | Docker and trusted internal execution do not provide a public tenant isolation guarantee. See the [threat model](THREAT_MODEL.md). |

Beta means exercised under the listed conditions. Experimental means a partial implementation or a limited demonstration. Stable requires repeated independent real-infrastructure qualification and a documented upgrade and recovery process. No capability has been promoted to stable.

## PostgreSQL example

The [Compose deployment](../deploy/docker-compose.postgres.yml) starts one PostgreSQL instance and one control plane. It does not provide a replicated database, a gateway or workers. Set FERELD_PG_PASSWORD to a high-entropy URL-safe secret and supply FERELD_API_KEY, FERELD_CLUSTER_TOKEN and FERELD_MASTER_KEY through a private environment. Run from the repository root.

```sh
docker compose -f deploy/docker-compose.postgres.yml config --quiet
docker compose -f deploy/docker-compose.postgres.yml up --build --detach --wait
```

Keep the service private and enroll trusted workers separately. Validate restore and upgrade on disposable infrastructure first. Do not switch an existing SQLite installation by changing the database URL alone.
