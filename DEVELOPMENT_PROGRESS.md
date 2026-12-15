# OpenModal 2.0 — Development Progress

## Current execution gate

`codex/provider-trust-ci` and PR #12 (`.github/workflows/ci.yml` YAML repair + Linux Caddy host-network fix) have been merged into `main`, and fake `apply_manifest` / `teardown_manifest` lifecycle stubs were removed so manifests validate and plan honestly. Locally on Python 3.10 with PostgreSQL and live Docker (`OPENMODAL_REQUIRE_POSTGRES=1`, `OPENMODAL_REQUIRE_LIVE_DOCKER=1`), `150/153` `unittest` checks pass (with `2` environment-gated skips: `test_dashboard_e2e` inside `.venv` and `test_offline_migration_retains_rows_and_refuses_overwrite`, plus `1` local offline download error in `test_live_temporal_timer_worker_status_cancellation_and_ownership`), `tests.test_dashboard_e2e` passes (`1/1` in `python3` with Playwright), `ruff check control_plane/ scripts/ sdk/openmodal/` passes with zero errors, and critical-path coverage is `90%` (`3143` statements, `323` missed). Remote GitHub Actions CI confirmation on `main` and external GPU/multi-node/customer-validation gates remain open.

## Phase 0 — Verify Existing Implementation
- [x] Inspect every module, dependency and database schema ([control_plane/database.py](control_plane/database.py), [control_plane/state.py](control_plane/state.py), [control_plane/routes/](control_plane/routes/), [agent/worker.py](agent/worker.py), [sdk/openmodal/](sdk/openmodal/))
- [x] Run all existing unit, security and integration tests (`24/24` baseline tests passing via `unittest discover -s tests`)
- [x] Verify the latest `main` branch (`e1427fb`)
- [x] Audit all API routes and tenant-authorization boundaries (documented in Phase 0 audit: 23 core tables, route auth coverage across `verify_api_key`, `require_role`, `verify_store_or_api_key`, `verify_cluster_token`, `verify_ws_token`)
- [x] Create prioritized engineering backlog (Phases 1–14)

## Phase 1 — Production Database & Persistence
- [x] PostgreSQL connection pooling using `psycopg_pool` ([control_plane/db_backend.py](control_plane/db_backend.py), [control_plane/requirements.txt](control_plane/requirements.txt))
- [x] Versioned, transactional schema migrations (`schema_migrations` table, v1–v11) ([control_plane/migrations.py](control_plane/migrations.py))
- [x] Schema compatibility, checksum validation, and rollback verification ([control_plane/migrations.py](control_plane/migrations.py), [tests/test_postgres_durable_scheduler.py](tests/test_postgres_durable_scheduler.py))
- [x] Scheduler, lease, outbox, and tenant-scoped database indexes ([control_plane/migrations.py](control_plane/migrations.py))
- [x] Transactional idempotency constraints (`idx_tasks_org_idempotency`, `idx_billing_tx_idempotency`)
- [x] Exact integer cent billing accounting (`balance_cents`, `total_spent_cents`, `amount_cents` with atomic `UPDATE ... WHERE balance_cents >= ?`) ([control_plane/database.py](control_plane/database.py))
- [x] Configurable retention and archival policies (`DurableScheduler.purge_expired_tasks_and_logs`) ([control_plane/durable_scheduler.py](control_plane/durable_scheduler.py))
- [x] PostgreSQL (`pg_dump`/`pg_restore`) and SQLite backup & restoration verified end-to-end ([tests/test_postgres_durable_scheduler.py](tests/test_postgres_durable_scheduler.py))
- [x] Fix cross-tenant global primary keys (`web_endpoints`, `cron_jobs`, `artifacts` composite org keys) ([control_plane/migrations.py](control_plane/migrations.py), [control_plane/database.py](control_plane/database.py))
- [x] Database outage/reconnect recovery test (`psycopg_pool` connection drop & recovery) ([tests/test_phase3_ha.py](tests/test_phase3_ha.py))
- [x] Disaster recovery & PITR WAL archiving runbook ([docs/DISASTER_RECOVERY.md](docs/DISASTER_RECOVERY.md))
- [x] Scheduled backup runner (`OPENMODAL_BACKUP_DIR` / `OPENMODAL_BACKUP_INTERVAL_SECONDS`) ([control_plane/scheduler.py](control_plane/scheduler.py))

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
- [x] Multi-replica-safe startup recovery (`prepare_startup_recovery` preserves active unexpired worker leases), monotonic fencing tokens across release/reacquisition, stale `IN_FLIGHT` replica message reclamation, and real multi-process leadership fencing test ([control_plane/database.py](control_plane/database.py), [control_plane/ha_coordinator.py](control_plane/ha_coordinator.py), [tests/test_phase2_9_13_14_gates.py](tests/test_phase2_9_13_14_gates.py))
- [ ] Multi-node control-plane network partition & sustained soak test
- [x] Persistent workflow execution state & DAG step recovery integration (`PersistentWorkflowEngine`, `dag_workflow_runs`, `dag_workflow_steps`, `/v1/workflows/dag`) ([control_plane/durable_scheduler.py](control_plane/durable_scheduler.py), [control_plane/routes/platform.py](control_plane/routes/platform.py))

