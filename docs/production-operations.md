# Production operations (trusted teams)

Use the [deployment profiles](DEPLOYMENT_PROFILES.md) to select a trusted preview configuration. SQLite is single-node. PostgreSQL supports connection pooling, durable task claims and fenced scheduler leadership. Multi-replica operation remains experimental. Keep the control plane private.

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

Changing the database URL does not migrate SQLite data. Use the offline procedure below and retain a recoverable copy. For PostgreSQL, use pg_dump and pg_restore with a role that owns the application schema. Verify the restore in isolation. Keep one control plane for normal preview deployments. A successful scheduler election requires the shared database to be available. It cannot recover a failed PostgreSQL host or switch traffic. Tasks can execute more than once after interruption. Make external effects idempotent.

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

## Join and revoke a trusted worker

Use a private network with HTTPS or an authenticated tunnel. Keep the operator API key on the control plane. Send only the short-lived enrollment token through a protected channel to the intended host. These commands use curl and jq. Disable shell tracing and use a private session.

On the control plane, set FERELD_CONTROL_PLANE_URL and the platform operator FERELD_API_KEY. Mint a five-minute token for one enrollment.

```sh
curl --fail --silent --show-error \
  -H "Authorization: Bearer $FERELD_API_KEY" -H 'Content-Type: application/json' \
  -d '{"ttl_seconds":300,"max_uses":1}' \
  "$FERELD_CONTROL_PLANE_URL/v1/security/workers/enroll-token" | jq -er .enrollment_token
```

On the second machine, use the same checkout with the agent dependencies and Docker installed. Set FERELD_CONTROL_PLANE_URL to the reachable private endpoint. In Bash, enter the token when prompted and use a unique worker ID. The per-worker credential is passed through the agent's token environment variable. Protect it as a secret and store it in the service manager for subsequent restarts.

```bash
set -eo pipefail
read -rsp 'Enrollment token ' join_token
worker_id=render-node-01
credential=$(printf '%s' "$join_token" | jq -Rs --arg id "$worker_id" '{worker_id:$id,enrollment_token:.}' |
  curl --fail --silent --show-error -H 'Content-Type: application/json' --data-binary @- \
    "$FERELD_CONTROL_PLANE_URL/v1/security/workers/enroll" | jq -er .worker_credential)
unset join_token
FERELD_CLUSTER_TOKEN="$credential" python agent/worker.py --id "$worker_id" --server "$FERELD_CONTROL_PLANE_URL"
```

To revoke the identity on the control plane, run the following command. This disconnects the worker attached to that process and rejects reconnects. It cannot terminate code already executing on a remote host. Stop the agent there too. Cross-replica session invalidation is not qualified.

```sh
curl --fail --silent --show-error -X POST -H "Authorization: Bearer $FERELD_API_KEY" \
  "$FERELD_CONTROL_PLANE_URL/v1/security/workers/render-node-01/revoke"
```
