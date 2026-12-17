# Rehearse application recovery on Linux

Use Fereld 1.8.0 with a trusted [Git deployment eligible for application backup](hosting.md#application-backup-and-verified-restore). The Git source, one PostgreSQL database and named volumes are in scope. Install Restic (qualified on 0.18.1) and configure an initialized repository with an independent copy of the password. Choose an off-host repository for host-loss protection. A local repository only exercises encryption and recovery. Set retention and access controls separately.

## One supervised run

Provide absolute paths for local storage and the password file. The example assumes your storage administrator mounted a remote volume and restricted password file access to the operator. Never put credentials in argv or Git. Restic needs sufficient space for the snapshot. Fereld also requires private local staging space under the host state directory for plaintext data. Use an encrypted filesystem there. Check for interrupted staging directories after a crash.

```sh
export RESTIC_REPOSITORY=/mnt/remote/fereld
export RESTIC_PASSWORD_FILE=/run/secrets/restic-password
export PROJECT=shop DATABASE=db CHECK_SERVICE=web
export CHECK_ARGV='["/app/bin/recovery-check"]'
fereld doctor --host-project "$PROJECT" --database "$DATABASE"
fereld host rehearse --project "$PROJECT" --database "$DATABASE" --allow-downtime \
  --verify-service "$CHECK_SERVICE" --verify-argv "$CHECK_ARGV"
fereld host runbook --project "$PROJECT" --file ./compose.yaml
```

Replace the command with a read-only program already in the application image. Its exit code determines the verdict. The check should authenticate, fetch a known document, compare the expected document ID, citation and code, verify denied access for a second account, and check the recovered file and database. Provide required model services on the internal project network. A sleeping container or successful database query alone cannot establish AI recovery.

The command verifies repository access, interrupts application writers for capture, resumes them, stores the bundle, discards the original staging copy and retrieves the exact full snapshot ID. It verifies restored files and the original manifest digest before starting a fresh Compose project. Rehearsal networks are internal, ports are unpublished, and cleanup removes the generated project and volumes even after a failed application check. Internal bridges are not a sandbox against host services. Use a dedicated Docker host and block production integrations. A forced process kill can leave resources. Inspect project history and Docker before cleanup. Do not prune unrelated resources.

The source history records the latest attempt, full snapshot ID when available, verification argument digest and timings. The runbook verifies the record with the local HMAC key. This detects edits on that host but does not provide external attestation. Keep the report and snapshot ID separately from the source. A nonzero exit, missing record or stale result requires investigation.

## Schedule supervised work

Use the user service only after the supervised rehearsal passes. Review the timer's Sunday 03:00 local outage window with the application owner first. Missed windows are skipped. Use the same user, Docker context and state directory as the deployment. The user manager must be running at the scheduled time. Place the following values in a private ~/.config/fereld/rehearse.env file, changing paths and identifiers for your installation. Systemd requires literal paths.

```ini
PATH=/opt/fereld/bin:/usr/local/bin:/usr/bin:/bin
RESTIC_REPOSITORY=/mnt/remote/fereld
RESTIC_PASSWORD_FILE=/run/secrets/restic-password
PROJECT=shop
DATABASE=db
CHECK_SERVICE=web
CHECK_ARGV='["/app/bin/recovery-check"]'
```

From the source checkout, install and review the units. Enabling this timer explicitly authorizes scheduled downtime. Connect failed service results and missed schedules to your existing monitoring.

```sh
install -Dm644 deploy/systemd/fereld-rehearse.service ~/.config/systemd/user/fereld-rehearse.service
install -Dm644 deploy/systemd/fereld-rehearse.timer ~/.config/systemd/user/fereld-rehearse.timer
systemctl --user daemon-reload
systemctl --user enable --now fereld-rehearse.timer
systemctl --user list-timers fereld-rehearse.timer
journalctl --user -u fereld-rehearse.service
```

## Reproduce the CI recovery gate

On a disposable Linux Docker host with Git, Compose v2, Restic and the SDK installed, run `python scripts/ci_application_recovery.py` from the checkout. It generates unique project names and disposable data, rehearses an encrypted restore, destroys its own source project, restores the same snapshot, checks exact PostgreSQL and file contents, and rejects a deliberately failed application check. It does not use production applications or qualify model recovery. It pulls the PostgreSQL image and uses temporary storage.

## Replacement machine

For capture alone, run `fereld host backup --project shop --database db --allow-downtime --restic`. On the replacement machine supply the trusted repository, password file, pinned images, environment and check command. Use a new project name. Unlike the automatic rehearsal, a retained restore can make outbound connections. Isolate production endpoints before starting.

```sh
fereld host restore --project shop-recovered --snapshot "${SNAPSHOT:?full snapshot ID required}" \
  --verify-service "$CHECK_SERVICE" --verify-argv "$CHECK_ARGV"
fereld host status --project shop-recovered
```

This retains a verified deployment with no published ports. Routing, writer fencing, recovery of external models and credentials, and production cutover require a separate operator procedure. Validate on a second host before promising a recovery time.
