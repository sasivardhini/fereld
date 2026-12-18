# Fereld Host (operator-side preview)

Fereld now includes a local Docker Compose lifecycle CLI for trusted operators, separate from Python serverless execution. It requires Docker Engine and a recent Docker Compose v2 plugin supporting up --wait and --wait-timeout. Run on the host that owns the Docker daemon, or with an intentionally configured trusted Docker context.

```sh
fereld host validate --project demo --file examples/hosting/compose.yaml
fereld host deploy --project demo --file examples/hosting/compose.yaml
fereld host status --project demo --file examples/hosting/compose.yaml
fereld host logs --project demo --file examples/hosting/compose.yaml --tail 100
fereld host stop --project demo --file examples/hosting/compose.yaml
fereld host remove --project demo --file examples/hosting/compose.yaml --yes
```

The deployment validates the manifest then starts/builds services and waits for healthy/running containers. Define healthchecks for meaningful readiness. A failed deployment can leave partial changes; there is no automatic rollback; versioned releases support an explicit source/configuration rollback as described below. Before it changes anything, deploy backs up every running database service (see "Per-database backups and restore drills") and adds `restart: unless-stopped` and `host.docker.internal:host-gateway` to services that do not set them; pass `--no-snapshot` or `--no-harden` to skip either. Keep the manifest and environment files available for lifecycle commands. Removal retains named volumes by default. Docker contexts and project names determine which containers are affected.

You can host persistent HTTP services, database containers, or multi-service stacks defined by your Compose file. Docker privileges are equivalent to administrative host access; never execute untrusted manifests or expose these operations through a public control-plane API. The command does not implement tenant isolation, a deployment database, GitHub webhooks, automatic public domains, database provisioning UI or multi-host scheduling. Use a separately configured reverse proxy. Database backups are covered below; copy them off the host.

For CI/CD, run the deploy command from a trusted release pipeline with access to the Docker host and a reviewed, checked-out commit. Do not execute arbitrary pull-request code on privileged deployment runners. Restrict production credentials, serialize deployments and test rollbacks independently.

## Git-based releases and rollback (Linux/macOS)

Deploy only from a trusted local Git repository. The source must already be checked out or fetched by the operator or a trusted CI pipeline. No remote URLs or unreviewed pull-request code are accepted by this workflow.

```sh
fereld host git-deploy --project demo --repo ./app --ref HEAD --file compose.yaml
fereld host history --project demo
fereld host rollback --project demo --release RELEASE_ID --yes
```

A separate checkout of the resolved commit is retained for every deployment. Uncommitted source changes are excluded. The manifest must be tracked and inside the checkout. Release operations use a local filesystem lock, store history atomically, and are scoped to the selected Docker context and endpoint. By default the state is under ~/.local/state/fereld/hosting; set FERELD_HOST_STATE_DIR to use a persistent, private directory. Use the same account, state directory and Docker context across release operations. This does not coordinate independent operators or multiple hosts.

Use a dedicated Compose project name: release upgrades and rollbacks remove orphan service containers belonging to that project, but do not delete named volumes. Do not mix direct host lifecycle commands or independent deployment pipelines with release operations on the same project. Failed or interrupted releases may have partially changed Docker state. History's current field means the last successful release, not a guarantee that live containers match it. Inspect live state before retrying or explicitly roll back to a previous successful release ID.

Rollback reapplies the previous tracked source and Compose configuration; it is not a data restore, immutable image rollback or zero-downtime guarantee. Pin image digests and build dependencies for reproducibility. Keep persistent application data outside release checkouts; tracked bind mounts should be read-only. Do not commit secrets. External environment values, ignored files, mutable images and database migrations are not versioned or reversed. Submodules and Git LFS content are not automatically provisioned. Retained checkouts consume disk and must be managed with care because running containers may mount them.

For GitHub Actions, a trusted release pipeline can check out the approved commit and call git-deploy on the deployment host. This is a CLI integration, not a GitHub App or webhook receiver. Do not expose the Docker socket to untrusted jobs.

## Per-database backups and restore drills (any Compose project)

Use these for any hosted project, including ones that do not meet the strict whole-application profile in the next section.

```bash
fereld host db-backup  --project demo --file compose.yaml            # every Postgres/MySQL/MariaDB/MongoDB service
fereld host db-backup  --project demo --file compose.yaml --volumes  # also archive other named volumes
fereld host db-backups --project demo
fereld host drill   --project demo --file compose.yaml            # back up, restore in isolation, verify, sign
fereld host db-restore --project demo --file compose.yaml --backup ID               # isolated restore + checks
fereld host db-restore --project demo --file compose.yaml --backup ID --target live --yes
```

