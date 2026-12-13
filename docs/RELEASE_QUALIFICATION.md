# OpenModal — Release Qualification Matrix

OpenModal is **not** certified `10/10` or enterprise production-ready until all external hardware, cloud, scale, and security gates below pass alongside local tests.

## Verified Locally (Deterministic & Live Local Infrastructure)

- [x] Ruff lint (`control_plane/*.py` & routes): `All checks passed!`
- [x] Full unit & integration suite (`tests/`): `147+` tests OK (`2` env-gated skips: empty-DB migration target & Playwright in `.venv`, both verified separately), `90%` critical-path coverage (`--fail-under=90`)
- [x] Live PostgreSQL 17.11 persistence, `FOR UPDATE` wallet replay lock, and `pg_dump`/`psql` disaster recovery (`test_live_postgres_backup_and_disaster_recovery`)
- [x] Live Docker 29.5.2 + Caddy reverse-proxy deploy, health check, and immutable digest rollback (`test_live_docker_hosting_deploy_healthcheck_and_rollback`)
- [x] Live managed Redis (`redis:7-alpine`) provisioning, auth, and persistent volume survival (`test_live_docker_managed_redis_connectivity`)
- [x] Live multi-process `uvicorn` failover + real WebSocket Docker worker execution (`test_live_multiprocess_control_plane_failover_and_worker_execution`)
- [x] Live FastAPI RBAC hierarchy (`read_only`/`viewer`/`member`/`admin`), cross-tenant isolation, and tamper-resistant audit chain (`test_live_fastapi_rbac_tenant_isolation_and_audit_chain`)
- [x] Live headless Chrome Playwright E2E against built React dashboard (`dashboard-ui/dist`) + live FastAPI backend (`tests/test_dashboard_e2e.py`)

## Pending External Hardware / Cloud / Remote CI Gates

- [ ] Remote GitHub Actions workflow run verification & branch protection enforcement on `main`
- [ ] Live `runsc` gVisor Playwright container execution in CI `gvisor` job & Firecracker/Kata runtime qualification
- [ ] Authorized SkyPilot cloud provisioning (`AWS`/`GCP`/`Azure`/`Runpod`/`Lambda`) & spot recovery
- [ ] Real NVIDIA CUDA execution, multi-GPU scheduling, and vLLM / SGLang inference benchmarks
- [ ] Live Temporal server worker execution & live public ACME HTTPS issuance/renewal
- [ ] 1,000 live connected workers, 100,000 completed remote executions, 7-day reliability soak test, and independent security/penetration audit
