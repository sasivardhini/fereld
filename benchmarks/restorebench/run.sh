#!/usr/bin/env bash
# restorebench: back up a seeded PostgreSQL database, restore it into an isolated
# target, verify row counts and checksums, and write results/<timestamp>.json.
#
# Usage:
#   ./run.sh                                  # all contenders, 3 runs each
#   RUNS=5 CONTENDERS="plain-compose" ./run.sh
#   FERELD_BIN=/path/to/fereld ./run.sh
#
# Needs: bash, docker with the compose plugin, python3 (timing and JSON only).
# The script only removes resources it created itself (named with a unique prefix).
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="$HERE/compose.yaml"
SEED_FILE="$HERE/seed.sql"
RESULTS_DIR="$HERE/results"

# Must match the image in compose.yaml.
PG_IMAGE="postgres:17.2-alpine@sha256:7e5df973a74872482e320dcbdeb055e178d6f42de0558b083892c50cda833c96"
PG_USER="bench"
PG_DB="bench"
PG_PASSWORD="bench-only-password"

RUNS="${RUNS:-3}"
CONTENDERS="${CONTENDERS:-plain-compose fereld}"

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
RUN_ID="restorebench$(date +%s)$$"
WORK="$(mktemp -d "${TMPDIR:-/tmp}/restorebench.XXXXXX")"
RUNS_FILE="$WORK/runs.jsonl"
: > "$RUNS_FILE"

# Resources this script created; cleanup removes exactly these.
CREATED_PROJECTS=""
CREATED_CONTAINERS=""
CREATED_NETWORKS=""

log() { printf '[restorebench] %s\n' "$*" >&2; }

cleanup() {
    local status=$?
    set +e
    for c in $CREATED_CONTAINERS; do docker rm -f "$c" >/dev/null 2>&1; done
    for n in $CREATED_NETWORKS; do docker network rm "$n" >/dev/null 2>&1; done
    for p in $CREATED_PROJECTS; do
        docker compose -p "$p" -f "$COMPOSE_FILE" down -v --remove-orphans >/dev/null 2>&1
    done
    rm -rf "$WORK"
    exit "$status"
}
trap cleanup EXIT INT TERM

now() { python3 -c 'import time; print(f"{time.time():.4f}")'; }
elapsed() { python3 -c 'import sys; print(f"{float(sys.argv[2]) - float(sys.argv[1]):.4f}")' "$1" "$2"; }

# Row count and md5 of every row in primary-key order, per table.
VERIFY_SQL="SET TimeZone = 'UTC';
SELECT 'customers', count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY id), '')) FROM customers t
UNION ALL
SELECT 'orders', count(*), md5(coalesce(string_agg(t::text, '|' ORDER BY id), '')) FROM orders t;"

source_checksums() { # project
    docker compose -p "$1" -f "$COMPOSE_FILE" exec -T -e PGPASSWORD="$PG_PASSWORD" db \
        psql -qAt -h 127.0.0.1 -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 -c "$VERIFY_SQL"
}

target_checksums() { # container
    docker exec -e PGPASSWORD="$PG_PASSWORD" "$1" \
        psql -qAt -h 127.0.0.1 -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 -c "$VERIFY_SQL"
}

seed_project() { # project
    log "seeding $1 (100,000 rows)"
    docker compose -p "$1" -f "$COMPOSE_FILE" exec -T -e PGPASSWORD="$PG_PASSWORD" db \
        psql -q -h 127.0.0.1 -U "$PG_USER" -d "$PG_DB" -v ON_ERROR_STOP=1 < "$SEED_FILE" >/dev/null
}

record_run() { # json fields as key=value pairs (numbers, true/false or strings)
    python3 - "$RUNS_FILE" "$@" <<'PY'
import json, sys
path, pairs = sys.argv[1], sys.argv[2:]
rec = {}
for pair in pairs:
    key, _, value = pair.partition("=")
    if value in ("true", "false"):
        rec[key] = value == "true"
    else:
        try:
            rec[key] = float(value) if "." in value else int(value)
        except ValueError:
            rec[key] = value
with open(path, "a") as fh:
    fh.write(json.dumps(rec) + "\n")
PY
}

