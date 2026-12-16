"""FastAPI + PostgreSQL on Fereld: create a table, insert rows and read them back.

Connection settings come from environment variables: DATABASE_URL
(postgresql://user:password@host:5432/dbname), or the standard libpq variables
PGHOST, PGPORT, PGUSER, PGPASSWORD and PGDATABASE. On a worker they come from
the Fereld secret named by FERELD_DB_SECRET (default "fastapi-postgres-db").

Usage:
    python app.py roundtrip "hello"       # one create/insert/select on a Fereld worker
    python app.py serve --seconds 600     # FastAPI on a worker, port 8000 forwarded on that worker's host
    python app.py local                   # FastAPI in this process on 127.0.0.1:8000
"""
import argparse
import contextlib
import json
import os
import sys
import time

import fereld

API_PORT = 8000
TABLE = "fereld_notes"

SCHEMA_SQL = f"""
CREATE TABLE IF NOT EXISTS {TABLE} (
    id BIGSERIAL PRIMARY KEY,
    body TEXT NOT NULL CHECK (char_length(body) BETWEEN 1 AND 2000),
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
)
"""
INSERT_SQL = f"INSERT INTO {TABLE} (body) VALUES (%s) RETURNING id, body, created_at"
SELECT_SQL = f"SELECT id, body, created_at FROM {TABLE} ORDER BY id DESC LIMIT %s"


# ---------------------------------------------------------------- configuration + data access

def database_dsn(env=None) -> str:
    """Returns a libpq connection string. An empty string means libpq reads the PG* variables itself."""
    env = os.environ if env is None else env
    url = (env.get("DATABASE_URL") or "").strip()
    if url:
        return url
    if (env.get("PGHOST") or "").strip():
        return ""
    raise RuntimeError("Database not configured: set DATABASE_URL, or PGHOST/PGUSER/PGPASSWORD/PGDATABASE")


def connect(env=None):
    import psycopg
    return psycopg.connect(database_dsn(env), connect_timeout=5)


def _row(row) -> dict:
    created = row[2]
    return {"id": row[0], "body": row[1], "created_at": created.isoformat() if hasattr(created, "isoformat") else created}


def ensure_schema(conn) -> None:
    with conn.cursor() as cur:
        cur.execute(SCHEMA_SQL)
    conn.commit()


def insert_note(conn, body: str) -> dict:
    body = (body or "").strip()
    if not 1 <= len(body) <= 2000:
        raise ValueError("body must be 1-2000 characters")
    with conn.cursor() as cur:
        cur.execute(INSERT_SQL, (body,))
        row = cur.fetchone()
    conn.commit()
    return _row(row)


def list_notes(conn, limit: int = 10) -> list:
    limit = max(1, min(int(limit), 100))
    with conn.cursor() as cur:
        cur.execute(SELECT_SQL, (limit,))
        return [_row(r) for r in cur.fetchall()]


def check_health(conn) -> dict:
    with conn.cursor() as cur:
        cur.execute("SELECT 1, current_setting('server_version')")
        one, version = cur.fetchone()
    return {"status": "ok" if one == 1 else "error", "server_version": version}


# ---------------------------------------------------------------- FastAPI app

def create_api():
    from fastapi import FastAPI, HTTPException
    from fastapi.responses import JSONResponse
    from pydantic import BaseModel

    class NoteIn(BaseModel):
        body: str

    @contextlib.asynccontextmanager
    async def lifespan(_api):
        with connect() as conn:  # fail fast on bad config; create the table once
            ensure_schema(conn)
        yield

    api = FastAPI(title="Fereld FastAPI + PostgreSQL example", lifespan=lifespan)

    @api.get("/health")
    def health():
        try:
            with connect() as conn:
                return check_health(conn)
        except Exception as exc:  # report, don't crash, so load balancers see a 503
            return JSONResponse(status_code=503, content={"status": "error", "detail": str(exc)[:300]})

    @api.post("/notes", status_code=201)
    def create_note(note: NoteIn):
        try:
            with connect() as conn:
                return insert_note(conn, note.body)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

    @api.get("/notes")
    def read_notes(limit: int = 10):
        with connect() as conn:
            return list_notes(conn, limit)

    return api


def run_api(host: str, port: int, seconds: float = 0) -> None:
    """Runs uvicorn; stops after `seconds` if > 0."""
    import threading
    import uvicorn

    server = uvicorn.Server(uvicorn.Config(create_api(), host=host, port=port, log_level="info"))
    if seconds > 0:
        threading.Timer(seconds, lambda: setattr(server, "should_exit", True)).start()
    server.run()


# ---------------------------------------------------------------- Fereld

app = fereld.App("fastapi-postgres")
image = fereld.Image.debian_slim().pip_install("psycopg[binary]>=3.1,<4", "fastapi>=0.100,<1", "uvicorn>=0.23,<1")
db_secret = fereld.Secret.from_name(os.getenv("FERELD_DB_SECRET", "fastapi-postgres-db"))
MAX_SERVE_SECONDS = 3600


@app.function(image=image, secrets=[db_secret], cpu=0.5, memory="256MiB", timeout=120)
def roundtrip(body: str = "hello from fereld") -> dict:
    """Creates the table if needed, inserts one row and reads the latest rows back."""
    with connect() as conn:
        health = check_health(conn)
        ensure_schema(conn)
        inserted = insert_note(conn, body)
        recent = list_notes(conn, 5)
    return {"health": health, "inserted": inserted, "recent": recent}


@app.function(image=image, secrets=[db_secret], cpu=0.5, memory="256MiB",
              ports=[API_PORT], timeout=MAX_SERVE_SECONDS + 60)
def serve(seconds: int = 600) -> dict:
    seconds = max(10, min(int(seconds), MAX_SERVE_SECONDS))
    started = time.time()
    run_api("0.0.0.0", API_PORT, seconds)
    return {"served_seconds": round(time.time() - started, 1)}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="FastAPI + PostgreSQL on Fereld")
    sub = parser.add_subparsers(dest="cmd", required=True)
    rt = sub.add_parser("roundtrip", help="create/insert/select once on a Fereld worker")
    rt.add_argument("body", nargs="?", default="hello from fereld")
    sv = sub.add_parser("serve", help="run the API on a Fereld worker")
    sv.add_argument("--seconds", type=int, default=600)
    lc = sub.add_parser("local", help="run the API in this process")
    lc.add_argument("--port", type=int, default=API_PORT)
    args = parser.parse_args(argv)

    if args.cmd == "roundtrip":
        print(json.dumps(roundtrip.remote(args.body), indent=2))
    elif args.cmd == "serve":
        call = serve.spawn(args.seconds)
        print(f"Task {call.task_id}: API on port {API_PORT} of the worker's host for up to {args.seconds}s.")
        print(f"Try: curl http://<worker-host>:{API_PORT}/health   (stop early: fereld cancel {call.task_id})")
    else:
        run_api("127.0.0.1", args.port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
