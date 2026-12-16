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
`template` and manage their own data volume. Images that are not present locally are pulled
before the deploy; a failed pull fails that service with the registry's error.

### Networking and connection URIs

Every container of a deployed stack (apps, workers and managed services) joins one Docker network
per organization and stack, `fereld-net-<hash>-<stack>`, with the fereld.yaml service name as its
network alias. A service named `db` is reachable as `db` from the other services of the same stack,
as it was under Compose. Host port publishing is unchanged. Containers that are not on the network
(for example a stack deployed before networks existed) are attached on the next `fereld deploy`
without a restart, and `fereld drift` reports a container that is missing from the network.
The network is removed by `fereld teardown` once nothing is attached to it (see below), never while
a container still uses it.

Every hosted app container of the organization also joins the org network
(`fereld-net-<hash>-org`), where standalone managed services live (see below). A stack app is on
both networks; it reaches its own stack's services by their fereld.yaml names.

An app reads a managed service's connection URI with an env reference that deploy resolves:

```yaml
env:
  DATABASE_URL: ${services.db.uri}   # the whole value; `db` must be a template service in this file
```

The resolved URI uses the service alias as its host (`postgresql://fereld:<password>@db:5432/db`,
`redis://default:<password>@cache:6379/0`). It is treated like a secret: it is not stored in the
deployment record, and drift compares it without printing it. To read it yourself:

```sh
fereld service uri <stack> db          # in-network URI (host = db)
fereld service uri <stack> db --host   # URI published on the control-plane host (127.0.0.1:<port>)
fereld service uri <stack> db --json   # every field
```

It calls `GET /v1/hosting/manifests/{stack}/services/{service}/connection` (member role; agent
keys are refused). Every read is written to the audit log; the password is not.

### Tearing a stack down

`docker compose down` keeps named volumes unless you pass `-v`. `fereld teardown` follows the same
rule and goes one step further: it also keeps the services that hold data.

```sh
fereld teardown <stack>                        # or: fereld teardown fereld.yaml
fereld teardown <stack> --delete-data          # asks you to type the stack name
fereld teardown <stack> --delete-data --yes    # non-interactive
```

- Default: stateless apps and workers, inference processes and stateless managed services are
  removed. Data-bearing services (databases, vector databases, object storage, and apps with
  `volumes`) keep running, and every volume is kept (also the data volume of a removed stateless
  managed service). The report lists them as retained.
- `--delete-data` also removes the data-bearing services and deletes every volume of the stack.
  Nothing is deleted without it, and the API refuses it unless `confirm` equals the stack name.
- The stack network is removed once no container is attached to it, so it stays while retained
  services use it.
- The stack is recorded as `TORN_DOWN`; its revisions and the audit log are kept. `fereld drift`
  reports `TORN_DOWN` with the retained services, and `fereld deploy` of a torn-down stack is not a
  no-op: it re-creates the removed services and re-adopts the retained ones with their data (same
  containers, same volumes; the result lists them under `readopted`). A manifest rollback
  (`POST /v1/hosting/manifests/{stack}/rollback`) is refused for a torn-down stack. Re-running teardown is safe: it reports `already_torn_down`.
- An unknown stack returns 404.

The CLI calls `DELETE /v1/hosting/manifests/{stack}` (admin role; agent keys are refused), with
`?delete_data=true&confirm=<stack>` or the JSON body `{"delete_data": true, "confirm": "<stack>"}`.
It runs under the stack's reconciliation lease, so it cannot overlap a deploy, and every call
(including a refused confirmation) is written to the audit log.

### Standalone managed services

A service created outside a manifest with `POST /v1/hosting/services` joins the org network with
two aliases: its name and `<name>.<org>.internal`. Every hosted app of the same org joins that
network when it is deployed, so it can reach the service by either name. Names must be unique
among the org's standalone services (they are DNS names); a stack service with the same name does
not conflict, since it lives on its stack's network.

```sh
fereld service uri --id svc_0123456789          # in-network URI (host = the service name)
fereld service uri --id svc_0123456789 --host   # URI published on the control-plane host
fereld service uri --id svc_0123456789 --json   # also internal_uri (host = <name>.<org>.internal)
```

It calls `GET /v1/hosting/services/{service_id}/connection` with the same rules as the stack
endpoint (member role, agent keys refused, every read audit-logged without the password). For a
service that belongs to a stack it returns the stack answer. A standalone service created before
the org network existed is attached to it (without a restart) when its URI is read; apps deployed
before then join on their next deploy.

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

- Credentials are generated by Fereld (for Postgres, MySQL and MariaDB: user `fereld`, database
  named after the service; for Redis and Valkey: the `default` user with a generated password).
  Your Compose credentials are not used.
- An `environment` value that is a URL whose host is a mapped database (for example
  `DATABASE_URL: postgres://app:${POSTGRES_PASSWORD}@db:5432/app` or `REDIS_URL: redis://cache:6379/0`)
  becomes `${services.<db>.uri}`, and is no longer a Fereld secret. Deploy fills in the managed URI.
  Its user, password and database name are Fereld's, and the scheme is the template's
  (`postgresql://`, `redis://`, `mysql://`, `mongodb://`), so check that your app accepts it.
- Other references to the database host (for example `REDIS_HOST: cache`) are kept and flagged: the
  host name resolves on the stack network, but the managed service requires Fereld's credentials,
  which a host name alone does not carry. Secrets named `*_URL` / `*_URI` / `*_DSN` are flagged too;
  set them from `fereld service uri`.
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

## Readiness of managed databases

A managed service is reported RUNNING only when its container is running, its Docker healthcheck
(if the image has one) is not unhealthy, and a real login succeeds inside the container: `psql
select 1` (Postgres, pgvector), `mysql`/`mariadb select 1`, `mongosh ping`, `redis-cli`/`valkey-cli
PING` with the generated password. Other templates fall back to Docker health or a TCP connect.
The wait is `FERELD_MANAGED_READY_TIMEOUT` seconds (default 180). A database that exits or never
accepts the login fails the deploy with a reason naming its container.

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
Postgres and Redis answer with their generated credentials. The app itself connects to Postgres (a
query) and Redis (`INCR`) over the stack network through the resolved `${services.<db>.uri}` values;
the host-published URI from the connection API works from the host; a database detached from the
network is reported by drift and reattached by the next deploy; a config change and a manifest
rollback keep the app on the network. A second test starts every mapped database template whose
image is cached locally (Postgres, pgvector, MySQL, MariaDB, Redis, Valkey) and logs in with the
stored connection URI right after provisioning returns. A third checks that an image that cannot be
pulled fails the deploy with a clear error. MongoDB is not covered live.

`tests/test_stack_teardown.py` covers teardown, re-deploy after teardown, the org network and the
standalone connection API with the container runtime mocked. `tests/test_stack_teardown_live.py`
(same Docker rules) deploys a stack (Redis, a stateless app, an app with a volume), tears it down
and checks that the app is gone, the database and the app with a volume keep running with their
volumes and the network, that a second teardown is a no-op and that `delete_data` without the stack
name is refused; re-deploys it and checks that the same database container still has the key
written before teardown and the volume still has its file; then tears it down with `delete_data`
and checks that every container, volume and the network are gone. A second test provisions a
standalone Redis, deploys an app in the same org, and connects from inside the app to Redis with
the URI from the connection API, by its name and by `<name>.<org>.internal`.
