# Migrating from Docker Compose

`fereld import compose` converts a Compose file into a `fereld.yaml` manifest and prints a
migration preview. It runs on your machine and does not contact the control plane.

```sh
pip install 'fereld[compose]'        # the importer needs PyYAML
fereld import compose docker-compose.yml --dry-run          # preview + manifest, nothing written
fereld import compose docker-compose.yml -o fereld.yaml --env-file .env
fereld plan fereld.yaml
```

Options: `-o/--output` (default `fereld.yaml`; an existing file is not overwritten without
`--force`), `--env-file` (default: `.env` next to the Compose file, if present), `--name`
(default: Compose `name:` or the directory name), `--dry-run`, `--no-managed-databases`.

Exit codes: `0` converted, `1` a fatal unsupported construct was found (nothing is written),
`2` usage or input error (unreadable file, invalid YAML, missing `--env-file`, output exists).

## What deploy applies

`fereld deploy` applies, for each app service: `image`, `port`, `depends_on`, `env`, `secrets`
(resolved from the Fereld secrets store at deploy time), named `volumes`, `command`,
`entrypoint`, `working_dir`, `user`, `healthcheck`, `cpu` and `memory`. Managed databases use
`template` and manage their own data volume.

Not applied:
- `build`: deploy does not run builds. Build the image yourself, push it, and set `image`.
- Host bind mounts: deploy rejects them, so the importer does not write them; it lists each one
  under "Action required". Bake the files into the image or use a named volume.
- A managed database starts on a new empty volume. The importer lists a dump/restore action for
  each Compose data volume.

Anything else the importer keeps is listed in the preview under "Kept in fereld.yaml but NOT
applied by deploy".

## Supported

| Compose | Becomes in fereld.yaml |
|---|---|
| `image` | `image` (after `${VAR}` interpolation) |
| `build` (string, or `context` / `dockerfile` / `args`) | `build: {context, dockerfile, args}`. A build-only service is flagged "Action required": push an image and add `image:` before deploying |
| `command`, `entrypoint` | same keys, string or list kept as written |
| `environment` (list or map form), `env_file` | `env` (plain values; numbers and booleans become strings). `env_file` contents are inlined; `environment` overrides them |
| Secret-looking variables | `secrets: [{name: <stack>-<service>, keys: [...]}]`, plus a printed `fereld secret set` command with `<value>` placeholders |
| Top-level `secrets` with `file:` or `environment:` | a Fereld secret named after the Compose secret, key = upper-cased target name. The printed command reads the file (`"$(cat ./file)"`). Fereld secrets are environment variables, not files under `/run/secrets` |
| `ports` (short or long syntax) | `port` = the first TCP container port. The host-side port is not kept |
| `expose` | `port`, only when no port is published |
| `volumes`: named volumes | `volumes: [{volume: name, target, read_only}]` (bind mounts: listed under Action required, not written) |
| `depends_on` (list, or map with `condition`) | `depends_on` list. Conditions become start ordering only |
| `healthcheck` | `healthcheck: {test, interval, timeout, retries, start_period}`. `disable: true` is dropped |
| `deploy.resources.limits.cpus/memory`, `cpus`, `mem_limit` | `cpu`, `memory` |
| `working_dir`, `user` | same keys |
| `${VAR}`, `$VAR`, `${VAR:-d}`, `${VAR-d}`, `${VAR:+a}`, `${VAR+a}`, `${VAR:?msg}`, `$$` | resolved from `--env-file`, then the shell environment (the shell wins, as in Compose). An unset variable becomes an empty string and is listed. A failed `:?`/`?` check is fatal |
| YAML anchors and `<<:` merge keys, `x-*` extension fields | resolved by the YAML loader. `x-*` keys are not converted |

### Secret detection

A variable is treated as a secret when its name contains `PASSWORD`, `PASSWD`, `SECRET`,
`TOKEN`, `KEY`, `CREDENTIAL` or `PRIVATE` (case-insensitive), or when its value is a URL with
embedded credentials (`scheme://user:pass@host`). Its value is never written to `fereld.yaml` and
never printed. If a secret value (or the value of a secret-named interpolation variable) also
appears inside `command`, `entrypoint`, `healthcheck`, `env`, `working_dir`, `user` or build
args, it is replaced with a `${NAME}` placeholder and the preview says so. Fereld does not
expand that placeholder. Secret-looking build args are dropped and listed. The name rule has
false positives (for example `CACHE_KEY_PREFIX` becomes a secret); move such keys back into
`env` by hand if you want them in plaintext.

### Databases

Official images map onto Fereld managed templates:

| Image | Template |
|---|---|
| `postgres` | `postgres` |
| `pgvector/pgvector` | `pgvector` |
| `mysql` | `mysql` |
| `mariadb` | `mariadb` |
| `redis` | `redis` |
| `valkey/valkey` | `valkey` |
| `mongo` | `mongodb` |

