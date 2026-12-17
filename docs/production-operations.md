# Production operations (trusted teams)

Fereld 1.8 is a developer preview for trusted teams. Do not expose it as an untrusted public compute service. PostgreSQL is an opt-in persistence backend. Real cloud provisioning, active-active failover, payment reconciliation and hardware-virtualized workload isolation are not implemented. See [CAPABILITIES.md](CAPABILITIES.md) for the support status of each feature.

## Health checks

- `GET /health/live`: process liveness.
- `GET /health/ready`: verifies the configured database connection and tasks table; returns HTTP 503 if unavailable.
- `GET /v1/cluster/ha/status`: HA lease and replica status.
- `POST /v1/cluster/ha/drain`: gracefully release `scheduler_leader` before a rolling upgrade.
- `GET /v1/ops/diagnostics`: redacted diagnostic bundle.
- Neither health probe verifies worker capacity, GPU health, or availability of every downstream service.

## Consistent database backups

Run from the repository root on the machine that owns the database:

```sh
python scripts/backup_sqlite.py /path/to/fereld.db /secure/backups/fereld-2026-12-12.db
```

Use a unique destination name on each invocation. The script takes a SQLite online backup, checks integrity and refuses to overwrite an existing file. Store copies off-host, encrypted, with restricted access. The database contains sensitive information.

Back up worker volumes, artifacts and secrets configuration separately. Test restoration on an isolated instance before relying on these backups. Stop the control plane before replacing its database; preserve the old database and its sidecars as a unit and restore into a fresh directory without stale WAL files. Point FERELD_DB_PATH to the restored database (unset FERELD_DATABASE_URL if set). Restart and check readiness and task recovery. Do not allow two control planes to schedule from the same restored state.

## Public HTTPS via an external reverse proxy

For a trusted team with a DNS name and a reachable Linux host, run the control plane on loopback with explicit strong API and worker credentials. Use a separately installed Caddy instance to terminate TLS; example Caddyfile:

```caddyfile
compute.example.com {
    reverse_proxy 127.0.0.1:8080
}
```

Replace the hostname with your own DNS name, point DNS at the proxy, allow inbound TCP 80/443, and restrict direct access to port 8080. Caddy can obtain a public certificate when its ACME prerequisites are satisfied. WebSocket connections are proxied as well. Configure workers and SDK clients with the HTTPS control-plane URL; test task dispatch, streaming and reconnects before deployment.

This is an external TLS deployment recipe, not automatic certificate issuance for arbitrary application domains. Do not use unrestricted on-demand TLS or expose the control plane to untrusted users. Review forwarded header trust and firewall rules.

## Billing and capacity

Manual wallet credits are root-admin only. Usage debits with a task ID are idempotent per organization and conflicting repeated amounts are rejected. Automatic Stripe credits remain disabled pending server-side payment ownership binding and verified reconciliation. Existing balances and floating-point ledger storage are retained; these are not a financial-grade accounting system.

Only real joined workers provide capacity. Setting a cloud provider name alone does not enable provisioning.

## Release gates

Before calling the platform production-ready, validate security boundaries, end-to-end NVIDIA GPU execution, multi-worker loss recovery, backup/restore, real HTTPS, queue throughput, latency under representative concurrent workloads, and recovery after control-plane failure. The unit suite is necessary but not sufficient.

## API credential storage and upgrade

The database now stores a one-way SHA-256 digest of each API key rather than the replayable key itself. Newly generated keys are high-entropy random values, returned only at creation. Existing keys are migrated during database initialization and keep working without changing client configuration. Key listings no longer display token fragments. Root credentials are authenticated against current configuration, not a stale database record.

Before upgrading, take a restricted, encrypted backup and test the migration on a copy. Older releases cannot authenticate hashed tenant keys; do not roll back the application alone without a compatible database restoration. Previous backups, SQLite free pages and WAL files may still contain historical plaintext keys; rotate credentials if exposure is suspected and follow your organization's storage-retention procedures. This migration is not full database encryption or secret-manager integration.

## PostgreSQL persistence (preview)

The default database remains SQLite. To start a new single-control-plane installation using PostgreSQL 17, install the control-plane requirements, create an empty database and dedicated database account, then configure the service environment with FERELD_DATABASE_URL=postgresql://USER:PASSWORD@HOST:5432/DB. Use a securely stored credential and TLS with certificate verification for remote PostgreSQL connections; never commit the connection string. Schema initialization is transactional and uses PostgreSQL advisory locks to serialize schema changes, wallet writes, queue pops and volume claims. Runtime SQL uses bound parameters and explicit conflict handling. PostgreSQL uses 64-bit integers and double precision for the shared schema's SQLite numeric fields.

An unreachable or invalid PostgreSQL configuration fails instead of falling back to SQLite. Readiness checks the configured database, and the HA status reports the actual backend, not an active-active cluster.

Existing SQLite deployments are not automatically migrated; changing the environment variable alone starts against a different database. Use the offline migration procedure below. Preserve the old database and application data. For PostgreSQL use pg_dump/pg_restore and test restoration on an isolated instance; the SQLite backup script must not be used for PostgreSQL. Ensure an appropriately scoped DB role owns its schema. With PostgreSQL the control plane uses a connection pool, claims tasks with `FOR UPDATE SKIP LOCKED`, and elects one scheduler leader through a lease with a monotonic fencing token. Leader failover has only been measured with two control-plane processes on one host (0.62 s). Running replicas on separate machines is not qualified, so for production use one control-plane process unless you have tested your own failure cases. Task execution is at-least-once: a retried function can run twice, so make external side effects idempotent. The PostgreSQL-specific CI job exercises a disposable database and a separate real Docker execution database.

### Offline SQLite to PostgreSQL migration

1. Stop submissions, drain running tasks, and stop the control plane and workers. Keep the target service stopped.
2. Make a verified SQLite backup with the existing backup tool. If it uses an older schema, upgrade a copy using the current SQLite release before migration.
3. Create a dedicated, empty PostgreSQL database/schema with a suitably scoped role and configure its URL securely in FERELD_DATABASE_URL. Preserve the existing control-plane credentials.
4. From the repository root, run:

```sh
python -m scripts.migrate_sqlite_to_postgres /secure/backups/fereld.db --confirm-offline
```

The migration reads a consistent SQLite snapshot, checks integrity and schema, refuses a nonempty target, copies all known tables in foreign-key order in one transaction, checks row counts and advances identity sequences. A failure rolls back the target transaction. It will refuse incompatible schemas, orphan foreign keys, or unknown tables rather than silently discarding data. It does not modify the source. Backups and migrated rows include secrets; protect access to both.

Verify credentials, queue state, artifacts and application endpoints in an isolated environment before switching clients. External artifacts, local worker volumes, certificate files and application databases are not copied. Restore/copy them separately. Rollback means stopping the new installation and restoring the old SQLite snapshot; any writes after the cutover will not be automatically replicated back to SQLite.

### Python serialization compatibility

Serialized Python functions require a compatible Python interpreter in the client and task container. In particular, Python 3.11 function code cannot generally be deserialized by Python 3.10. Select an image with the same Python minor version as the submitting SDK, such as python:3.11-slim for a Python 3.11 client. This limitation does not apply to ordinary shell commands executed in a sandbox. The runtime smoke test selects its Python image to match the client and is not a claim of cross-version serialization compatibility.
