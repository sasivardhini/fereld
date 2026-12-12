# OpenModal 2.0 — Development Progress

## Phase 0 — Verify Existing Implementation
- [x] Inspect every module, dependency and database schema ([control_plane/database.py](control_plane/database.py), [control_plane/state.py](control_plane/state.py), [control_plane/routes/](control_plane/routes/), [agent/worker.py](agent/worker.py), [sdk/openmodal/](sdk/openmodal/))
- [x] Run all existing unit, security and integration tests (`24/24` baseline tests passing via `unittest discover -s tests`)
- [x] Verify the latest `main` branch (`e1427fb`)
- [x] Audit all API routes and tenant-authorization boundaries (documented in Phase 0 audit: 23 core tables, route auth coverage across `verify_api_key`, `require_role`, `verify_store_or_api_key`, `verify_cluster_token`, `verify_ws_token`)
- [x] Create prioritized engineering backlog (Phases 1–14)

## Phase 1 — Production Database & Persistence
- [x] PostgreSQL connection pooling using `psycopg_pool` ([control_plane/db_backend.py](control_plane/db_backend.py), [control_plane/requirements.txt](control_plane/requirements.txt))
- [x] Versioned, transactional schema migrations (`schema_migrations` table, v1–v3) ([control_plane/migrations.py](control_plane/migrations.py))
- [x] Schema compatibility, checksum validation, and rollback verification ([control_plane/migrations.py](control_plane/migrations.py), [tests/test_postgres_durable_scheduler.py](tests/test_postgres_durable_scheduler.py))
- [x] Scheduler, lease, outbox, and tenant-scoped database indexes ([control_plane/migrations.py](control_plane/migrations.py))
- [x] Transactional idempotency constraints (`idx_tasks_org_idempotency`, `idx_billing_tx_idempotency`)
- [x] Exact integer cent billing accounting (`balance_cents`, `total_spent_cents`, `amount_cents` with atomic `UPDATE ... WHERE balance_cents >= ?`) ([control_plane/database.py](control_plane/database.py))
- [x] Configurable retention and archival policies (`DurableScheduler.purge_expired_tasks_and_logs`) ([control_plane/durable_scheduler.py](control_plane/durable_scheduler.py))
- [x] PostgreSQL (`pg_dump`/`pg_restore`) and SQLite backup & restoration verified end-to-end ([tests/test_postgres_durable_scheduler.py](tests/test_postgres_durable_scheduler.py))
- [ ] Scheduled cron backup runner & PITR WAL archiving runbook
- [ ] Fix all remaining cross-tenant global primary keys (e.g. `web_endpoints`, `cron_jobs`, `artifacts` composite org keys)
- [ ] Database outage/reconnect chaos test suite

## Phase 2 — Durable Distributed Scheduler
- [x] Persistent task state, worker state (`workers_state`), execution attempts (`task_attempts`), dead-letter queue (`dead_letter_tasks`), org quotas (`org_quotas`), and transactional outbox (`task_outbox`) ([control_plane/durable_scheduler.py](control_plane/durable_scheduler.py))
- [x] Atomic task claiming using PostgreSQL `FOR UPDATE OF t SKIP LOCKED` / SQLite `BEGIN IMMEDIATE`
- [x] Task leases with expiration and renewal (`lease_owner`, `lease_expires_at`, `renew_task_lease`, `renew_worker_leases`)
- [x] Unique execution-attempt IDs (`attempt_id`) and monotonic `fencing_token` enforcement across control plane and worker ([control_plane/state.py](control_plane/state.py), [control_plane/routes/workers.py](control_plane/routes/workers.py), [agent/worker.py](agent/worker.py))
- [x] Reject stale, duplicate, and unauthorized worker messages (`complete_task_attempt`, `fail_task_attempt`, `LOG`/`YIELD` fencing)
- [x] Worker heartbeat monitoring and automatic lease reclamation (`reclaim_expired_leases`, [control_plane/scheduler.py](control_plane/scheduler.py))
- [x] Task priorities and fair tenant scheduling
- [x] Per-organization resource quotas & CPU/RAM/GPU reservations preventing concurrent oversubscription
- [x] Exponential retry backoff with jitter, dead-letter queue (`/v1/tasks/dlq`, `/v1/tasks/dlq/{task_id}/requeue`), execution deadlines (`enforce_task_deadlines`), cancellation, and admission-control backpressure (`429`)
- [ ] Persistent workflow execution state & DAG step recovery integration
- [ ] Control-plane process restart & simultaneous multi-worker failure E2E harness

## Remaining Phases
- [ ] Phase 3 — High availability (real scheduler leadership lease, split-brain prevention, multi-replica routing)
- [ ] Phase 4 — Security and genuine isolation
- [ ] Phase 5 — Coolify-class application hosting
- [ ] Phase 6 — Networking and trusted HTTPS
- [ ] Phase 7 — GPU compute and cloud provisioning
- [ ] Phase 8 — High-performance AI inference
- [ ] Phase 9 — AI agent execution platform
- [ ] Phase 10 — Modern frontend and developer experience
- [ ] Phase 11 — Observability and operations
- [ ] Phase 12 — Enterprise billing and governance
- [ ] Phase 13 — Software engineering excellence
- [ ] Phase 14 — Release qualification