# ---------------------------------------------------------------- plain-compose
# Operator commands, from "take a backup" to "isolated target verified and removed".
PLAIN_STEPS='docker compose exec -T db pg_dump -U bench -Fc bench > backup.dump
docker network create --internal restore-check
docker run -d --name restore-target --network restore-check -e POSTGRES_PASSWORD=... postgres:17.2-alpine
docker exec restore-target pg_isready -h 127.0.0.1   (repeat until ready)
docker exec -i restore-target pg_restore -U bench -d bench --no-owner --exit-on-error < backup.dump
docker compose exec -T db psql -c "<row count + md5 query>" > source.txt
docker exec restore-target psql -c "<row count + md5 query>" > target.txt
diff source.txt target.txt
docker rm -f restore-target
docker network rm restore-check'

run_plain_compose() {
    local project="${RUN_ID}plain"
    CREATED_PROJECTS="$CREATED_PROJECTS $project"
    log "plain-compose: starting stack $project"
    docker compose -p "$project" -f "$COMPOSE_FILE" up -d --wait >/dev/null
    seed_project "$project"
    source_checksums "$project" > "$WORK/plain-source.txt"

    local i
    for i in $(seq 1 "$RUNS"); do
        local dump="$WORK/plain-$i.dump"
        local net="${RUN_ID}net$i"
        local target="${RUN_ID}target$i"

        local t0 t1 t2 t3
        t0="$(now)"
        docker compose -p "$project" -f "$COMPOSE_FILE" exec -T -e PGPASSWORD="$PG_PASSWORD" db \
            pg_dump -h 127.0.0.1 -U "$PG_USER" -Fc "$PG_DB" > "$dump"
        t1="$(now)"

        CREATED_NETWORKS="$CREATED_NETWORKS $net"
        docker network create --internal "$net" >/dev/null
        CREATED_CONTAINERS="$CREATED_CONTAINERS $target"
        docker run -d --name "$target" --network "$net" \
            -e POSTGRES_USER="$PG_USER" -e POSTGRES_PASSWORD="$PG_PASSWORD" -e POSTGRES_DB="$PG_DB" \
            "$PG_IMAGE" >/dev/null
        local waited=0
        # TCP check: the image's temporary init server listens on the socket only.
        until docker exec "$target" pg_isready -q -h 127.0.0.1 -U "$PG_USER" -d "$PG_DB" 2>/dev/null; do
            waited=$((waited + 1))
            if [ "$waited" -gt 120 ]; then log "target $target never became ready"; exit 1; fi
            sleep 0.5
        done
        docker exec -i -e PGPASSWORD="$PG_PASSWORD" "$target" \
            pg_restore -h 127.0.0.1 -U "$PG_USER" -d "$PG_DB" --no-owner --exit-on-error < "$dump"
        t2="$(now)"

        target_checksums "$target" > "$WORK/plain-target-$i.txt"
        local passed=false
        if diff -q "$WORK/plain-source.txt" "$WORK/plain-target-$i.txt" >/dev/null; then passed=true; fi
        t3="$(now)"

        docker rm -f "$target" >/dev/null
        docker network rm "$net" >/dev/null

        local backup_s restore_s verify_s total_s dump_bytes
        backup_s="$(elapsed "$t0" "$t1")"
        restore_s="$(elapsed "$t1" "$t2")"
        verify_s="$(elapsed "$t2" "$t3")"
        total_s="$(elapsed "$t0" "$t3")"
        dump_bytes="$(wc -c < "$dump" | tr -d ' ')"
        log "plain-compose run $i: backup ${backup_s}s restore ${restore_s}s verify ${verify_s}s passed=$passed"
        record_run contender=plain-compose run="$i" backup_seconds="$backup_s" restore_seconds="$restore_s" \
            verify_seconds="$verify_s" total_seconds="$total_s" passed="$passed" backup_bytes="$dump_bytes" \
            integrity_checked_by=run.sh
    done
    cp "$WORK/plain-source.txt" "$WORK/source-checksums.txt"
}

