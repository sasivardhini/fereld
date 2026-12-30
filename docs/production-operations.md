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

The control plane rejects HTTP requests whose declared Content-Length exceeds FERELD_MAX_REQUEST_BYTES and also counts bytes consumed by request handlers, including chunked requests. It does not read unused request bodies just to count them, and it does not limit WebSocket messages or decompressed data. Keep ingress request and connection limits configured separately.

Artifact blob uploads are streamed to a temporary file and verified before publication. The existing FERELD_MAX_REQUEST_BYTES limit (32 MiB by default) also applies to uploads without Content-Length. The SDK checks the file size during deduplication so an oversized new upload can fail before transmitting its body. Uploads still require a single request per blob. SDK transfers also use bounded reads and verify the blob before replacing an existing destination file. Registration derives byte counts from stored blobs. A download streams the verified file descriptor, so a simultaneous pathname replacement cannot substitute new bytes. Use a new, empty destination for a directory restore and verify it before switching traffic.

Retry an interrupted download with the same credentials, URL and final destination. Concurrent restores to different destinations have independent locks and partial files. A restore publishes the directory only after all files verify. Completed files in a discarded staging directory may transfer again. Partial files from earlier builds that used only the basename for identification are no longer reused for directory restores. Remove stale partials only after confirming that no transfer is active.

A version identifies one complete manifest within its organization while registered. Publish all files in one `upload_dir` call, or call `upload_file` for a single-file version. An identical retry succeeds. A competing manifest gets HTTP 409. Use a new version for changes, including additions. The read alias `latest` cannot be registered or deleted. Explicit deletion permits reuse of that version, so retain a separate digest record where permanent retention is required.

## Storage and monitoring boundaries

On local POSIX filesystems Fereld syncs staged data, performs an atomic rename, and syncs the destination directory before acknowledging a volume file, blob, or database backup. The service reserves `.fereld-uploads` under the volume root and blob directory. Before upgrading, relocate any user volume with that name. The service user must own these private directories. File locks protect live uploads. After process loss, the next upload under the same root removes abandoned staging files. A directory mounted on a different filesystem from its staging root cannot be replaced atomically. Validate crash durability and advisory locking on each storage backend. This does not make concurrent writes to the same file transactional. The S3/MinIO volume integration uses operator-configured synchronization around tasks; explicit SDK reload/commit methods raise NotImplementedError rather than silently succeeding. Configured S3 downloads refresh even same-size objects and replace files after the SDK completes the transfer with response checksum validation when supported. Successful task results are acknowledged only after required volume uploads finish; failed or canceled tasks do not intentionally publish their volume changes. Transfers are not a multi-file transaction, do not synchronize deletions, and can leave partial remote updates on a later failure. Use a single writer per volume and do not rely on this preview for simultaneous writers or transactional shared storage.

Snapshot.create serializes trusted Python objects to a local file with a checksum and atomic replacement. Snapshot.restore verifies new-format checksums before deserialization; older trusted snapshots remain readable without checksum protection. A checksum detects accidental corruption, not malicious modification. Never load untrusted pickle data. Snapshots are not process checkpoints, cross-worker replication, or a guaranteed cold-start speedup.

The /metrics endpoint covers every organization and is open by default, for scraping on a private network. If others can reach the control plane, set `FERELD_METRICS_TOKEN` and give Prometheus the same bearer token. Task and workflow status counts are gauges (workflow counts cover up to 100 recent records). Empty duration populations report NaN and a zero sample count. Worker heartbeat age is measured on the control plane and replaces the misleading ping metric; it is not network RTT. GPU metrics include a device index to distinguish identical cards. Update monitoring queries when upgrading.

## Release gates

Before calling the platform production-ready, validate security boundaries, end-to-end NVIDIA GPU execution, multi-worker loss recovery, backup/restore, real HTTPS, queue throughput, latency under representative concurrent workloads, and recovery after control-plane failure. The unit suite is necessary but not sufficient.

## Status and task response boundaries

The polling endpoint `/api/status` returns task, endpoint and schedule summaries rather than execution inputs or outputs. Fetch task results from `/v1/tasks/{task_id}` and logs from the dedicated logs endpoint. Task detail no longer returns resolved environment variables, inline secrets, original serialized function payloads, invocation bodies or image build recipes. Results, logs and debug contexts may still contain workload-supplied sensitive data; grant inspection access only to trusted users. The trusted-worker requirement is unchanged.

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

