"""Per-database backups and restore drills for any `fereld host` Compose project.

For whole-application recovery of a Git-backed release (source, PostgreSQL and
volumes restored as a new project), see recovery.py (`fereld host backup/restore`).

Backs up the databases and named volumes of a hosted Compose project,
restores them into an isolated throwaway container to prove the backup
works (a "drill"), and restores into the live service when asked.

Runs on the deployment host. Docker access is privileged; trusted operators only.

Honest limits:
- Backups are written to the local host state directory. Copy them off-host.
- Row counts are recorded just before the dump. A database that is being
  written to during the backup can legitimately differ; quiesce writes for
  an exact drill.
- Drill reports are signed with an HMAC key kept on this host. The signature
  shows the report was not edited after the drill; it is not third-party proof.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import shutil
import subprocess
import sys
import time
import uuid

ENGINE_PATTERNS = (
    # Match the image's repository name exactly so PostgREST, postgres-exporter or
    # postgres-meta sidecars are not mistaken for a database.
    ("postgres", re.compile(r"(^|/)(postgres|postgresql|postgis|pgvector|timescaledb[\w-]*)(:|@|$)", re.I)),
    ("mariadb", re.compile(r"(^|/)mariadb(:|@|$)", re.I)),
    ("mysql", re.compile(r"(^|/)(mysql|percona)(:|@|$)", re.I)),
    ("mongo", re.compile(r"(^|/)mongo(db)?(:|@|$)", re.I)),
)

PROJECT_RE = re.compile(r"[a-z0-9][a-z0-9_-]{0,62}")
ID_RE = re.compile(r"[0-9a-f]{32}")


# ---------------------------------------------------------------- helpers

def _run(args, *, input_file=None, output_file=None, check=True, timeout=None, input_bytes=None):
    """Run a command, streaming stdin/stdout to files when given."""
    stdin = open(input_file, "rb") if input_file else (subprocess.PIPE if input_bytes is not None else subprocess.DEVNULL)
    stdout = open(output_file, "wb") if output_file else subprocess.PIPE
    try:
        if input_bytes is not None:
            res = subprocess.run(args, input=input_bytes, stdout=stdout, stderr=subprocess.PIPE, timeout=timeout)
        else:
            res = subprocess.run(args, stdin=stdin, stdout=stdout, stderr=subprocess.PIPE, timeout=timeout)
    finally:
        if input_file:
            stdin.close()
        if output_file:
            stdout.close()
    if check and res.returncode != 0:
        err = (res.stderr or b"").decode(errors="replace").strip()
        raise RuntimeError(f"{' '.join(args[:4])}... failed: {err[-800:]}")
    return res


def _text(args, timeout=120, input_bytes=None):
    res = _run(args, timeout=timeout, input_bytes=input_bytes)
    return res.stdout.decode().strip()


def compose_base(project, manifest):
    if not PROJECT_RE.fullmatch(project):
        raise ValueError("Invalid Compose project name")
    path = Path(manifest).expanduser().resolve(strict=True)
    return ["docker", "compose", "--project-name", project, "--project-directory", str(path.parent), "--file", str(path)]


def compose_config(project, manifest):
    return json.loads(_text(compose_base(project, manifest) + ["config", "--format", "json"]))


def detect_engine(image):
    image = image or ""
    for engine, pattern in ENGINE_PATTERNS:
        if pattern.search(image):
            return engine
    return None


def data_services(config):
    """Return {service: engine} for services that hold a supported database."""
    found = {}
    for name, svc in (config.get("services") or {}).items():
        engine = detect_engine(svc.get("image"))
        if engine:
            found[name] = engine
    return found


def named_volumes(config):
    """Return [(service, compose_volume_key, docker_volume_name, target)]."""
    declared = config.get("volumes") or {}
    out = []
    for name, svc in (config.get("services") or {}).items():
        for vol in svc.get("volumes") or []:
            if isinstance(vol, dict) and vol.get("type") == "volume" and vol.get("source"):
                key = vol["source"]
                docker_name = (declared.get(key) or {}).get("name") or key
                out.append((name, key, docker_name, vol.get("target")))
    return out


def container_id(project, manifest, service):
    cid = _text(compose_base(project, manifest) + ["ps", "--quiet", "--status", "running", service])
    cid = cid.splitlines()[0].strip() if cid else ""
    if not cid:
        raise RuntimeError(f"Service {service!r} is not running in project {project!r}")
    return cid


def _sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _project_dir(project):
    from .releases import _project_dir as release_dir
    return release_dir(project)


def _write_json(path, data):
    path = Path(path)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True))
    os.replace(tmp, path)


# ------------------------------------------------------------ engine shell

# Commands run inside the database container through `sh -c` so that
# credentials come from the container's own environment and never appear
# in the host process list.

PG_USER = '"${POSTGRES_USER:-postgres}"'
PG_DBS = (
    f"psql -U {PG_USER} -d postgres -tAc "
    "\"select datname from pg_database where not datistemplate order by 1\""
)
PG_COUNTS = (
    "select coalesce(json_object_agg(t, n), '{}'::json) from ("
    " select format('%I.%I', schemaname, relname) as t,"
    " (xpath('/row/c/text()', query_to_xml(format('select count(*) as c from %I.%I', schemaname, relname), false, true, '')))[1]::text::bigint as n"
    " from pg_stat_user_tables) s"
)
PG_CHECKSUMS = (
    "select coalesce(json_object_agg(t, h), '{}'::json) from ("
    " select format('%I.%I', schemaname, relname) as t,"
    " (xpath('/row/h/text()', query_to_xml("
    "   format('select coalesce(md5(string_agg(r_hash, '''' order by r_hash)), ''empty'') as h from (select md5(t::text) as r_hash from %I.%I as t) sub', schemaname, relname),"
    "   false, true, '')))[1]::text as h"
    " from pg_stat_user_tables) s"
)
# MYSQL_PWD keeps the root password out of the container's process list.
MY_CLIENT = ('c=$(command -v mariadb || command -v mysql); '
             'export MYSQL_PWD="${MARIADB_ROOT_PASSWORD:-${MYSQL_ROOT_PASSWORD:-}}"')
MY_DUMP = 'd=$(command -v mariadb-dump || command -v mysqldump)'
MY_SYSTEM = "('mysql','information_schema','performance_schema','sys')"
MY_TABLES = (
    "select concat(table_schema,'.',table_name) from information_schema.tables "
    f"where table_type='BASE TABLE' and table_schema not in {MY_SYSTEM} order by 1"
)
MONGO_COUNTS = (
    "const o={};db.adminCommand({listDatabases:1}).databases.map(d=>d.name)"
    ".filter(n=>!['admin','local','config'].includes(n)).forEach(n=>{const d=db.getSiblingDB(n);"
    "d.getCollectionNames().forEach(c=>{o[n+'.'+c]=d.getCollection(c).countDocuments({})})});print(JSON.stringify(o))"
)
MONGO_AUTH = (
    'u="${MONGO_INITDB_ROOT_USERNAME:-}"; p="${MONGO_INITDB_ROOT_PASSWORD:-}"; '
    'a=""; [ -n "$u" ] && a="--username $u --password $p --authenticationDatabase admin"'
)


def _sh(cid, script, *, interactive=False):
    return ["docker", "exec"] + (["-i"] if interactive else []) + [cid, "sh", "-c", script]


def _mysql_counts(cid):
    tables = _text(_sh(cid, f'{MY_CLIENT}; "$c" -uroot -N -B -e "{MY_TABLES}"'))
    counts = {}
    names = [t for t in tables.splitlines() if t.strip()]
    if names:
        def ident(name):
            return "`" + name.replace("`", "``") + "`"

        def literal(name):
            return "'" + name.replace("\\", "\\\\").replace("'", "''") + "'"

        query = " union all ".join(
            "select {0}, count(*) from {1}.{2}".format(literal(t), *map(ident, t.split(".", 1))) for t in names
        ) + ";\n"
        # The query goes through stdin so table names never reach the shell.
        out = _text(["docker", "exec", "-i", cid, "sh", "-c", f'{MY_CLIENT}; "$c" -uroot -N -B'],
                    input_bytes=query.encode())
        for line in out.splitlines():
            name, _, n = line.rpartition("\t")
            counts[name] = int(n)
    return counts


def row_counts(engine, cid):
    """Exact per-table (or per-collection) row counts inside a container."""
    if engine == "postgres":
        counts = {}
        for db in _text(_sh(cid, PG_DBS)).split():
            raw = _text(_sh(cid, f'psql -U {PG_USER} -d "{db}" -tAc "{PG_COUNTS}"')) or "{}"
            for table, n in json.loads(raw).items():
                counts[f"{db}:{table}"] = n
        return counts
    if engine in ("mysql", "mariadb"):
        return _mysql_counts(cid)
    if engine == "mongo":
        out = _text(_sh(cid, f'{MONGO_AUTH}; mongosh --quiet $a --eval "{MONGO_COUNTS}"'))
        return json.loads(out.splitlines()[-1] if out else "{}")
    raise ValueError(f"Unsupported engine {engine}")


def table_checksums(engine, cid):
    """Order-independent per-table content checksums inside a database container."""
    if engine == "postgres":
        checksums = {}
        for db in _text(_sh(cid, PG_DBS)).split():
            raw = _text(_sh(cid, f'psql -U {PG_USER} -d "{db}" -tAc "{PG_CHECKSUMS}"')) or "{}"
            for table, h in json.loads(raw).items():
                checksums[f"{db}:{table}"] = str(h)
        return checksums
    if engine in ("mysql", "mariadb"):
        tables = _text(_sh(cid, f'{MY_CLIENT}; "$c" -uroot -N -B -e "{MY_TABLES}"'))
        names = [t for t in tables.splitlines() if t.strip()]
        if not names:
            return {}
        def ident(name):
            return "`" + name.replace("`", "``") + "`"
        stmt = "checksum table " + ", ".join(".".join(map(ident, t.split(".", 1))) for t in names) + ";"
        out = _text(["docker", "exec", "-i", cid, "sh", "-c", f'{MY_CLIENT}; "$c" -uroot -N -B'], input_bytes=stmt.encode())
        checksums = {}
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) >= 2:
                checksums[parts[0]] = parts[1]
        return checksums
    if engine == "mongo":
        script = (
            "const o={};db.adminCommand({listDatabases:1}).databases.map(d=>d.name)"
            ".filter(n=>!['admin','local','config'].includes(n)).forEach(n=>{const d=db.getSiblingDB(n);"
            "d.getCollectionNames().forEach(c=>{const rows=d.getCollection(c).find().toArray()"
            ".map(r=>JSON.stringify(r)).sort();o[n+'.'+c]=rows.join('|').length+':'+"
            "rows.reduce((a,s)=>{for(let i=0;i<s.length;i++)a=((a<<5)-a+s.charCodeAt(i))|0;return a},0)})});"
            "print(JSON.stringify(o))"
        )
        out = _text(_sh(cid, f'{MONGO_AUTH}; mongosh --quiet $a --eval "{script}"'))
        return json.loads(out.splitlines()[-1] if out else "{}")
    raise ValueError(f"Unsupported engine {engine}")


def dump(engine, cid, out_path):
    """Write a logical dump of every user database in the container to out_path."""
    if engine == "postgres":
        # One custom-format archive per database, bundled as a tar stream.
        script = (
            "set -e; d=$(mktemp -d); "
            f"for db in $({PG_DBS}); do pg_dump -U {PG_USER} -Fc -d \"$db\" -f \"$d/$db.dump\"; done; "
            "tar -C \"$d\" -cf - . ; rm -rf \"$d\""
        )
    elif engine in ("mysql", "mariadb"):
        script = (
            f'{MY_CLIENT}; {MY_DUMP}; dbs=$("$c" -uroot -N -B -e '
            f'"select schema_name from information_schema.schemata where schema_name not in {MY_SYSTEM}"); '
            '[ -z "$dbs" ] && exit 0; '
            '"$d" -uroot --single-transaction --routines --triggers --events --databases $dbs'
        )
    elif engine == "mongo":
        script = f"{MONGO_AUTH}; mongodump $a --archive --quiet"
    else:
        raise ValueError(f"Unsupported engine {engine}")
    _run(_sh(cid, script), output_file=out_path)


def load(engine, cid, in_path, *, clean=False):
    """Load a dump produced by `dump` into the container."""
    if engine == "postgres":
        clean_flags = "--clean --if-exists " if clean else ""
        script = (
            "set -e; d=$(mktemp -d); tar -C \"$d\" -xf -; "
            "for f in \"$d\"/*.dump; do [ -e \"$f\" ] || continue; db=$(basename \"$f\" .dump); "
            f"psql -U {PG_USER} -d postgres -tAc \"select 1 from pg_database where datname='$db'\" | grep -q 1 "
            f"|| createdb -U {PG_USER} \"$db\"; "
            f"pg_restore -U {PG_USER} {clean_flags}--no-owner --exit-on-error -d \"$db\" \"$f\"; done; rm -rf \"$d\""
        )
    elif engine in ("mysql", "mariadb"):
        script = f'{MY_CLIENT}; "$c" -uroot'
    elif engine == "mongo":
        script = f"{MONGO_AUTH}; mongorestore $a --archive --quiet" + (" --drop" if clean else "")
    else:
        raise ValueError(f"Unsupported engine {engine}")
    _run(_sh(cid, script, interactive=True), input_file=in_path)


def _ready(engine, cid):
    probes = {
        "postgres": f"pg_isready -U {PG_USER} -h 127.0.0.1 && psql -U {PG_USER} -d postgres -tAc 'select 1'",
        "mysql": f'{MY_CLIENT}; "$c" -uroot -h 127.0.0.1 -e "select 1"',
        "mariadb": f'{MY_CLIENT}; "$c" -uroot -h 127.0.0.1 -e "select 1"',
        "mongo": f"{MONGO_AUTH}; mongosh --quiet $a --eval 'db.runCommand({{ping:1}}).ok'",
    }
    return _run(_sh(cid, probes[engine]), check=False, timeout=30).returncode == 0


def _scratch_env(engine):
    pw = secrets.token_hex(16)
    if engine == "postgres":
        return {"POSTGRES_PASSWORD": pw}
    if engine == "mariadb":
        return {"MARIADB_ROOT_PASSWORD": pw}
    if engine == "mysql":
        return {"MYSQL_ROOT_PASSWORD": pw}
    return {}


# ----------------------------------------------------------------- backup

def _service_image(config, service):
    image = (config.get("services") or {}).get(service, {}).get("image")
    if not image:
        raise ValueError(f"Service {service!r} has no image")
    return image


def backup_service(project, manifest, service, engine=None, reason="manual", config=None):
    config = config or compose_config(project, manifest)
    engine = engine or data_services(config).get(service)
    if not engine:
        raise ValueError(f"Service {service!r} is not a supported database (postgres, mysql, mariadb, mongo)")
    cid = container_id(project, manifest, service)
    backup_id = uuid.uuid4().hex
    directory = _project_dir(project) / "backups" / backup_id
    directory.mkdir(parents=True, mode=0o700)
    started = time.time()
    counts = row_counts(engine, cid)
    checksums = table_checksums(engine, cid)
    path = directory / f"{service}.{engine}.dump"
    try:
        dump(engine, cid, path)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    os.chmod(path, 0o600)
    meta = {
        "id": backup_id,
        "project": project,
        "service": service,
        "engine": engine,
        "image": _service_image(config, service),
        "created_at": started,
        "seconds": round(time.time() - started, 3),
        "file": str(path),
        "sha256": _sha256(path),
        "size_bytes": path.stat().st_size,
        "row_counts": counts,
        "table_checksums": checksums,
        "reason": reason,
    }
    _write_json(directory / "meta.json", meta)
    return meta


def backup_volume(project, docker_volume, reason="manual"):
    backup_id = uuid.uuid4().hex
    directory = _project_dir(project) / "backups" / backup_id
    directory.mkdir(parents=True, mode=0o700)
    path = directory / f"{docker_volume}.tar"
    started = time.time()
    try:
        _run(["docker", "run", "--rm", "--network", "none", "-v", f"{docker_volume}:/data:ro",
              "alpine:3.20", "tar", "-C", "/data", "-cf", "-", "."], output_file=path)
    except Exception:
        shutil.rmtree(directory, ignore_errors=True)
        raise
    os.chmod(path, 0o600)
    meta = {
        "id": backup_id, "project": project, "service": None, "engine": "volume",
        "volume": docker_volume, "created_at": started, "seconds": round(time.time() - started, 3),
        "file": str(path), "sha256": _sha256(path), "size_bytes": path.stat().st_size, "reason": reason,
    }
    _write_json(directory / "meta.json", meta)
    return meta


def backup_project(project, manifest, services=None, include_volumes=False, reason="manual"):
    config = compose_config(project, manifest)
    targets = data_services(config)
    if services:
        unknown = [s for s in services if s not in targets]
        if unknown:
            raise ValueError(f"Not a supported database service: {', '.join(unknown)}")
        targets = {s: targets[s] for s in services}
    results = [backup_service(project, manifest, s, e, reason, config) for s, e in targets.items()]
    if include_volumes:
        db_services = set(targets)
        for service, _key, volume, _target in named_volumes(config):
            if service not in db_services:
                results.append(backup_volume(project, volume, reason))
    if not results:
        raise ValueError("Nothing to back up: no supported database services found (use --volumes for named volumes)")
    return results


def list_backups(project):
    root = _project_dir(project) / "backups"
    items = []
    for meta in root.glob("*/meta.json") if root.exists() else []:
        try:
            items.append(json.loads(meta.read_text()))
        except (OSError, ValueError):
            continue
    return sorted(items, key=lambda m: m.get("created_at", 0))


def get_backup(project, backup_id):
    if not ID_RE.fullmatch(backup_id or ""):
        raise ValueError("Invalid backup ID")
    path = _project_dir(project) / "backups" / backup_id / "meta.json"
    if not path.exists():
        raise ValueError(f"Unknown backup {backup_id}; see `fereld host db-backups --project {project}`")
    meta = json.loads(path.read_text())
    if _sha256(meta["file"]) != meta["sha256"]:
        raise ValueError(f"Backup {backup_id} failed its checksum; the file was changed or corrupted")
    return meta


def latest_backup(project, service):
    for meta in reversed(list_backups(project)):
        if meta.get("service") == service and meta.get("engine") != "volume":
            return meta
    return None


def pre_deploy_snapshot(project, manifest):
    """Back up running databases before a deploy changes them. Returns metas."""
    try:
        config = compose_config(project, manifest)
    except (RuntimeError, ValueError, OSError):
        return []
    metas = []
    for service, engine in data_services(config).items():
        try:
            container_id(project, manifest, service)
        except RuntimeError:
            continue  # Not running yet (first deploy): nothing to protect.
        metas.append(backup_service(project, manifest, service, engine, "pre-deploy", config))
    return metas


# ----------------------------------------------------------- restore/drill

def _signing_key():
    root = Path(os.environ.get("FERELD_HOST_STATE_DIR", str(Path.home() / ".local/state/fereld/hosting"))).expanduser()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / "drill-signing.key"
    if not path.exists():
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(secrets.token_hex(32))
    key = path.read_text().strip().encode()
    return key, hashlib.sha256(key).hexdigest()[:16]


def _canonical(report):
    body = {k: v for k, v in report.items() if k != "signature"}
    return json.dumps(body, sort_keys=True, separators=(",", ":")).encode()


def sign_report(report):
    key, key_id = _signing_key()
    report["signature"] = {"alg": "HMAC-SHA256", "key_id": key_id,
                           "value": hmac.new(key, _canonical(report), hashlib.sha256).hexdigest()}
    return report


def verify_report(report):
    key, key_id = _signing_key()
    sig = report.get("signature") or {}
    if sig.get("key_id") != key_id:
        return False
    return hmac.compare_digest(sig.get("value", ""), hmac.new(key, _canonical(report), hashlib.sha256).hexdigest())


def compare_counts(expected, actual):
    checks = []
    for name in sorted(set(expected) | set(actual)):
        e, a = expected.get(name), actual.get(name)
        checks.append({"name": f"rows:{name}", "passed": e == a,
                       "detail": f"expected {e}, restored {a}"})
    return checks


def compare_checksums(expected, actual):
    checks = []
    for name in sorted(set(expected) | set(actual)):
        e, a = expected.get(name), actual.get(name)
        checks.append({"name": f"checksum:{name}", "passed": e == a,
                       "detail": f"expected {e}, restored {a}"})
    return checks


def restore_isolated(meta, *, keep=False):
    """Restore a backup into a throwaway container with no network. Returns (checks, seconds)."""
    engine = meta["engine"]
    if engine == "volume":
        return _restore_volume_isolated(meta)
    name = f"fereld-drill-{meta['id'][:12]}-{secrets.token_hex(3)}"
    env = []
    for k, v in _scratch_env(engine).items():
        env += ["-e", f"{k}={v}"]
    started = time.time()
    _run(["docker", "run", "-d", "--name", name, "--network", "none",
          "--label", "dev.fereld.drill=1", *env, meta["image"]])
    checks = []
    try:
        deadline = time.time() + 180
        while not _ready(engine, name):
            if time.time() > deadline:
                raise RuntimeError("Scratch database did not become ready within 180s")
            time.sleep(1)
        load(engine, name, meta["file"])
        restore_seconds = round(time.time() - started, 3)
        checks.append({"name": "restore", "passed": True, "detail": f"restored into isolated container {name} (no network)"})
        actual = row_counts(engine, name)
        expected = meta.get("row_counts") or {}
        checks += compare_counts(expected, actual)
        if meta.get("table_checksums"):
            actual_ck = table_checksums(engine, name)
            checks += compare_checksums(meta["table_checksums"], actual_ck)
        if not expected and not actual:
            checks.append({"name": "rows:none", "passed": True, "detail": "database has no user tables"})
    finally:
        if not keep:
            _run(["docker", "rm", "-f", "-v", name], check=False)
    return checks, restore_seconds


def _restore_volume_isolated(meta):
    name = f"fereld-drill-{meta['id'][:12]}-{secrets.token_hex(3)}"
    started = time.time()
    _run(["docker", "volume", "create", "--label", "dev.fereld.drill=1", name])
    try:
        _run(["docker", "run", "--rm", "-i", "--network", "none", "-v", f"{name}:/data", "alpine:3.20",
              "tar", "-C", "/data", "-xf", "-"], input_file=meta["file"])
        seconds = round(time.time() - started, 3)
        listing = _run(["docker", "run", "--rm", "--network", "none", "-v", f"{name}:/data:ro", "alpine:3.20",
                        "sh", "-c", "find /data -type f | wc -l"]).stdout.decode().strip()
        expected = _run(["tar", "-tf", meta["file"]]).stdout.decode().splitlines()
        files = len([e for e in expected if e and not e.endswith("/")])
        checks = [{"name": "restore", "passed": True, "detail": f"extracted into isolated volume {name}"},
                  {"name": "files", "passed": int(listing or 0) == files, "detail": f"expected {files}, restored {listing}"}]
    finally:
        _run(["docker", "volume", "rm", "-f", name], check=False)
    return checks, seconds


def drill(project, manifest, services=None, backup_id=None, record=True):
    """Back up (or reuse a backup), restore it in isolation, verify, time and sign."""
    started = time.time()
    if backup_id:
        metas = [get_backup(project, backup_id)]
    else:
        metas = backup_project(project, manifest, services=services)
    reports = []
    for meta in metas:
        t0 = time.time()
        checks = [{"name": "checksum", "passed": _sha256(meta["file"]) == meta["sha256"], "detail": meta["sha256"]}]
        try:
            more, restore_seconds = restore_isolated(meta)
            checks += more
        except Exception as exc:  # noqa: BLE001 - every failure must land in the report
            restore_seconds = round(time.time() - t0, 3)
            checks.append({"name": "restore", "passed": False, "detail": str(exc)[-800:]})
        finished = time.time()
        report = {
            "id": uuid.uuid4().hex,
            "project": project,
            "service": meta.get("service") or meta.get("volume"),
            "engine": meta["engine"],
            "backup_id": meta["id"],
            "backup_sha256": meta["sha256"],
            "backup_bytes": meta["size_bytes"],
            "started_at": started,
            "finished_at": finished,
            "backup_seconds": 0.0 if backup_id else meta.get("seconds", 0.0),
            "restore_seconds": restore_seconds,
            "total_seconds": round(finished - started, 3),
            "checks": checks,
            "passed": all(c["passed"] for c in checks),
            "host": os.uname().nodename if hasattr(os, "uname") else "",
        }
        sign_report(report)
        if record:
            directory = _project_dir(project) / "drills"
            directory.mkdir(exist_ok=True, mode=0o700)
            _write_json(directory / f"{report['id']}.json", report)
        reports.append(report)
    return reports


def restore_live(project, manifest, backup_id):
    """Restore a backup into the running service, after a safety backup."""
    meta = get_backup(project, backup_id)
    if meta["engine"] == "volume":
        raise ValueError("Live volume restore is not supported; stop the project and restore the volume by hand")
    if meta["project"] != project:
        raise ValueError("Backup belongs to a different project")
    safety = backup_service(project, manifest, meta["service"], meta["engine"], "pre-restore")
    cid = container_id(project, manifest, meta["service"])
    load(meta["engine"], cid, meta["file"], clean=True)
    actual = row_counts(meta["engine"], cid)
    checks = compare_counts(meta.get("row_counts") or {}, actual)
    if meta.get("table_checksums"):
        actual_ck = table_checksums(meta["engine"], cid)
        checks += compare_checksums(meta["table_checksums"], actual_ck)
    return {"restored": meta["id"], "safety_backup": safety["id"], "checks": checks,
            "passed": all(c["passed"] for c in checks)}


# -------------------------------------------------------------------- CLI

DB_RECOVERY_ACTIONS = ("db-backup", "db-backups", "db-restore", "drill")


def add_db_recovery_actions(sub):
    p = sub.add_parser("db-backup", help="Back up the project's databases (and optionally named volumes)")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--service", action="append", help="Database service to back up (repeatable; default: all)")
    p.add_argument("--volumes", action="store_true", help="Also archive named volumes of non-database services")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("db-backups", help="List backups of a hosted project")
    p.add_argument("--project", required=True)
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("db-restore", help="Restore a backup (isolated by default; --target live overwrites data)")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--backup", required=True)
    p.add_argument("--target", choices=("isolated", "live"), default="isolated")
    p.add_argument("--yes", action="store_true", help="Confirm a live restore (a safety backup is taken first)")
    p.add_argument("--json", action="store_true")
    p = sub.add_parser("drill", help="Back up, restore into an isolated container, verify, time and sign a report")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--service", action="append")
    p.add_argument("--backup", help="Drill an existing backup instead of taking a new one")
    p.add_argument("--json", action="store_true")


def _fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def _print_drill(report):
    status = "PASSED" if report["passed"] else "FAILED"
    print(f"Drill {status}: {report['service']} ({report['engine']}) backup {report['backup_id']}")
    print(f"  backup {report['backup_seconds']}s, restore {report['restore_seconds']}s, total {report['total_seconds']}s, "
          f"{_fmt_size(report['backup_bytes'])}")
    for c in report["checks"]:
        print(f"  [{'ok' if c['passed'] else 'FAIL'}] {c['name']}: {c['detail']}")
    print(f"  signed {report['signature']['alg']} key {report['signature']['key_id']}")


def run_db_recovery(args):
    try:
        action = args.host_action
        if action == "db-backup":
            metas = backup_project(args.project, args.file, args.service, args.volumes)
            if args.json:
                print(json.dumps(metas, indent=2))
            else:
                for m in metas:
                    print(f"Backed up {m.get('service') or m.get('volume')} ({m['engine']}): {m['id']} "
                          f"{_fmt_size(m['size_bytes'])} in {m['seconds']}s -> {m['file']}")
                print("Backups are on this host only. Copy them off-host for disaster recovery.")
            return 0
        if action == "db-backups":
            items = list_backups(args.project)
            if args.json:
                print(json.dumps(items, indent=2))
            else:
                for m in items:
                    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(m["created_at"]))
                    print(f"{m['id']}  {when}  {m.get('service') or m.get('volume')}  {m['engine']}  "
                          f"{_fmt_size(m['size_bytes'])}  {m['reason']}")
                if not items:
                    print("No backups yet.")
            return 0
        if action == "db-restore":
            if args.target == "live":
                if not args.yes:
                    raise ValueError("Live restore overwrites the running database; re-run with --yes (a safety backup is taken first)")
                result = restore_live(args.project, args.file, args.backup)
                print(json.dumps(result, indent=2) if args.json else
                      f"Restored {result['restored']} into the live service; safety backup {result['safety_backup']}; "
                      f"verification {'passed' if result['passed'] else 'FAILED'}")
                return 0 if result["passed"] else 1
            reports = drill(args.project, args.file, backup_id=args.backup)
        else:
            reports = drill(args.project, args.file, services=args.service, backup_id=args.backup)
        if args.json:
            print(json.dumps(reports if len(reports) != 1 else reports[0], indent=2))
        else:
            for r in reports:
                _print_drill(r)
        return 0 if all(r["passed"] for r in reports) else 1
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"Fereld recovery failed: {exc}", file=sys.stderr)
        return 1
