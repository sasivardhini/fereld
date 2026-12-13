# OpenModal 2.0 Production Operations Guide

## Health & Readiness Probes
- Liveness: `GET /healthz`
- Readiness (verifies DB schema): `GET /readyz`
- HA Lease & Replica Status: `GET /v1/cluster/ha/status`
- Redacted Diagnostic Bundle: `GET /v1/ops/diagnostics`

## Rolling Upgrades & Draining
1. Call `POST /v1/cluster/ha/drain` on the replica being upgraded to release `scheduler_leader` cleanly.
2. Replace replica container and verify `GET /readyz` returns `200`.

## Scheduled Backups
Set `OPENMODAL_BACKUP_DIR=/var/backups/openmodal` and `OPENMODAL_BACKUP_INTERVAL_SECONDS=3600` on the control plane; the active scheduler leader automatically writes verified `pg_dump` or SQLite `.backup()` snapshots.
