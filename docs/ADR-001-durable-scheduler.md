# ADR-001: PostgreSQL-Backed Durable Scheduler with Leases and Fencing Tokens

## Context
OpenModal v1.x relied on in-memory `SystemState` structures (`pending_queue`, `workers`) and SQLite without row-level locking or execution fencing. Multi-replica deployments or worker socket drops could cause split-brain scheduling, duplicate execution, or stale worker completions overwriting newer attempts.

## Decision
1. **Unified Backend (`control_plane/db_backend.py`)**: Support PostgreSQL via `psycopg_pool.ConnectionPool` for production/HA while preserving SQLite WAL for lightweight local deployments.
2. **Atomic Claiming (`control_plane/durable_scheduler.py`)**: Claim tasks using `FOR UPDATE OF t SKIP LOCKED` on PostgreSQL and `BEGIN IMMEDIATE` on SQLite.
3. **Leases & Monotonic Fencing**: Every claim generates a unique `attempt_id` and increments `fencing_token`. Worker completions, failures, logs, and lease renewals are rejected if `lease_owner` or `fencing_token` does not match.
4. **HA Leadership (`control_plane/ha_coordinator.py`)**: Background scheduling, lease reclamation, and cron triggers run strictly on the replica holding the `scheduler_leases` row.