## Phase 3 — High Availability
- [x] Real scheduler leadership lease (`scheduler_leases` table, atomic compare-and-swap) ([control_plane/ha_coordinator.py](control_plane/ha_coordinator.py))
- [x] Prevent split-brain scheduling (only active lease holder runs global scheduling, lease reclamation & cron) ([control_plane/scheduler.py](control_plane/scheduler.py))
- [x] Support multiple control-plane API replicas & separate worker connections from scheduling authority
- [x] Cross-replica worker message routing (`replica_messages` table, delivery-attempt-fenced ack/nack, stale `IN_FLIGHT` reclamation, and dead-replica rerouting via `HACoordinator.reroute_dead_replica_messages`) ([control_plane/ha_coordinator.py](control_plane/ha_coordinator.py), [control_plane/scheduler.py](control_plane/scheduler.py))
- [x] Graceful shutdown and workload draining (`POST /v1/cluster/ha/drain`, `lifespan` lease release) ([control_plane/routes/cluster_ha.py](control_plane/routes/cluster_ha.py), [control_plane/main.py](control_plane/main.py))
- [x] Automatic leader failover on crash or graceful release ([tests/test_phase3_ha.py](tests/test_phase3_ha.py))
- [x] Disaster recovery runbook ([docs/DISASTER_RECOVERY.md](docs/DISASTER_RECOVERY.md))

## Phase 4 — Security and Genuine Isolation
- [x] Audit API routes & enforce `read_only` role consistently across `GET /v1/sandboxes`, `GET /v1/billing/*`, `GET /v1/security/audit-logs` ([control_plane/routes/sandboxes.py](control_plane/routes/sandboxes.py), [control_plane/routes/billing.py](control_plane/routes/billing.py), [control_plane/routes/security.py](control_plane/routes/security.py))
- [x] Individual worker identity, short-lived enrollment tokens, and revocation (`WorkerIdentityManager`, `/v1/security/workers/*`, `/ws/worker`) ([control_plane/security.py](control_plane/security.py), [control_plane/routes/workers.py](control_plane/routes/workers.py))
- [x] Encrypt sensitive secrets at rest (`enc_v1:...` authenticated encryption) ([control_plane/security.py](control_plane/security.py), [control_plane/database.py](control_plane/database.py))
- [x] Tamper-resistant hash-chained audit logs (`audit_logs`, `AuditLog.verify_chain`) ([control_plane/security.py](control_plane/security.py), [control_plane/routes/security.py](control_plane/routes/security.py))
- [x] Rate limiting (`SlidingWindowRateLimiter`) and request-size limits (`security_limits_middleware`) ([control_plane/main.py](control_plane/main.py))
- [x] SSRF & path traversal guards (`validate_outbound_url`, `safe_join_path`) ([control_plane/security.py](control_plane/security.py))
- [x] Eliminate misleading microVM capability labels & fail closed when `gvisor`/`runsc`, `kata`, or `firecracker` is requested without host runtime support; block host Docker socket mounts ([agent/worker.py](agent/worker.py))
- [x] Adversarial security & isolation test suite ([tests/test_phase4_security.py](tests/test_phase4_security.py))
- [x] OpenID Connect (OIDC) JWT verification & OpenBao external secret manager KVv2 adapter ([control_plane/enterprise_auth.py](control_plane/enterprise_auth.py))

