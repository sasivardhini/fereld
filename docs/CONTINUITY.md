# Continuity kit

This page is for anyone running Fereld who needs to know what happens if the project slows down, changes direction or stops. Fereld has one maintainer (see [GOVERNANCE.md](../GOVERNANCE.md)), so plan for that.

The short version:

- All of Fereld is under the Apache License 2.0. You may run, modify, fork and redistribute it, commercially or not, without asking anyone.
- Fereld has no licence server, sends no usage data to the project and needs no hosted service run by the project. Nothing stops working if the GitHub repository disappears.
- The apps Fereld hosts are ordinary Docker Compose projects with ordinary named volumes. You can keep running them with `docker compose` alone, without Fereld.

## 1. Build from source

Keep your own copy of the source for the version you run:

```bash
git clone https://github.com/sasivardhini/fereld.git
cd fereld
git checkout <commit or tag you run>
git bundle create ../fereld-$(git rev-parse --short HEAD).bundle --all   # a single-file offline copy
```

Python package (SDK and CLI, `fereld` and `fereld-mcp` commands):

```bash
python3 -m venv .venv
.venv/bin/pip install build
SOURCE_DATE_EPOCH=$(git log -1 --format=%ct) .venv/bin/python -m build . --outdir dist/
sha256sum dist/*        # shasum -a 256 on macOS
```

Setting `SOURCE_DATE_EPOCH` to the commit time makes file timestamps inside the archives stable. Bit-for-bit reproducibility of the wheel and sdist has not been verified; compare the checksums of two builds on your machine if you need that.

Control plane and worker from source (what `./install.sh` does):

```bash
python3 -m venv .venv
.venv/bin/pip install -r control_plane/requirements.txt -r agent/requirements.txt
.venv/bin/pip install -e .
./fereld_up.sh
```

`requirements.txt` files are not fully hash-pinned. To freeze exactly what you run, record `.venv/bin/pip freeze > constraints.txt` on a working install and reinstall later with `pip install -c constraints.txt ...`. Keep a copy of the wheels too (`pip download -r control_plane/requirements.txt -d wheels/`) if you need to rebuild offline.

Container images:

```bash
docker build -f deploy/docker/Dockerfile.control-plane -t fereld/control-plane:local .
docker build -f deploy/docker/Dockerfile.worker -t fereld/worker-agent:local .
```

Both start `FROM python:3.10-slim`. Pin that base image by digest in your copy if you need repeatable images.

TypeScript SDK and dashboard: `npm ci && npm run build` in `sdk-ts/` and `dashboard-ui/`. Both have a committed `package-lock.json`.

## 2. Cut a release

Releases are made by pushing a tag. The [release workflow](../.github/workflows/release.yml) then:

1. checks that the tag matches `version` in `pyproject.toml`,
2. builds the sdist and wheel with `python -m build`,
3. generates a CycloneDX SBOM of the source tree,
4. attests build provenance for `dist/*` with GitHub artifact attestations (Sigstore),
5. creates a GitHub release with the packages, the SBOM and a `SHA256SUMS` file.

Steps for the maintainer:

```bash
# 1. bump version in pyproject.toml, move "Unreleased" in CHANGELOG.md under the new version
# 2. merge to main and wait for CI to pass
git tag -a v1.12.0 -m "Fereld 1.12.0"
git push origin v1.12.0
```

The workflow does not publish to PyPI or npm. Publishing to a registry needs the maintainer's explicit decision and a trusted-publisher setup, added as its own reviewed change.

Verify a downloaded release artifact:

```bash
gh attestation verify fereld-1.12.0-py3-none-any.whl --repo sasivardhini/fereld
sha256sum -c SHA256SUMS
```

A fork cuts releases the same way: the workflow uses only the fork's own `GITHUB_TOKEN`, so no secrets need to be handed over.

## 3. Where state lives

Back these up. None of them is stored by the project or any third party.

