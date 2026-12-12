# OpenModal Disaster Recovery & HA Runbook

## 1. PostgreSQL Backup & Point-in-Time Recovery (PITR)

### On-Demand Backup
```bash
python -c "from control_plane.durable_scheduler import DurableScheduler; print(DurableScheduler.backup_database('/var/backups/openmodal/backup.dump'))"
```

### Restore from Backup
```bash
python -c "from control_plane.durable_scheduler import DurableScheduler; print(DurableScheduler.restore_database('/var/backups/openmodal/backup.dump'))"
```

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
  curl -X POST http://localhost:8080/v1/cluster/ha/drain -H "Authorization: Bearer $OPENMODAL_API_KEY"
  ```
  This marks the replica `DRAINING` and immediately releases `scheduler_leader` for zero-wait standby promotion.