`docker.io/` and `library/` prefixes are recognised. Images from other registries or
publishers (for example `bitnami/postgresql`) are not.

A database service is mapped only if every setting it has is one the template replaces: the
engine's standard credential variables (for example `POSTGRES_USER`, `POSTGRES_PASSWORD`,
`POSTGRES_DB`), `TZ`, published ports, a healthcheck, and named volumes mounted at the engine's
data directory. If it also has a custom `command`/`entrypoint`, a `build`, other environment
variables, a bind mount (such as `/docker-entrypoint-initdb.d` init scripts), a volume at another
path, or file secrets, it stays a plain container and the preview says why.
`--no-managed-databases` keeps every database a plain container.

When a database is mapped:

- Credentials are generated by Fereld (for Postgres: user `fereld`, database named after the
  service). Your Compose credentials are not used. Services that reference the database host in
  `env` or in a `*_URL` / `*_URI` / `*_DSN` secret are flagged so you can change them to the managed
  connection URI.
- The data volume is recorded in `fereld.yaml`, but **the managed service starts on a new, empty
  Fereld volume. Existing data is not copied.** The preview lists a dump/restore step for each
  data volume.
- If the Compose image tag differs from the managed image (for example `postgres:16` versus
  the managed `postgres:17-alpine`), the preview warns that the data files are not compatible.

## Listed as ignored (the import still succeeds)

`networks` (service and top-level; fereld.yaml has no networks, and network aliases are
not kept), `restart`, `container_name`, `hostname`, `labels`, `logging`, `profiles` (every
service is converted), `extra_hosts`, `dns`, `tmpfs`, `cap_add`/`cap_drop`, `security_opt`,
`ulimits`, `sysctls`, `platform`, `pull_policy`, `init`, `stop_signal`, `stop_grace_period`,
`shm_size`, `scale`, `deploy.replicas` and any other `deploy` key except `resources.limits`,
resource reservations (including GPU `devices` reservations), extra published ports after the
first, non-TCP ports, anonymous volumes, unknown `build` keys (such as `target`),
`depends_on.<svc>.restart`, environment variables declared without a value (`- NAME`, which
Compose takes from the shell), the obsolete top-level `version`, and unrecognised fields.

## Fatal: exit 1, nothing written

`privileged`, `network_mode` other than `bridge`/`default` (for example `host`), `pid`, `ipc`,
`devices`, `volumes_from`, `extends`, `configs` (service and top-level), top-level `include`,
a service with neither `image` nor `build`, `depends_on` on an unknown service, a missing
required `env_file`, a service `secrets` entry not defined at top level, and failed `${VAR:?}`
checks. Resolve `extends`/`include` first with `docker compose config`.

## Known limitations (checked against live Docker)

- **App containers cannot reach managed databases yet.** Every container runs on Docker's default
  bridge network, so neither the Compose host name (`db`) nor the managed service's
  `<name>.<org>.internal` host resolves inside an app container. Fereld also has no API or CLI
  command that returns a managed service's connection URI. Until both exist, an imported app that
  talks to an imported Postgres/Redis deploys and runs, but its database connections fail.
- Managed-service provisioning checks readiness with a TCP connect to the published port, which
  Docker's port proxy can accept before the database is ready (or after it has exited). `fereld drift`
  reports a database container that exited.

## Tested by

`tests/test_compose_import.py` covers fixtures under `tests/fixtures/compose/`: web + Postgres + Redis,
a build-based app, environment list/map forms with `env_file` and `--env-file`, named volumes
with MySQL/MariaDB/Mongo, healthchecks with `depends_on` conditions, and fatal/ignored fields.
Each converted manifest is checked with the real `control_plane.manifest.parse_manifest` and
`plan_manifest`. The tests also check that none of the planted secret values appear in the
manifest or the preview.

`tests/test_compose_import_live.py` (runs when Docker is reachable; `FERELD_REQUIRE_LIVE_DOCKER=1`
makes it mandatory) imports `tests/fixtures/compose/live_stack` (a locally built HTTP app with env,
secret-looking variables, a named volume, a healthcheck and CPU/memory limits, plus Postgres and
Redis), creates the secrets the preview asks for through the secrets API, deploys the manifest with
the real reconciler on Docker, and checks the container's env, secrets, limits, volume and
healthcheck with `docker inspect`, the app over HTTP, `fereld drift` = ACTIVE, and that managed
Postgres and Redis answer with their generated credentials. A second test starts every mapped
database template whose image is cached locally (Postgres, pgvector, MySQL, MariaDB, Redis, Valkey)
and logs in with the stored connection URI. MongoDB is not covered live.
