#!/usr/bin/env bash
# Disposable streaming replica drill. Does not read an operator's database URL.
set -euo pipefail
unset PYTHONOPTIMIZE
cd "$(dirname "$0")/.."
POSTGRES_PASSWORD=$(openssl rand -hex 24)
PGPASSWORD=$(openssl rand -hex 24)
export POSTGRES_PASSWORD PGPASSWORD
FERELD_API_KEY=$(openssl rand -hex 24)
FERELD_CLUSTER_TOKEN=$(openssl rand -hex 24)
FERELD_MASTER_KEY=$(openssl rand -hex 32)
export FERELD_API_KEY FERELD_CLUSTER_TOKEN FERELD_MASTER_KEY
network="fereld-dr-$(openssl rand -hex 8)"
primary=
standby=
cleanup() {
    set +e
    if [[ -n "$standby" ]]; then docker rm -fv "$standby" >/dev/null; fi
    if [[ -n "$primary" ]]; then docker rm -fv "$primary" >/dev/null; fi
    docker network rm "$network" >/dev/null
}
docker network create "$network" >/dev/null
trap cleanup EXIT
wait_sql() {
    local container="$1" query="$2"
    for ((i=0; i<60; i++)); do
        if [[ "$(docker exec "$container" psql -U postgres -d postgres -Atqc "$query" 2>/dev/null)" == "t" ]]; then
            return 0
        fi
        sleep 1
    done
    echo "Timed out waiting for PostgreSQL condition: $query" >&2
    return 1
}
primary=$(docker run -d --network "$network" --network-alias primary -p 127.0.0.1::5432 \
    -e POSTGRES_PASSWORD -e PGPASSWORD postgres:17)
wait_sql "$primary" "SELECT current_setting('listen_addresses') = '*'"
docker exec -i "$primary" psql -U postgres -v ON_ERROR_STOP=1 <<'SQL'
\getenv password PGPASSWORD
CREATE ROLE replicator WITH REPLICATION LOGIN PASSWORD :'password';
SQL
docker exec -u postgres "$primary" sh -ec 'echo "host replication replicator all scram-sha-256" >> "$PGDATA/pg_hba.conf"; pg_ctl reload'
standby=$(docker run -d --network "$network" -p 127.0.0.1::5432 -e PGPASSWORD postgres:17 bash -ec '
    chown postgres:postgres "$PGDATA"
    chmod 700 "$PGDATA"
    gosu postgres pg_basebackup -h primary -U replicator -D "$PGDATA" -R -X stream -w
    exec gosu postgres postgres -D "$PGDATA"
')
wait_sql "$standby" 'SELECT pg_is_in_recovery()'
wait_sql "$primary" "SELECT EXISTS (SELECT 1 FROM pg_stat_replication WHERE state = 'streaming')"
primary_port=$(docker port "$primary" 5432/tcp)
standby_port=$(docker port "$standby" 5432/tcp)
export FERELD_DATABASE_URL="postgresql://postgres:$POSTGRES_PASSWORD@127.0.0.1:${primary_port##*:},127.0.0.1:${standby_port##*:}/postgres?target_session_attrs=read-write&connect_timeout=3"
python - "$primary" "$standby" <<'PY'
import subprocess
import sys
import time

from control_plane.database import Database, init_db
from control_plane.db_backend import get_db
from control_plane.durable_scheduler import DurableScheduler as scheduler

primary, standby = sys.argv[1:]
init_db()
scheduler.enqueue_task(dict(task_id="promotion", app_name="drill", function_name="compute",
                            org_id="default-org", image="python", payload_b64="e30="))
task = scheduler.claim_next_task_for_worker("before", lease_ttl=5)
assert task["status"] == "RUNNING" and task["attempt_count"] == 1
with get_db() as db:
    lsn = db.execute("SELECT pg_current_wal_flush_lsn()::text AS pos").fetchone()["pos"]

for _ in range(60):
    replay = subprocess.check_output(
        ["docker", "exec", standby, "psql", "-U", "postgres", "-Atqc",
         f"SELECT pg_last_wal_replay_lsn() >= '{lsn}'::pg_lsn"], text=True)
    if replay.strip() == "t":
        break
    time.sleep(1)
else:
    raise RuntimeError("Standby did not replay the claim")
started = time.monotonic()
subprocess.run(["docker", "kill", primary], check=True, stdout=subprocess.DEVNULL)
if subprocess.check_output(["docker", "inspect", "-f", "{{.State.Running}}", primary], text=True).strip() != "false":
    raise RuntimeError("Original primary is not fenced")
subprocess.run(["docker", "exec", "-u", "postgres", standby, "pg_ctl", "promote", "-w", "-t", "60"], check=True)
# Leave the live pool and DSN untouched. libpq must select the writable endpoint.
with get_db() as db:
    old = db.execute("SELECT * FROM tasks WHERE task_id='promotion'").fetchone()
assert old["status"] == "RUNNING"
time.sleep(max(0, old["lease_expires_at"] - time.time() + 0.05))
Database.prepare_startup_recovery()
current = scheduler.claim_next_task_for_worker("after")
assert current["task_id"] == "promotion" and current["attempt_count"] == 2
assert current["fencing_token"] > old["fencing_token"]
assert not scheduler.complete_task_attempt("promotion", "before", "e30=", attempt_id=old["attempt_id"],
                                           fencing_token=old["fencing_token"])["accepted"]
assert scheduler.complete_task_attempt("promotion", "after", "e30=", attempt_id=current["attempt_id"],
                                       fencing_token=current["fencing_token"])["accepted"]
with get_db() as db:
    statuses = db.execute("SELECT status FROM task_attempts WHERE task_id='promotion' ORDER BY fencing_token").fetchall()
    assert [r["status"] for r in statuses] == ["LEASE_EXPIRED", "COMPLETED"]
    assert db.execute("SELECT status FROM tasks WHERE task_id='promotion'").fetchone()["status"] == "COMPLETED"
elapsed = time.monotonic() - started
print("Confirmed replay, promotion, live pool reconnection, stale rejection and one completed attempt")
print(f"primary_loss_to_verified_completion_seconds={elapsed:.3f}")
if elapsed >= 30:
    raise RuntimeError("Recovery exceeded the 30-second drill target")
PY