# ----------------------------------------------------------------------- fereld
FERELD_STEPS='fereld host db-backup --project P --file compose.yaml --service db
fereld host drill --project P --file compose.yaml --service db --json'

resolve_fereld() {
    if [ -n "${FERELD_BIN:-}" ]; then echo "$FERELD_BIN"; return; fi
    if command -v fereld >/dev/null 2>&1; then command -v fereld; return; fi
    local repo_bin="$HERE/../../.venv/bin/fereld"
    if [ -x "$repo_bin" ]; then echo "$repo_bin"; return; fi
    echo ""
}

run_fereld() {
    local fereld
    fereld="$(resolve_fereld)"
    if [ -z "$fereld" ]; then
        log "fereld: SKIPPED - no fereld CLI found (set FERELD_BIN or install the SDK)"
        record_run contender=fereld skipped=true reason="fereld CLI not found"
        return 0
    fi
    if ! "$fereld" host drill --help >/dev/null 2>&1 || ! "$fereld" host db-backup --help >/dev/null 2>&1; then
        log "fereld: SKIPPED - this fereld CLI ($fereld) has no 'host db-backup' / 'host drill' subcommands yet"
        record_run contender=fereld skipped=true reason="fereld host db-backup/drill not available in this CLI"
        return 0
    fi

    # Keep Fereld's backups, drill reports and keys inside this run's temp directory so
    # the benchmark leaves nothing behind. Set FERELD_HOST_STATE_DIR yourself to keep them.
    export FERELD_HOST_STATE_DIR="${FERELD_HOST_STATE_DIR:-$WORK/fereld-state}"

    local project="${RUN_ID}fereld"
    CREATED_PROJECTS="$CREATED_PROJECTS $project"
    log "fereld: deploying $project with fereld host deploy"
    "$fereld" host deploy --project "$project" --file "$COMPOSE_FILE" >/dev/null
    docker compose -p "$project" -f "$COMPOSE_FILE" up -d --wait >/dev/null  # no-op if already healthy
    seed_project "$project"
    source_checksums "$project" > "$WORK/fereld-source.txt"
    [ -f "$WORK/source-checksums.txt" ] || cp "$WORK/fereld-source.txt" "$WORK/source-checksums.txt"

    local i
    for i in $(seq 1 "$RUNS"); do
        local t0 t1 t2
        t0="$(now)"
        "$fereld" host db-backup --project "$project" --file "$COMPOSE_FILE" --service db > "$WORK/fereld-backup-$i.txt"
        t1="$(now)"
        local drill_status=0
        "$fereld" host drill --project "$project" --file "$COMPOSE_FILE" --service db --json \
            > "$WORK/fereld-drill-$i.json" || drill_status=$?
        t2="$(now)"

        python3 - "$RUNS_FILE" "$i" "$(elapsed "$t0" "$t1")" "$(elapsed "$t1" "$t2")" "$drill_status" \
            "$WORK/fereld-drill-$i.json" <<'PY'
import json, sys
path, run, backup_cmd_s, drill_wall_s, status, report_path = sys.argv[1:]
try:
    report = json.load(open(report_path))
except (OSError, ValueError) as exc:
    report = {"error": f"drill did not print a JSON report: {exc}"}
rec = {
    "contender": "fereld",
    "run": int(run),
    "backup_command_seconds": float(backup_cmd_s),
    "drill_wall_seconds": float(drill_wall_s),
    "drill_exit_status": int(status),
    "backup_seconds": report.get("backup_seconds"),
    "restore_seconds": report.get("restore_seconds"),
    "total_seconds": report.get("total_seconds"),
    "passed": bool(report.get("passed")) and int(status) == 0,
    "checks": report.get("checks"),
    "integrity_checked_by": "fereld host drill report (not independently re-checked by run.sh)",
}
if "error" in report:
    rec["error"] = report["error"]
with open(path, "a") as fh:
    fh.write(json.dumps(rec) + "\n")
PY
        log "fereld run $i: drill exit $drill_status"
    done
}

# --------------------------------------------------------------------- main
command -v docker >/dev/null || { log "docker not found"; exit 1; }
command -v python3 >/dev/null || { log "python3 not found"; exit 1; }
docker compose version >/dev/null || { log "docker compose plugin not found"; exit 1; }
mkdir -p "$RESULTS_DIR"

