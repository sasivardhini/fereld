# Fereld architecture

See [deployment profiles](DEPLOYMENT_PROFILES.md) for support boundaries. This page describes implementation details.

Fereld is a self-hosted AI infrastructure platform built around a FastAPI control plane, PostgreSQL-backed durable state, and Docker/sandbox worker agents.

## Core Components

- **Control Plane (`control_plane/main.py`, `control_plane/routes/*`)**: FastAPI REST & WebSocket server exposing task submission, hosting (`/v1/hosting/*`), agent workspaces/workflows/browser sandboxes (`/v1/agents/*`, `/v1/workflows/*`), billing (`/v1/billing/*`), security (`/v1/security/*`), and cluster HA status (`/v1/cluster/ha/status`).
- **Persistence & Migrations (`control_plane/db_backend.py`, `control_plane/migrations.py`, `control_plane/database.py`)**: Unified SQLite (dev/single-node) and PostgreSQL (`psycopg_pool`) backend with versioned migrations (`v1`–`v11`), `FOR UPDATE` row locking, and integer-cent wallet/billing accounting.
- **Durable Scheduling & HA (`control_plane/durable_scheduler.py`, `control_plane/ha_coordinator.py`, `control_plane/scheduler.py`)**: PostgreSQL `SKIP LOCKED` atomic task claiming, monotonic fencing tokens on `"scheduler_leader"` and task leases, cross-replica worker message routing, and graceful draining (`await scheduler.drain()`).
- **Application Hosting & Gateway (`control_plane/hosting.py`, `control_plane/build_runner.py`, `control_plane/networking.py`)**: Git commit checkout, bounded-memory subprocess build execution (`deque` ring buffer + process-group cancellation), immutable digest tracking, Caddy validation/atomic cutover/rollback, and Docker managed database provisioning.
- **Worker Agent (`agent/worker.py`)**: WebSocket worker executing remote Python functions and isolated sandboxes (`docker`, fail-closed `gvisor`/`runsc`, and fail-closed `kata`/`firecracker`, which are untested; see [deployment profiles](DEPLOYMENT_PROFILES.md)).
- **Browser Sandbox Isolation (`control_plane/agent_platform.py`)**: Browser sessions execute strictly outside the control plane in hardened containers with DNS public-IP checks, `max_redirects=0` redirect validation, and fail-closed container network egress (`FERELD_BROWSER_EGRESS_NETWORK` / `FERELD_BROWSER_EGRESS_PROXY` / `--network=none`).
- **Clients & UI (`sdk/`, `sdk-ts/`, `dashboard-ui/`)**: Python SDK & CLI, TypeScript SDK (`@fereld/sdk`), and React + TypeScript dashboard SPA.