## Phase 5 — Coolify-Class Application Hosting
- [x] Persistent deployment control plane (`projects`, `environments`, `hosted_apps`, `app_deployments`, `app_volumes`, `managed_services`, `webhook_deliveries`) ([control_plane/migrations.py](control_plane/migrations.py), [control_plane/hosting.py](control_plane/hosting.py), [control_plane/routes/hosting.py](control_plane/routes/hosting.py))
- [x] Signed, replay-resistant GitHub webhooks (`X-Hub-Signature-256` + `X-GitHub-Delivery` deduplication) triggering durable deployment tasks with exact commit SHA checkout & build-failure abort (`trigger_webhook_deployments`, `execute_webhook_deploy_task`)
- [x] Immutable OCI image-digest deployments (distinguishing local Docker IDs vs registry manifest digests, distributed per-app `HACoordinator` deployment locks with background lease renewal & pre-side-effect fencing checks, distributed `gateway_config_lock` across apps, fail-closed gateway reload/timeout rollback) & exact image-digest rollback redeployment
- [x] Non-blocking webhook deployment executor (`asyncio.to_thread` + `await scheduler.drain()` wired into FastAPI `lifespan`, excluded from compute worker claims & generic compute lease reclamation, individual job claiming with lease renewal, propagated task-lease fencing, and expired-lease crash recovery) (`HostingPlatform.process_pending_webhook_deployments`)
- [x] Managed database & marketplace service templates (`postgres`, `redis`, `mysql`, `mongodb`, `qdrant`, `minio`) with `PENDING_PROVISION` until container launch succeeds (`RUNNING`)
- [x] BuildKit / Docker Compose / Buildpacks build runner (`control_plane/build_runner.py`) ([control_plane/build_runner.py](control_plane/build_runner.py))
- [x] Live Docker hosting integration verified end-to-end (`test_live_docker_hosting_deploy_healthcheck_and_rollback`, `scripts/ci_hosting_smoke.sh`, `scripts/ci_host_releases.sh`) ([tests/test_phase2_9_13_14_gates.py](tests/test_phase2_9_13_14_gates.py))

## Phase 6 — Networking and Trusted HTTPS
- [x] Managed Caddyfile & Traefik v3 dynamic gateway config generation with HTTP->HTTPS, SSE/WS streaming (`flush_interval -1`), and health checks ([control_plane/networking.py](control_plane/networking.py), [control_plane/routes/hosting.py](control_plane/routes/hosting.py))
- [x] Domain ownership DNS TXT verification token & tenant-isolated internal service discovery (`resolve_internal_service`)
- [ ] Live ACME Let's Encrypt production DNS-01/HTTP-01 issuance & renewal integration test

## Phase 7 — GPU Compute and Cloud Provisioning
- [x] GPU UUID inventory, MIG profile tracking, VRAM-aware placement & ordered GPU fallback preferences ([control_plane/gpu_manager.py](control_plane/gpu_manager.py), [control_plane/routes/platform.py](control_plane/routes/platform.py))
- [x] SkyPilot multi-cloud spec generator (`aws`, `gcp`, `azure`, `runpod`, `lambda`) with `max_hourly_usd` spend-cap guard
- [ ] Live CUDA tensor execution & multi-GPU cloud worker provisioning (requires authorized GPU/cloud hardware)

## Phase 8 — High-Performance AI Inference
- [x] Token usage & TTFT metering (`InferenceMeter`, `token_usage_logs`, `/v1/inference/usage`) and SHA-256 artifact integrity verification ([control_plane/agent_platform.py](control_plane/agent_platform.py))
- [ ] Live vLLM / SGLang / llama.cpp TTFT & TPS hardware benchmarks