log "pulling pinned image $PG_IMAGE"
docker pull -q "$PG_IMAGE" >/dev/null

for contender in $CONTENDERS; do
    case "$contender" in
        plain-compose) run_plain_compose ;;
        fereld) run_fereld ;;
        *) log "unknown contender: $contender"; exit 1 ;;
    esac
done

OUT="$RESULTS_DIR/$STAMP.json"
cpu_model="$( (sysctl -n machdep.cpu.brand_string 2>/dev/null || grep -m1 'model name' /proc/cpuinfo 2>/dev/null | cut -d: -f2) | sed 's/^ *//' || true)"
cpu_count="$(getconf _NPROCESSORS_ONLN 2>/dev/null || nproc 2>/dev/null || echo unknown)"
mem_bytes="$(sysctl -n hw.memsize 2>/dev/null || awk '/MemTotal/ {print $2 * 1024}' /proc/meminfo 2>/dev/null || echo unknown)"
docker_server="$(docker version --format '{{.Server.Version}}' 2>/dev/null || echo unknown)"
docker_compose="$(docker compose version --short 2>/dev/null || echo unknown)"
docker_info="$(docker info --format '{{.OperatingSystem}}; {{.NCPU}} CPUs; {{.MemTotal}} bytes' 2>/dev/null || echo unknown)"

python3 - "$RUNS_FILE" "$OUT" "$STAMP" "$RUNS" "$PG_IMAGE" "$(uname -srm)" "$cpu_model" "$cpu_count" "$mem_bytes" \
    "$docker_server" "$docker_compose" "$docker_info" "$PLAIN_STEPS" "$FERELD_STEPS" \
    "$(cat "$WORK/source-checksums.txt" 2>/dev/null || true)" <<'PY'
import json, statistics, sys
(runs_path, out, stamp, runs, image, uname, cpu_model, cpu_count, mem, dsrv, dcomp, dinfo,
 plain_steps, fereld_steps, source_sums) = sys.argv[1:]
records = [json.loads(line) for line in open(runs_path) if line.strip()]
steps = {
    "plain-compose": [s for s in plain_steps.splitlines() if s.strip()],
    "fereld": [s for s in fereld_steps.splitlines() if s.strip()],
}
contenders = {}
for rec in records:
    contenders.setdefault(rec["contender"], []).append(rec)

summary = {}
for name, recs in contenders.items():
    if any(r.get("skipped") for r in recs):
        summary[name] = {"skipped": True, "reason": recs[0].get("reason")}
        continue
    entry = {"runs": len(recs), "all_passed": all(r.get("passed") for r in recs),
             "operator_steps": len(steps.get(name, [])), "operator_commands": steps.get(name, [])}
    for key in ("backup_seconds", "restore_seconds", "verify_seconds", "total_seconds",
                "backup_command_seconds", "drill_wall_seconds", "backup_bytes"):
        values = [r[key] for r in recs if isinstance(r.get(key), (int, float))]
        if values:
            entry[f"median_{key}"] = round(statistics.median(values), 4)
    summary[name] = entry

doc = {
    "benchmark": "restorebench",
    "timestamp_utc": stamp,
    "runs_per_contender": int(runs),
    "dataset": {"tables": {"customers": 20000, "orders": 80000}, "total_rows": 100000, "seed": "seed.sql"},
    "image": image,
    "source_checksums": [line.split("|") for line in source_sums.splitlines() if line.strip()],
    "hardware": {"uname": uname, "cpu_model": cpu_model, "cpu_count": cpu_count, "memory_bytes": mem,
                 "docker_server_version": dsrv, "docker_compose_version": dcomp, "docker_info": dinfo},
    "summary": summary,
    "runs": records,
    "notes": "Timings are wall-clock seconds measured with python3 time.time() around each command; "
             "each timestamp adds roughly 20-50 ms of interpreter start-up. Medians over all runs.",
}
with open(out, "w") as fh:
    json.dump(doc, fh, indent=2)
    fh.write("\n")
print(out)
PY
log "wrote $OUT"
