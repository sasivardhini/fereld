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

### Rehearse a PostgreSQL promotion

Run `bash scripts/rehearse_postgres_promotion.sh` from a checkout with the Python environment active and Docker running. The drill creates a private Docker network, a PostgreSQL 17 primary and a physical streaming replica. It uses random credentials, temporary volumes and loopback ports. It never connects to the configured application database.

After a real Fereld claim, the drill waits for the replica to replay the primary's flushed WAL position. It kills the primary, confirms it has stopped, promotes the replica and obtains a writable connection from the existing Fereld process and pool. The original multi-host DSN stays unchanged. The old attempt must be rejected and the new one must complete exactly once in the task ledger. The timer includes waiting for the five-second task lease to expire.

The drill fails if the measured interval reaches 30 seconds. libpq selects the writable database with `target_session_attrs=read-write`. A deployment can use `postgresql://db-a:5432,db-b:5432/fereld?target_session_attrs=read-write&connect_timeout=3&sslmode=verify-full` with credentials and certificate trust supplied separately. This applies to new connections. Fence the old primary and use an external HA manager for promotion. Reconcile interrupted transactions before resubmission.

The script explicitly performs promotion on one Docker host. It cannot establish automated failover, cross-host availability, a recovery objective under replication lag or exactly-once effects outside the ledger.

### Continuous WAL Archiving (PITR)
Use a physical base backup and a continuous WAL archive for timestamp recovery. A logical dump alone cannot replay WAL. Store the archive on independent durable storage, restrict access to the database service account, and monitor archiver failures. Never overwrite a different segment of the same name. Retain every segment needed by the oldest supported base backup.

For a PostgreSQL 17 rehearsal, enable replica-level WAL and archiving on the source. Verify new segments reach the archive, then take a base backup into a new empty directory with `pg_basebackup -D "$BASE" -X stream` and run `pg_verifybackup "$BASE"`. Use the appropriate source connection environment. Record two committed Fereld writes with a database timestamp from `SELECT clock_timestamp()` between them. Switch WAL with `SELECT pg_switch_wal()` and wait for confirmed archival.

Copy the verified base backup into a fresh isolated data directory. Keep the original intact. Set the following in the copy's `postgresql.auto.conf`, substituting your target timestamp with UTC offset and your read-only archive path.

```ini
archive_mode = off
restore_command = 'cp /mnt/wal_archive/%f %p'
recovery_target_time = '2026-12-20 07:25:58.965808+00'
recovery_target_action = 'promote'
```

Create an empty `recovery.signal` in the copy and start it on its own private socket and port. Keep production clients disconnected. Inspect the database log for the recovery stop time and verify `pg_is_in_recovery()` is false. Only the earlier write should be visible. Check the wallet ledger and workload state, restore matching artifacts, and verify a new write before any cutover. Reconfigure archiving for the new timeline before accepting production traffic.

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
