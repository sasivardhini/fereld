# Handing over a Fereld-hosted stack

This guide is for the engineer who deploys an application with `fereld host` on a customer's machine and then hands it to the customer's IT owner. It covers one Docker host running one trusted Compose project. It assumes the same trust model as [hosting.md](hosting.md): whoever can run these commands controls Docker and therefore the host.

For supported Git deployments, use the [application rehearsal](REHEARSAL.md) before handover. The database drill below covers a narrower scope.

The workflow is:

```
preflight -> deploy -> verify -> backup -> drill -> runbook -> hand over
```

Run every command on the host that owns the Docker daemon, as the account that will operate it later, with the same Docker context and `FERELD_HOST_STATE_DIR`. Fereld state for a project lives in `~/.local/state/fereld/hosting/<scope>/<project>/`, where `<scope>` is derived from the Docker context. If you change the account, context or state directory, Fereld cannot find the earlier history, backups or reports.

## 1. Preflight

```sh
fereld host preflight --project shop --file ./compose.yaml \
  --model-url http://127.0.0.1:11434 --model llama3.2 --min-free-gb 20
```

Each check prints `PASS`, `WARN` or `FAIL`. Add `--json` for a machine-readable report. The command exits 1 if any check fails.

| Check | Fails when | Warns when |
|---|---|---|
| Docker daemon | `docker info` fails | |
| Docker Compose | the plugin is missing or older than v2 | |
| Compose file | `docker compose config --quiet` rejects it | |
| Free disk | free space on the Docker root dir is below `--min-free-gb` | |
| OS/arch | | the host is neither Linux nor macOS |
| NVIDIA Container Toolkit | the Compose file reserves GPUs and the toolkit is missing (Linux), or the host is not Linux | `nvidia-smi` exists but the toolkit does not |
| Postgres encoding | a running Postgres service reports `SQL_ASCII` | the service is not running yet, so the check was skipped |
| Model endpoint | the URL lists no models through `/api/tags` (Ollama) or `/v1/models` (OpenAI-compatible), or `--model` is not listed | the URL is a loopback address |
| Restart policy | | a service has no `restart:` |
| Docker on boot (Linux) | | `systemctl is-enabled docker` is not `enabled` |

Notes:

- **Loopback model URLs.** From inside a container, `127.0.0.1` and `localhost` mean the container itself, not the host. On Linux, point the app at `http://host.docker.internal:<port>` and add `extra_hosts: ["host.docker.internal:host-gateway"]` (`fereld host deploy` adds this). The model server must also listen on an address the Docker bridge can reach, not only on 127.0.0.1. Docker Desktop on macOS resolves `host.docker.internal` without extra configuration.
- **SQL_ASCII.** A Postgres cluster created with `SQL_ASCII` stores bytes without validating them. Mixed encodings that get in cannot be cleaned up reliably later. Recreate the database as UTF8 before go-live. The check runs `psql` inside the container as `$POSTGRES_USER` against `$POSTGRES_DB`, so it needs the official image's environment variables and only works once the service is running. Run preflight again after the first deploy.
- **Disk on Docker Desktop.** On macOS the Docker root dir is inside a VM. Preflight then measures `/` on the host and says so. It cannot see free space inside the VM's disk image.

## 2. Deploy

```sh
fereld host deploy --project shop --file ./compose.yaml
# or, for versioned releases from a reviewed Git commit:
fereld host git-deploy --project shop --repo ./shop --ref <commit> --file compose.yaml
```

See [hosting.md](hosting.md) for release semantics.

## 3. Verify: one real request through the whole stack

A container that shows as "running" does not prove the application works. Send a request that goes through the app, the database and the model, and check the response:

```sh
fereld host verify --project shop --file ./compose.yaml \
  --url http://127.0.0.1:8080/api/ask --method POST --data '{"question":"order 42 status?"}' \
  --expect-status 200 --expect-text '"answer"' \
  --model-url http://127.0.0.1:11434 --model llama3.2
```

`verify` checks:

- the HTTP status and, optionally, the expected text in the response;
- that every service in the Compose file is running, and healthy if it has a healthcheck (from `docker compose ps`). A service that exited with code 0 is reported as `WARN`, because it is assumed to be a one-shot job;
- optionally, that the model endpoint lists the model.

Each run is stored in `<state dir>/verifications/<id>.json`. The record holds the timestamp, the check results, the current release commit from `history.json` (if any), and the image ID and repo digests of every running service. The response body is not stored. Exit code 1 means the verification failed.

Choose a request whose success depends on the database and the model. A health endpoint that returns a constant proves little. `verify` checks only the status and text you specify. It cannot tell whether the answer is correct.

## 4. Backup

```sh
fereld host db-backup --project shop --file ./compose.yaml [--service db]
fereld host db-backups --project shop
```

These commands come from Fereld's recovery module. Backups are written to `<state dir>/backups/<backup_id>/`, together with a `meta.json` that records the engine, size and SHA-256 hash.

## 5. Restore drill

```sh
fereld host drill --project shop --file ./compose.yaml [--service db] [--json]
```

A drill restores a backup into an isolated copy, runs checks against it, and records the timing and result in `<state dir>/drills/<id>.json`. A backup that has never been restored has not been shown to work. Run a drill before handover and on a schedule afterwards.

Restoring into the live service replaces live data. Take a fresh backup first:

```sh
fereld host db-restore --project shop --file ./compose.yaml --backup <BACKUP_ID> [--target isolated|live] --yes
```

## 6. Runbook

```sh
fereld host runbook --project shop --file ./compose.yaml [--output ./RUNBOOK.md]
```

This writes a Markdown runbook built from live Docker state and the Fereld state directory. Without `--output` it is written to `<state dir>/RUNBOOK.md`, and the command prints the path. It contains:

- services, images with digests or image IDs, published ports, restart policies and current state;
- named volumes and their host mountpoints;
- the current release and the most recent release operations;
- the latest backups (newest first) and the age of the newest one;
- the result, timing and checks of the latest restore drill;
- the latest acceptance verification;
- copy-paste commands for status, logs, deploy, rollback to the previous successful release, backup, isolated drill, live restore and preflight, with this project's name and manifest path filled in;
- where the data, backups and reports are stored;
- a "who owns what" table to fill in with the customer;
- the known limits below.

The runbook is a snapshot. Regenerate it after every deploy, backup or drill, and before every handover meeting.

## Known limits

- **Rollback is not a data restore.** `fereld host rollback` reapplies an earlier release's source and Compose configuration. Database and volume contents stay as they are, and schema migrations are not reversed. Reverting data requires restoring a backup, which discards any changes made after that backup.
- **Backups are local.** They are stored on the same disk as the data they protect. Losing the disk or host loses both. Copy backups off-host (object storage or another machine) on a schedule and test restores from that copy. Fereld does not do this for you.
- **A drill is evidence for one point in time.** It shows that one backup could be restored when the drill ran, nothing more.
- **Preflight and verify are point-in-time checks.** They are not monitoring. Set up alerting separately.
- **The drill signature is recorded but not checked by the runbook.** The runbook shows the drill signature's key ID. It does not verify the HMAC.
- **Single host.** There is no failover, no zero-downtime deploy, and no coordination between operators.
- **Out of scope.** Secrets, `.env` files, TLS certificates, DNS and reverse-proxy configuration are not captured by releases, backups or the runbook. Record them in the customer's own secret store and documentation.
- **The Postgres encoding check only covers images that look like Postgres** (`postgres`, `postgis`, `pgvector`, `timescaledb`) and that use the official image's `POSTGRES_USER`/`POSTGRES_DB` variables. Other database engines are not checked.