A backup is a logical dump taken inside the database container with the container's own credentials, plus exact per-table row counts and a SHA-256 of the file. A drill starts a new container from the same image with no network, restores the dump, compares row counts table by table and writes a report with backup time, restore time and every check, signed with an HMAC key stored in the host state directory. A live restore first takes a safety backup, then replaces the running database contents (`pg_restore --clean`, `mongorestore --drop`, or the MySQL dump's own `DROP TABLE` statements).

Limits: backups stay on the deployment host under `~/.local/state/fereld/hosting/` until you copy them elsewhere. Row counts are read just before the dump, so a database under write load can differ slightly; quiesce writes for an exact drill. Redis and other engines are not dumped; use `--volumes` for their data directories while they are stopped. The drill signature proves the report was not edited on this host; it is not third-party attestation.

## Application backup and verified restore

This recovery profile covers a Git-backed Compose application with one PostgreSQL
database and project-owned named volumes. Use a recent Docker Compose plugin
with support for `config --hash`, `up --wait`, and the `!reset` merge tag.

Before deploying, pin every service image by registry digest. Use the official
PostgreSQL image with a dedicated data volume, UTF-8 database, private Compose
network, and a TCP readiness health check. Keep the database and all file writers
inside the project. Use `restart: unless-stopped` for services that should return
when Docker restarts. Keep the operator's environment and any model weights
available on the replacement machine. Store secrets outside Git and supply
the recovery environment separately.

The supported profile uses one container per service and project-owned local
volumes and bridge networks with their default Compose names. Compose build
instructions, bind mounts, external resources, Compose configs and secrets,
nonstandard PostgreSQL data paths and symlinks in the Git repository are
outside this profile. Backups include the selected application database and
its files. The database is restored without owners or privileges, so
PostgreSQL cluster-wide roles and grants, other databases, and live data on
external systems require their own recovery procedures.

For a complete worked example, including model weights, stored embeddings,
signed-in users and document permissions checked after restore, see the
[private AI recovery example](../examples/hosting/private-ai-recovery/README.md).

For encrypted repository storage and scheduled verification, follow the [application rehearsal guide](REHEARSAL.md).

### Capture a backup

```sh
fereld doctor --host-project private-ai --database db
fereld host backup --project private-ai --database db \
  --backup-dir /mnt/backup/private-ai-2026-12-17 --allow-downtime
```

Use a new directory on trusted, access-controlled storage off the workstation.
Provide encryption and retention through the storage operator. The backup
stops the project's application services while capturing its database and
files, then starts them and waits for readiness. This defines a consistent
cut only when no independent process writes to the database or volumes.
Schedule it during an approved outage window.

The backup contains the tracked release source, a PostgreSQL logical dump,
archives of the other named volumes, and `backup.json` with digests and the
capture time. Only directories with a completed `backup.json` are restore
candidates. Use a new directory if a backup is interrupted. After an
interruption, check source service health before retrying. Checksums detect
accidental changes. Store backup sets and their metadata together in a trust
boundary that prevents unauthorized modification.

### Restore and verify

On a replacement or drill host, make the same digest-pinned images available
and supply the app's recovery environment, including the model endpoint.
Use credentials and endpoints appropriate to the drill. The restored project
publishes no Compose ports, but application containers can still make
outbound requests. Disable side-effecting integrations in the drill
environment.

```sh
fereld host restore --project private-ai-drill \
  --backup-dir /mnt/backup/private-ai-2026-12-17 \
  --verify-service web --verify-argv '["/app/bin/recovery-check"]' \
  > /mnt/backup/private-ai-2026-12-17-drill.json
```

Replace the verification argv with a command provided by the application
image. It should check known database rows and uploaded-file hashes, make a
request through the recovered application that invokes the configured model,
and return nonzero if any check fails. Fereld validates the backup artifact
checksums before creating Docker resources, loads the database into a
fresh target in a single transaction, and reports success only when the
application command exits successfully. The report gives the backup timestamp
and drill duration. Writes after the recorded backup time are outside the
restore point.

Fereld keeps the extracted source and isolation settings with the recovery
record on the replacement host. Use the same Docker context, state directory
and recovery environment for lifecycle commands. The original checkout and
backup directory are unnecessary for these commands.

```sh
fereld host history --project private-ai-drill
fereld host status --project private-ai-drill
fereld host logs --project private-ai-drill --tail 100
fereld host stop --project private-ai-drill
fereld host start --project private-ai-drill
fereld host remove --project private-ai-drill --yes
```

Start resumes the existing containers of a verified restore. Check status
and run the application probe again after a restart. Removal takes down the
containers and networks while retaining volumes and the recovery record.
Failed and interrupted restores remain available for inspection and removal.
Use a fresh project name for each recovery attempt.

### Operate the schedule

Run the same backup command from your host scheduler under the deployment
account with a fresh destination per run. Restore a completed backup in a
separate scheduled job into a fresh project, retain the JSON result, and
alert the operator when either command exits nonzero. Apply backup retention
in the storage system after a newer backup has passed its restore drill.