Serialized Python functions require a compatible Python interpreter in the client and task container. In particular, Python 3.11 function code cannot generally be deserialized by Python 3.10. Without `image=`, Fereld uses the image that matches your Python, and it warns when an official Python image does not match. If you build your own image, give it the same Python minor version, such as 3.11 for a Python 3.11 client. This limitation does not apply to ordinary shell commands executed in a sandbox. The runtime smoke test selects its Python image to match the client and is not a claim of cross-version serialization compatibility.

## Join and revoke a trusted worker

Start on Linux or macOS with Docker running and [uv](https://docs.astral.sh/uv/) available. The following commands use the published package. For an installed CLI, use `fereld` in place of `uvx fereld@latest`. Check your CLI profile first. A saved remote login or FERELD_CONTROL_PLANE_URL can point your CLI at a different control plane.

### Machine A

```sh
uvx fereld@latest setup
uvx fereld@latest worker verify
uvx fereld@latest worker invite
```

The local control plane binds to 127.0.0.1:8080 by default. Setup checks Docker and waits for database readiness and local worker registration. The verification task uses the client's Python minor version in Docker. Allow time for the first image pull. The invitation expires after five minutes and can be redeemed once. Share it privately. Only invite machines you trust with application code and data.

### Machine B

Use a trusted SSH account on A with TCP forwarding allowed. Check the host key independently and set up key-based SSH access first. Use a dedicated account restricted to forwarding to 127.0.0.1:8080 where possible. The worker requires Docker access and will execute code submitted to A.

```sh
uvx fereld@latest worker join --ssh user@machine-a --region remote
```

Paste the invitation at the hidden prompt. Never paste the administrator key. For automation, pass `--token /path/to/invitation` with an owner-only file (mode 0600) on first enrollment. Remove the file after use. The worker runs in the foreground and uses local port 18080 for the tunnel. Keep it open. For a control plane already served over HTTPS use `--server https://your-host.example` instead of `--ssh`. Remote plaintext HTTP is rejected.

The per-server identity file in ~/.fereld/workers is private to the worker user. Restart with the same join command and destination to reuse it. Protect the SSH configuration and do not repoint a saved alias at another server. After revocation, remove only that worker's credential file before enrolling with a fresh invitation.

### Back on A

```sh
uvx fereld@latest status
uvx fereld@latest worker verify --region remote
```

With only B in that region, verify should report 144 and show B's worker ID. To withdraw access, use `uvx fereld@latest worker revoke WORKER_ID`. This disconnects the worker attached to that control-plane process and rejects reconnects. It cannot terminate code already running on a remote host. Stop the agent there too. Other replicas recheck revocation before processing messages and after five seconds of idle time. A database outage or blocked event loop can delay disconnects.

On a matching checkout, `fereld worker invite` prints an invitation ID to standard error and the secret to standard output. Keep the ID. Run `fereld worker withdraw INVITATION_ID` to invalidate unused redemptions. If the worker already joined, revoke its worker ID separately. Withdrawal and enrollment serialize against the same database row.

Stop local services with `uvx fereld@latest stop`. Data and logs remain in ~/.fereld/local. Source checkout wrappers set FERELD_HOME to the checkout directory to preserve its data. Use the same launcher to start and stop a given instance.

## Manual wallet reconciliation

Only the platform root administrator can call `POST /v1/billing/reconcile`. Supply the existing wallet's `org_id`, a positive `amount_usd`, a `kind` of `REFUND` or `CHARGEBACK` and a unique nonblank `idempotency_key` (at most 255 characters). If the organization is omitted the operation targets the caller's organization. Use a stable external transaction reference for retries.

The ledger serializes updates per wallet. Repeating a key with the same operation and amount returns the current wallet without a second adjustment. Reusing the key with a different amount or kind, selecting an unknown wallet or attempting to debit more than the available balance fails. Resolve insufficient funds separately before resubmitting. This API adjusts the internal ledger only. It does not send money through Stripe.

## Audit log

`GET /v1/security/audit-logs/verify` checks every entry and a signed count of entries. It reports an edited field, a deleted entry (also the newest one) and a removed count. The signature uses `FERELD_MASTER_KEY`.

- Someone who has the database and the master key can rewrite the log. Someone who saved the database earlier can put the old copy back. To notice both, copy the `head` value from the answer to another system regularly, and check that `entries` never goes down.
- Changing the master key makes the check report `head_mac_mismatch`. Record a passing check before you change it.
- Entries written before 1.13.0 have a weaker signature. They are sealed as they are at the first new entry, so edits made before the upgrade cannot be found.
- Stop every control plane before upgrading to 1.13.0. An older one would add entries that the check rejects.
