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
