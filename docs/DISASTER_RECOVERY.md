# Fereld Disaster Recovery & HA Runbook

## 1. PostgreSQL Backup & Point-in-Time Recovery (PITR)

### On-Demand Backup
```bash
python -c "from control_plane.durable_scheduler import DurableScheduler; print(DurableScheduler.backup_database('/var/backups/fereld/backup.dump'))"
```

Backup creation leaves `backup_history.verified` at zero. A successful dump alone cannot establish recoverability. Quiesce writers and copy the artifact directory separately. The database stores blob metadata and ownership, while the files live under `FERELD_ARTIFACTS_DIR`.

### Restore from Backup

Use a fresh, isolated PostgreSQL target. The restore uses `--clean` and replaces matching objects in a single transaction. Keep the source offline during cutover. Set `FERELD_RESTORE_DATABASE_URL` to the destination connection string before running this command.
```bash
python -c "import os; from control_plane.durable_scheduler import DurableScheduler; print(DurableScheduler.restore_database('/var/backups/fereld/backup.dump', target_db_url=os.environ['FERELD_RESTORE_DATABASE_URL']))"
```

Restore the matching artifact directory before connecting a control plane to the destination. Verify application records, download a known artifact, compare its SHA-256 with the original and perform a new write. Record the restore time and the most recent recovered write. Keep traffic off the destination until those checks pass.

### Continuous WAL Archiving (PITR)
Configure PostgreSQL `postgresql.conf`:
```ini
wal_level = replica
archive_mode = on
archive_command = 'cp %p /var/lib/postgresql/wal_archive/%f'
```
To recover to a specific timestamp, restore the base backup and set `recovery_target_time` in `postgresql.auto.conf`.

## 2. Control-Plane Leader Failover & Graceful Draining
- **Leadership Lease:** Active leader holds `scheduler_leases` row `scheduler_leader` with `ttl=15s`.
- **Automatic Failover:** If the leader crashes, any standby replica atomically acquires `scheduler_leader` once `expires_at < now`, incrementing `fencing_token`.
- **Graceful Drain:** Before taking a replica offline for rolling upgrades, call:
  ```bash
  curl -X POST http://localhost:8080/v1/cluster/ha/drain -H "Authorization: Bearer $FERELD_API_KEY"
  ```
  This marks the replica `DRAINING` and immediately releases `scheduler_leader` for zero-wait standby promotion.

## 3. Recover a model directory

Quiesce the writer and use a new version for every snapshot. Include tokenizer, model configuration, manifests and weight files. The artifact service requires a private, trusted deployment with enough storage and a request limit large enough for the largest individual file. The default 32 MiB request limit excludes many weight files. Raising FERELD_MAX_REQUEST_BYTES affects every endpoint. A local registry needs its own independent backup of both PostgreSQL or SQLite metadata and FERELD_ARTIFACTS_DIR.

```sh
fereld artifact upload private-models ./frozen-models --version release-42
fereld artifact show private-models --version release-42
fereld artifact restore private-models ./restored-models --version release-42
```

A directory upload replaces the version's complete manifest after all regular files have uploaded. Empty directories and symlinks cannot be published as a snapshot. Interrupted uploads can leave unreferenced blobs. Do not run concurrent writers against one version. Keep version names distinct because another upload can replace a version.

The restore command requires a new destination. Files are staged in the same parent directory, checked against the registered sizes and SHA-256 digests, then published by directory rename. Keep the parent private to the operator. Point an isolated inference server at the new directory, issue a known request and compare outputs and usage before cutting traffic over. Retain the previous directory for rollback.

## 4. Gateway health

Use `/health/ready` for load balancer membership and `/health/live` for process liveness. A draining server or read-only PostgreSQL session returns HTTP 503 for readiness. Cluster drain requires the root administrator. The probe cannot promote a database replica or reroute an existing connection. Verify routing independently.
