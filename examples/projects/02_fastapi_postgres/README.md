# FastAPI + PostgreSQL

[`app.py`](app.py) is a small notes API backed by PostgreSQL. It creates a table (`fereld_notes`), inserts rows and reads them back:

| Route | Does |
|---|---|
| `GET /health` | `SELECT 1` plus the server version; returns 503 if the database is unreachable |
| `POST /notes` `{"body": "..."}` | `INSERT ... RETURNING`; 422 for an empty or over-long body |
| `GET /notes?limit=10` | latest rows, newest first |

It runs three ways:

- `roundtrip`: one Fereld function call that checks health, creates the table, inserts a row and selects the latest rows.
- `serve`: the FastAPI app inside a Fereld task, with port 8000 forwarded on the worker's host, for a fixed time (default 600 s, max 3600 s).
- `local`: the FastAPI app in your shell on `127.0.0.1:8000`, no Fereld needed.

Connection settings come only from environment variables: `DATABASE_URL`, or `PGHOST`/`PGPORT`/`PGUSER`/`PGPASSWORD`/`PGDATABASE`. On workers they come from a Fereld secret (`fastapi-postgres-db` by default, override with `FERELD_DB_SECRET`).

## Prerequisites

- A Fereld control plane and at least one worker (`./fereld_up.sh` from the repository root).
- A PostgreSQL server the worker containers can reach. Either:
  - **Your own** (simplest), for example on the worker host:
    ```bash
    docker run -d --name notes-db -e POSTGRES_USER=notes -e POSTGRES_PASSWORD='<choose-one>' \
      -e POSTGRES_DB=notes -p 127.0.0.1:5432:5432 postgres:17-alpine
    ```
  - **Managed by Fereld** from [`fereld.yaml`](fereld.yaml): start the control plane with `FERELD_HOSTING_RUNTIME=docker ./fereld_up.sh`, then `fereld deploy` (below). Fereld does not print the generated password: read it with `docker inspect` on the `fereld-svc-*` container (`POSTGRES_PASSWORD`) and the port with `docker port <container> 5432`. User is `fereld`, database is `database`, so the secret below becomes `postgresql://fereld:<password>@host.docker.internal:<port>/database`. The worker must run on the control-plane host.
- For `local`: `pip install "psycopg[binary]" fastapi uvicorn` in the environment you run it from.

## Resource requirements

- Each task: 0.5 CPU, 256 MiB. The image is built on first use from `python:3.10-slim` plus `psycopg[binary]`, `fastapi` and `uvicorn` (needs PyPI access, about 1 minute).
- PostgreSQL: about 100 MB RAM idle.

## Commands

Run from the repository root.

```bash
# Optional: Fereld-managed PostgreSQL
fereld plan examples/projects/02_fastapi_postgres/fereld.yaml
fereld deploy examples/projects/02_fastapi_postgres/fereld.yaml

# Store the connection string for workers (host.docker.internal reaches the worker's host)
fereld secret set fastapi-postgres-db DATABASE_URL='postgresql://notes:<password>@host.docker.internal:5432/notes'

# One create/insert/select on a worker
.venv/bin/python examples/projects/02_fastapi_postgres/app.py roundtrip "hello"

# The API on a worker for 10 minutes
.venv/bin/python examples/projects/02_fastapi_postgres/app.py serve --seconds 600
curl http://<worker-host>:8000/health

# The API locally
DATABASE_URL='postgresql://notes:<password>@127.0.0.1:5432/notes' \
  .venv/bin/python examples/projects/02_fastapi_postgres/app.py local
```

`fereld secret set` puts the password in your shell history; clear it or use a password you can rotate.

## Expected output

`roundtrip` prints (recorded from the in-process run under Verification, so the body differs from the command above):

```json
{
  "health": {"status": "ok", "server_version": "17.12"},
  "inserted": {"id": 2, "body": "second note", "created_at": "2026-12-16T04:23:25.241266+00:00"},
  "recent": [
    {"id": 2, "body": "second note", "created_at": "2026-12-16T04:23:25.241266+00:00"},
    {"id": 1, "body": "first note", "created_at": "2026-12-16T04:23:16.186661+00:00"}
  ]
}
```

The API answers `{"status":"ok","server_version":"17.12"}` on `/health` and `{"id":1,"body":"first note","created_at":"..."}` (201) on `POST /notes`.

## Verification

- What was checked, on macOS (arm64) with Docker Desktop:
  - `local` against a throwaway `postgres:17-alpine` container: `/health` 200, `POST /notes` 201, blank body 422, `GET /notes` returned the row, `/health` 503 after stopping the database;
  - the `roundtrip` function body, called in-process (`roundtrip.fn(...)`), against that container (output above);
  - `fereld deploy` of the manifest on a local cluster started with `FERELD_HOSTING_RUNTIME=docker` (`"status": "ACTIVE"`, container `RUNNING`); the `docker inspect`/`docker port` steps above gave a working `DATABASE_URL` (in-process `roundtrip.fn` succeeded), and a task on the worker opened a TCP connection to that port through `host.docker.internal`.
- Not yet checked: `roundtrip` and `serve` as Fereld tasks (the image with `psycopg`/`fastapi`/`uvicorn` has not been built), and Linux workers.
- `tests/test_example_projects.py` tests the environment handling and SQL calls with a fake connection.

## Troubleshooting

- `Database not configured`: the secret is missing or has another name. Check `fereld secret list`.
- `connection failed ... Connection refused` from a worker: on Docker Desktop, `host.docker.internal` reaches ports published on `127.0.0.1`. On Linux it maps to the Docker bridge gateway, so publish PostgreSQL on that address (or a private LAN address) instead.
- `serve` gives no response: port 8000 is opened on the host of whichever worker ran the task (see `fereld ps`), and must be free there. Logs: `fereld logs <task_id>`.
- `fereld deploy` of the manifest fails with HTTP 500 and the control-plane log says `provisioning failed with status: PENDING_PROVISION`: the control plane was not started with `FERELD_HOSTING_RUNTIME=docker`.
- No worker capacity (503): `fereld status`.

## Cleanup

```bash
fereld cancel <task_id>                 # stop a running `serve` early
fereld secret delete fastapi-postgres-db
docker rm -f notes-db                   # your own database (add -v to delete its data)
```

No Fereld command removes a manifest deployment: `docker rm -f` the `fereld-svc-*` container yourself. Its data volume (`fereld-svc-<id>-data`) is kept until you `docker volume rm` it.

## Known limitations

- The API runs as a port-forwarded task (`serve`). Web endpoints (`@app.web_endpoint`, `@app.asgi_app`) now receive the function's secrets too, but this example has not been ported to one or tested that way. That task has a time limit and publishes port 8000 on all interfaces of the worker's host, with no authentication: firewall it.
- One connection per request, no pool.
- The manifest only provisions the database; it does not inject its credentials into functions.