## Phase 9 — AI Agent Execution Platform
- [x] Persistent agent workspaces (`agent_workspaces`), state checkpoints, pause/resume, and human approval gates (`approval_gates`, `/v1/agents/*`) ([control_plane/agent_platform.py](control_plane/agent_platform.py), [control_plane/routes/platform.py](control_plane/routes/platform.py))
- [x] Strict TypeScript SDK (`sdk-ts/src/index.ts`, `sdk-ts/tsconfig.json`, `sdk-ts/package.json` emitting JS + `.d.ts`)
- [x] Temporal workflow adapter config & browser sandbox isolation moved out of control plane into `gVisor`/`Kata`/`Firecracker` containers with DNS-rebind, `max_redirects=0` redirect, and egress allowlist guards (`TemporalWorkflowAdapter`, `BrowserSandboxRunner.execute_session`, `POST /v1/agents/browser/session`) ([control_plane/agent_platform.py](control_plane/agent_platform.py), [control_plane/routes/platform.py](control_plane/routes/platform.py), [tests/test_phase2_9_13_14_gates.py](tests/test_phase2_9_13_14_gates.py))
- [ ] Live Temporal server worker execution & live `runsc` Playwright container run in CI `gvisor` job

## Phase 10 — Modern Frontend & Developer Experience
- [x] Standalone React + TypeScript SPA dashboard with entry points (`dashboard-ui/index.html`, `dashboard-ui/src/main.tsx`, `dashboard-ui/vite.config.ts`, `dashboard-ui/src/App.tsx`)
- [x] Browser E2E UI tests (`tests/test_dashboard_e2e.py` via Playwright) & committed `package-lock.json` lockfiles (`sdk-ts/package-lock.json`, `dashboard-ui/package-lock.json`) verified with `npm ci` in `.github/workflows/ci.yml` (`ts-and-ui` job)
- [x] TypeScript SDK (`@openmodal/sdk`) ([sdk-ts/src/index.ts](sdk-ts/src/index.ts))
- [x] One-command installer ([install.sh](install.sh)) and production PostgreSQL Docker Compose template ([deploy/docker-compose.postgres.yml](deploy/docker-compose.postgres.yml))

## Phase 11 — Observability and Operations
- [x] Structured JSON logging, `X-Correlation-ID` propagation, secret-redacted diagnostic bundle (`/v1/ops/diagnostics`), and Grafana dashboard template ([control_plane/observability.py](control_plane/observability.py), [deploy/grafana/openmodal-dashboard.json](deploy/grafana/openmodal-dashboard.json))
- [x] Alertmanager webhook (`send_alertmanager_alert`) & OTLP/HTTP span export (`export_otlp_span`) with secret redaction verified against local HTTP collector ([control_plane/observability.py](control_plane/observability.py), [tests/test_phase2_9_13_14_gates.py](tests/test_phase2_9_13_14_gates.py))

## Phase 12 — Enterprise Billing and Governance
- [x] Exact integer cent accounting, atomic wallet deductions, and idempotent top-ups ([control_plane/database.py](control_plane/database.py))
- [x] Stripe Checkout session API (`POST /v1/billing/checkout-binding` fail-closed without `OPENMODAL_STRIPE_API_KEY`) & concurrency-safe webhook reconciliation (`FOR UPDATE` + conditional `refunded_cents` update) against `payment_bindings` with `payment_intent_id`/`charge_id` mapping, payment-level deduplication (`PENDING -> SETTLED`), cumulative refund delta tracking, and atomic idempotency ([control_plane/database.py](control_plane/database.py), [control_plane/routes/billing.py](control_plane/routes/billing.py))
- [x] Per-organization monthly budgets (`POST/GET /v1/billing/budget`) and per-project cost allocation (`GET /v1/billing/cost-allocation`) ([control_plane/database.py](control_plane/database.py), [control_plane/routes/billing.py](control_plane/routes/billing.py))