| What | Default location | Set with | How to back it up |
| --- | --- | --- | --- |
| Control-plane database (tasks, apps, API key hashes, audit log, encrypted secrets) | `fereld.db` in the repository root (SQLite) | `FERELD_DB_PATH`, or `FERELD_DATABASE_URL` for PostgreSQL | SQLite: `python scripts/backup_sqlite.py <db> <dest>`. PostgreSQL: `pg_dump -Fc`. See [production operations](production-operations.md) |
| Secret encryption key | derived from `FERELD_MASTER_KEY` (falls back to the admin API key or cluster token) | `FERELD_MASTER_KEY` | Store it in your password manager. Without it, stored secrets cannot be decrypted |
| CLI credentials and local dev secrets | `~/.fereld/config.json`, `~/.fereld/dev-secrets.json` | `FERELD_DEV_SECRETS_FILE` | Recreate with `fereld login`, or copy |
| `fereld host` release history, app backups, drill reports and the drill signing key | `~/.local/state/fereld/hosting/<docker-context>/<project>/` | `FERELD_HOST_STATE_DIR` | Copy the directory; it is plain JSON plus dump files |
| Hosted app data | Docker named volumes of each Compose project | your Compose files | `fereld host backup --project P --file compose.yaml [--volumes]`, or the plain Docker commands below |
| Task runs and volumes (Compose deployment) | `fereld-data` volume and `/tmp/fereld_volumes` on the host, from `docker-compose.prod.yml` | the Compose file | archive both. Many systems empty `/tmp` on restart |

Keep backups off the host, encrypted and access-restricted: the database and dumps contain sensitive data. Test a restore before you rely on a backup (`fereld host drill` does this for hosted app databases).

## 4. Keep running if the project stops

Your hosted apps do not depend on Fereld at runtime. `fereld host deploy` runs `docker compose` with a project name you choose, and adds `restart: unless-stopped` so services come back after a reboot. To take over by hand:

```bash
docker compose ls                                  # find the project name
docker compose -p <project> -f compose.yaml ps     # same project, now managed by plain Compose
docker compose -p <project> -f compose.yaml up -d  # later upgrades: edit compose.yaml, run this
```

If Fereld added an override file at deploy time, it is in the project's state directory (`compose.fereld-override.yaml`). Merge its contents into your own `compose.yaml` or pass it as a second `-f`.

The control plane and workers keep running on the last version you installed for as long as your OS, Python and Docker support it. If a future dependency update breaks them, pin the versions from your `constraints.txt` (section 1).

Things you would lose without a maintainer: security fixes, compatibility updates for new Docker and Python versions, and answers to issues. Plan to either fork, pay someone to maintain a fork, or migrate.

## 5. Export your data

Hosted app databases, with plain Docker (no Fereld needed):

```bash
# PostgreSQL
docker compose -p <project> exec -T db pg_dump -U <user> -Fc <database> > db.dump
# MySQL / MariaDB
docker compose -p <project> exec -T db mysqldump -u root -p --all-databases > db.sql
# MongoDB
docker compose -p <project> exec -T db mongodump --archive > db.archive
```

Any named volume, as a tar file:

```bash
docker run --rm -v <volume_name>:/data:ro -v "$PWD":/out alpine tar -C /data -cf /out/<volume_name>.tar .
```

Control-plane data: the SQLite file is readable with the `sqlite3` command-line tool (`sqlite3 fereld.db .dump > fereld.sql`), and a PostgreSQL control-plane database can be dumped with `pg_dump`. Schemas are created in `control_plane/migrations.py`. Stored secrets are encrypted with a key derived from `FERELD_MASTER_KEY`; `decrypt_secret_payload` in `control_plane/security.py` decrypts them when run with the same key. Keep your own record of secret values as well.

The [restore benchmark](../benchmarks/restorebench/README.md) shows a complete plain-Compose backup, isolated restore and checksum comparison that uses no Fereld code.