## Phase 13 — Software Engineering Excellence
- [x] Ruff configuration (`pyproject.toml`, passing with 0 errors across core/new `control_plane/` modules), pre-commit config (`.pre-commit-config.yaml`), GitHub Actions CI workflow (`.github/workflows/ci.yml`), strict TypeScript config (`sdk-ts/tsconfig.json`, `dashboard-ui/tsconfig.json`), ADR (`docs/ADR-001-durable-scheduler.md`), and vulnerability disclosure (`SECURITY.md`)
- [x] 1,000-task concurrent PostgreSQL throughput test (`12` worker threads, `tests/test_phase10_to_14_complete.py`)
- [x] Measured coverage: `90%` across 12 core/new `control_plane/` modules (`1734` stmts, `171` miss; full suite `119` tests OK, `9` env-gated skips)
- [x] Trivy CLI vuln/secret/misconfig scan (`--exit-code 1` on CRITICAL), `cyclonedx-bom` SBOM generation, unique matrix artifact names, Cosign keyless signing on tags, Python 3.10+3.11 CI matrix, and `coverage report --fail-under=90` gate in CI ([.github/workflows/ci.yml](.github/workflows/ci.yml))
- [ ] 1,000-worker soak tests

## Phase 14 — Release Qualification
- [x] Supported deployment profiles & production operations guides ([docs/DEPLOYMENT_PROFILES.md](docs/DEPLOYMENT_PROFILES.md), [docs/PRODUCTION_OPERATIONS.md](docs/PRODUCTION_OPERATIONS.md))
- [x] Tested `1,000` registered workers + `100,000` queued tasks in PostgreSQL 17.11 with concurrent `SKIP LOCKED` claims ([tests/test_phase10_to_14_complete.py](tests/test_phase10_to_14_complete.py))
- [x] Verified live Docker managed Redis + Postgres container provisioning & encrypted credential connectivity (`test_live_docker_managed_redis_connectivity`, `test_live_docker_managed_postgres_connectivity`), live PostgreSQL `pg_dump`/`psql` disaster recovery (`test_live_postgres_backup_and_disaster_recovery`), full V1+V2 offline SQLite-to-PostgreSQL migration (`test_offline_migration_retains_rows_and_refuses_overwrite` across all 53 tables + sequence sync), `UnifiedConnection.__exit__` commit error propagation, `GIT_ASKPASS` secret-free CLI auth, strict 2xx/non-redirect/deployment-header `OPENMODAL_GATEWAY_PROBE_URL` pre-retirement traffic probing & rollback, streaming + Bearer-authed inference forwarding, live Caddy HTTPS TLS + GitLab replay-protected webhook + multi-process Uvicorn control-plane failover + real WebSocket worker + Docker task execution (`test_live_multiprocess_control_plane_failover_and_worker_execution`), live FastAPI RBAC/tenant-isolation/audit-chain E2E, live Jaeger v2 OTLP trace ingestion & `/metrics`, `--internal` + proxy browser egress enforcement, and `143` tests OK (`90%` critical-path coverage across 12 `control_plane/` modules)
- [x] Reproducible local benchmark suite (`scripts/benchmark_suite.py`, `docs/benchmark_results.json`, `docs/BENCHMARK_RESULTS.md`) against PostgreSQL `17.11` & Docker `29.5.2`: concurrent API submission (`100` reqs @ `8` workers) `p50=57.93ms`, `p95=164.58ms`, `120.8 req/s`; real Docker compute task (`python:3.10-slim`) `cold=2085.86ms`, `warm=83.27ms`; automatic production `scheduler_leader` takeover `1.754s` (`fence 1 -> 2`); see `docs/RELEASE_QUALIFICATION.md` and `docs/ARCHITECTURE.md`
- [ ] Sustained 1,000-live-worker 7-day reliability soak test, live NVIDIA GPU / vLLM / SGLang benchmarks, authorized SkyPilot cloud provisioning, live ACME public TLS, Firecracker/Kata host validation, remote GitHub Actions CI run verification & branch protection enforcement, and independent security audit (OpenModal is NOT marked production-ready until these external gates pass)
