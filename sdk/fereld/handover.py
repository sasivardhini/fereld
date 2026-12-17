"""Handover tooling for `fereld host`: preflight, acceptance verification and runbook.

Operator-side only. Runs on the host that owns the Docker daemon, with the
same trust assumptions as hosting.py: Docker access is privileged and the
Compose manifest is trusted. Standard library and the docker CLI only.
"""
import json
import os
from pathlib import Path
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

from . import releases

HANDOVER_ACTIONS = ("preflight", "verify", "runbook")
PROJECT_RE = r"[a-z0-9][a-z0-9_-]{0,62}"
PASS, WARN, FAIL = "PASS", "WARN", "FAIL"
LOOPBACK_HOSTS = ("localhost", "::1", "ip6-localhost")
MAX_BODY = 1024 * 1024


# --------------------------------------------------------------------------- helpers

def _check(name, status, detail=""):
    return {"name": name, "status": status, "detail": detail}


def _run(args, timeout=60):
    """Run a command and never raise for a missing binary, failure or timeout."""
    try:
        return subprocess.run(args, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(args, 127, "", str(exc))
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess(args, 124, "", f"timed out after {timeout}s")


def validate_project(project):
    if not re.fullmatch(PROJECT_RE, project or ""):
        raise ValueError("Project must contain 1-63 lowercase letters, digits, underscores or hyphens and begin with a letter or digit")
    return project


def base_command(project, manifest):
    validate_project(project)
    path = Path(manifest).expanduser().resolve(strict=True)
    if not path.is_file():
        raise ValueError("Compose manifest must be a regular file")
    return ["docker", "compose", "--project-name", project, "--project-directory", str(path.parent), "--file", str(path)]


def parse_json_records(text):
    """Parse docker output that is either a JSON array or newline-delimited JSON objects."""
    text = (text or "").strip()
    if not text:
        return []
    if text.startswith("["):
        data = json.loads(text)
        return [item for item in data if isinstance(item, dict)]
    return [json.loads(line) for line in text.splitlines() if line.strip()]


def compose_major_version(text):
    match = re.search(r"v?(\d+)\.(\d+)", text or "")
    return int(match.group(1)) if match else None


def gpu_requested(config):
    for service in (config.get("services") or {}).values():
        devices = (((service.get("deploy") or {}).get("resources") or {}).get("reservations") or {}).get("devices") or []
        for device in devices:
            caps = [c for group in (device.get("capabilities") or []) for c in (group if isinstance(group, list) else [group])]
            if "gpu" in caps or device.get("driver") == "nvidia":
                return True
        if service.get("runtime") == "nvidia" or service.get("gpus"):
            return True
    return False


def services_without_restart(config):
    return sorted(name for name, svc in (config.get("services") or {}).items() if not svc.get("restart"))


def looks_like_postgres(image):
    if not image:
        return False
    name = image.split("@", 1)[0].rsplit("/", 1)[-1].split(":", 1)[0].lower()
    return "postgres" in name or name in ("postgis", "pgvector", "timescaledb", "timescaledb-ha")


def postgres_services(config):
    return sorted(name for name, svc in (config.get("services") or {}).items() if looks_like_postgres(svc.get("image")))


def runtimes_include_nvidia(text):
    try:
        runtimes = json.loads(text or "{}")
    except ValueError:
        return "nvidia" in (text or "")
    return any("nvidia" in key for key in runtimes)


def encoding_check(service, result):
    name = f"postgres encoding ({service})"
    if result.returncode != 0:
        return _check(name, WARN, f"could not query server_encoding: {(result.stderr or '').strip()[:200]}")
    lines = (result.stdout or "").strip().splitlines()
    encoding = lines[-1].strip() if lines else ""
    if encoding.upper() == "SQL_ASCII":
        return _check(name, FAIL, "server_encoding is SQL_ASCII; non-ASCII text is stored unvalidated. Recreate the database with UTF8 "
                                  "(e.g. POSTGRES_INITDB_ARGS='--encoding=UTF8') and restore data before go-live")
    if not encoding:
        return _check(name, WARN, "empty server_encoding response")
    return _check(name, PASS, f"server_encoding={encoding}")


def is_loopback_url(url):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    return host in LOOPBACK_HOSTS or host.startswith("127.")


def loopback_check(url, system):
    if not is_loopback_url(url):
        return None
    if system == "Linux":
        advice = ("containers cannot reach the host loopback. Point the app at http://host.docker.internal:<port> and add "
                  "extra_hosts: ['host.docker.internal:host-gateway'] (fereld host deploy adds this), and make the model "
                  "server listen on an address the Docker bridge can reach")
    else:
        advice = ("inside a container 127.0.0.1/localhost is the container itself. Configure the app with "
                  "http://host.docker.internal:<port> (Docker Desktop resolves it by default)")
    return _check("model url reachable from containers", WARN, f"{url} is a loopback address; {advice}")


def model_names(payload):
    """Model identifiers from an Ollama /api/tags or OpenAI-compatible /v1/models payload."""
    names = []
    for item in (payload.get("models") or []) if isinstance(payload, dict) else []:
        names.extend(v for v in (item.get("name"), item.get("model")) if v)
    for item in (payload.get("data") or []) if isinstance(payload, dict) else []:
        if item.get("id"):
            names.append(item["id"])
    return sorted(set(names))


def model_listed(names, model):
    if model in names:
        return True
    return ":" not in model and any(n == model + ":latest" for n in names)


def _fetch_json(url, timeout):
    request = urllib.request.Request(url, headers={"Accept": "application/json"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read(MAX_BODY).decode("utf-8", "replace"))


def model_endpoint_checks(url, model, system, timeout=10, fetch=None):
    fetch = fetch or _fetch_json
    checks = []
    warning = loopback_check(url, system)
    if warning:
        checks.append(warning)
    root = url.rstrip("/")
    errors = []
    for path, kind in (("/api/tags", "Ollama"), ("/v1/models", "OpenAI-compatible")):
        try:
            payload = fetch(root + path, timeout)
        except (OSError, ValueError, urllib.error.URLError) as exc:
            errors.append(f"{path}: {exc}")
            continue
        names = model_names(payload)
        if not isinstance(payload, dict) or ("models" not in payload and "data" not in payload):
            errors.append(f"{path}: response is not a model list")
            continue
        checks.append(_check("model endpoint", PASS, f"{kind} API at {root} lists {len(names)} model(s)"))
        if model:
            if model_listed(names, model):
                checks.append(_check("model available", PASS, f"{model} is listed"))
            else:
                checks.append(_check("model available", FAIL, f"{model} not listed; available: {', '.join(names[:20]) or 'none'}"))
        return checks
    checks.append(_check("model endpoint", FAIL, f"{root} unreachable or not a model API ({'; '.join(errors)[:400]})"))
    return checks


def service_state_checks(ps_rows, expected):
    checks = []
    by_service = {}
    for row in ps_rows:
        by_service.setdefault(row.get("Service"), []).append(row)
    for service in sorted(set(expected) | {s for s in by_service if s}):
        rows = by_service.get(service)
        name = f"service {service}"
        if not rows:
            checks.append(_check(name, FAIL, "no container found; is the project deployed?"))
            continue
        for row in rows:
            state, health = (row.get("State") or "").lower(), (row.get("Health") or "").lower()
            label = row.get("Name") or service
            if state == "running" and health in ("", "healthy"):
                checks.append(_check(name, PASS, f"{label} running" + (" and healthy" if health else " (no healthcheck)")))
            elif state == "exited" and row.get("ExitCode") == 0:
                checks.append(_check(name, WARN, f"{label} exited 0 (one-shot job?)"))
            else:
                checks.append(_check(name, FAIL, f"{label} state={state or 'unknown'} health={health or 'n/a'} {row.get('Status', '')}".strip()))
    return checks


def exit_code(checks):
    return 1 if any(c["status"] == FAIL for c in checks) else 0


def format_checks(checks):
    return "\n".join(f"{c['status']:<4}  {c['name']}" + (f": {c['detail']}" if c["detail"] else "") for c in checks)


def _emit(report, as_json):
    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print(format_checks(report["checks"]))
        print("RESULT: " + ("PASS" if report["passed"] else "FAIL"))


def _compose_json(base, *args, timeout=60):
    result = _run(base + list(args), timeout=timeout)
    if result.returncode != 0:
        return None, (result.stderr or result.stdout or "").strip()
    try:
        return parse_json_records(result.stdout) if args[0] in ("ps", "images") else json.loads(result.stdout or "{}"), ""
    except ValueError as exc:
        return None, f"invalid JSON from docker compose {args[0]}: {exc}"


def _write_private_json(directory, name, data):
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    fd, tmp = tempfile.mkstemp(dir=directory, prefix=".tmp-")
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, indent=2)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, directory / name)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return directory / name


def _load_json(path):
    try:
        return json.loads(Path(path).read_text())
    except (OSError, ValueError):
        return None


def state_dir(project):
    return releases._project_dir(validate_project(project))


# --------------------------------------------------------------------------- preflight

def _docker_checks(base, min_free_gb, system):
    checks = []
    info = _run(["docker", "info", "--format", "{{.ServerVersion}}"], timeout=30)
    if info.returncode != 0:
        checks.append(_check("docker daemon", FAIL, (info.stderr or "docker info failed").strip()[:300]))
        return checks, None
    checks.append(_check("docker daemon", PASS, f"server {info.stdout.strip()}"))
    version = _run(["docker", "compose", "version", "--short"], timeout=30)
    major = compose_major_version(version.stdout) if version.returncode == 0 else None
    if major is None:
        checks.append(_check("docker compose", FAIL, "docker compose plugin not found; install Compose v2"))
    elif major < 2:
        checks.append(_check("docker compose", FAIL, f"version {version.stdout.strip()} is v1; Compose v2+ is required"))
    else:
        checks.append(_check("docker compose", PASS, f"version {version.stdout.strip()}"))
    valid = _run(base + ["config", "--quiet"], timeout=60)
    if valid.returncode != 0:
        checks.append(_check("compose file", FAIL, (valid.stderr or valid.stdout).strip()[:500]))
        config = None
    else:
        checks.append(_check("compose file", PASS, "docker compose config validates"))
        config, err = _compose_json(base, "config", "--format", "json")
        if config is None:
            checks.append(_check("compose config json", WARN, err[:300]))
    checks.append(_disk_check(min_free_gb))
    return checks, config


def _disk_check(min_free_gb):
    root = _run(["docker", "info", "--format", "{{.DockerRootDir}}"], timeout=30).stdout.strip()
    note = ""
    if not root or not os.path.isdir(root):
        note = f" (Docker root {root or 'unknown'} is not on this filesystem, e.g. a Docker Desktop VM; measured / instead)"
        root = "/"
    free_gb = shutil.disk_usage(root).free / 1024 ** 3
    status = PASS if free_gb >= min_free_gb else FAIL
    return _check("free disk", status, f"{free_gb:.1f} GiB free on {root}, need >= {min_free_gb} GiB{note}")


def _gpu_checks(config, system):
    requested = gpu_requested(config or {})
    has_smi = shutil.which("nvidia-smi") is not None
    if system != "Linux":
        if requested:
            return [_check("nvidia container toolkit", FAIL, f"compose requests GPUs but NVIDIA GPU passthrough needs a Linux host; this is {system}")]
        return []
    if not (requested or has_smi):
        return []
    runtimes = _run(["docker", "info", "--format", "{{json .Runtimes}}"], timeout=30).stdout
    if runtimes_include_nvidia(runtimes) or shutil.which("nvidia-ctk"):
        return [_check("nvidia container toolkit", PASS, "nvidia runtime or nvidia-ctk present")]
    status = FAIL if requested else WARN
    return [_check("nvidia container toolkit", status, "NVIDIA GPU detected/requested but the NVIDIA Container Toolkit is missing; "
                                                       "install it and run 'nvidia-ctk runtime configure --runtime=docker'")]


def _postgres_checks(base, config):
    services = postgres_services(config or {})
    if not services:
        return []
    rows, _ = _compose_json(base, "ps", "--format", "json")
    running = {r.get("Service") for r in rows or [] if (r.get("State") or "").lower() == "running"}
    checks = []
    script = 'psql -U "${POSTGRES_USER:-postgres}" -d "${POSTGRES_DB:-${POSTGRES_USER:-postgres}}" -tAc "SHOW server_encoding"'
    for service in services:
        if service not in running:
            checks.append(_check(f"postgres encoding ({service})", WARN, "not running; rerun preflight after deploy to check server_encoding"))
            continue
        checks.append(encoding_check(service, _run(base + ["exec", "-T", service, "sh", "-c", script], timeout=60)))
    return checks


def _host_checks(config, system):
    checks = []
    machine = platform.machine()
    if system in ("Linux", "Darwin"):
        checks.append(_check("os/arch", PASS, f"{system} {machine}"))
    else:
        checks.append(_check("os/arch", WARN, f"{system} {machine}: fereld host is supported on Linux and macOS"))
    missing = services_without_restart(config or {})
    if missing:
        checks.append(_check("restart policy", WARN, f"no restart policy on: {', '.join(missing)} (fereld host deploy adds unless-stopped)"))
    elif config:
        checks.append(_check("restart policy", PASS, "every service has a restart policy"))
    if system == "Linux":
        enabled = _run(["systemctl", "is-enabled", "docker"], timeout=15)
        state = (enabled.stdout or "").strip() or "unknown"
        if state == "enabled":
            checks.append(_check("docker starts on boot", PASS, "systemctl is-enabled docker: enabled"))
        else:
            checks.append(_check("docker starts on boot", WARN, f"systemctl is-enabled docker: {state}; run 'sudo systemctl enable docker'"))
    return checks


def preflight(project, manifest, model_url=None, model=None, min_free_gb=20.0, system=None):
    system = system or platform.system()
    base = base_command(project, manifest)
    checks, config = _docker_checks(base, min_free_gb, system)
    checks += _host_checks(config, system)
    checks += _gpu_checks(config, system)
    if config is not None:
        checks += _postgres_checks(base, config)
    if model_url:
        checks += model_endpoint_checks(model_url, model, system)
    return {"action": "preflight", "project": project, "file": str(Path(manifest).resolve()), "checks": checks,
            "passed": exit_code(checks) == 0}


# --------------------------------------------------------------------------- verify

def http_check(url, method="GET", data=None, expect_status=200, expect_text=None, timeout=30, opener=None):
    opener = opener or urllib.request.urlopen
    body = headers = None
    if data is not None:
        json.loads(data)  # reject malformed --data before sending
        body, headers = data.encode(), {"Content-Type": "application/json"}
    request = urllib.request.Request(url, data=body, method=method, headers=headers or {})
    started = time.monotonic()
    try:
        with opener(request, timeout=timeout) as response:
            status, text = response.status, response.read(MAX_BODY).decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status, text = exc.code, exc.read(MAX_BODY).decode("utf-8", "replace") if exc.fp else ""
    except (OSError, urllib.error.URLError) as exc:
        return [_check("app request", FAIL, f"{method} {url} failed: {exc}")]
    elapsed = time.monotonic() - started
    checks = [_check("app request", PASS if status == expect_status else FAIL,
                     f"{method} {url} -> {status} (expected {expect_status}) in {elapsed:.2f}s")]
    if expect_text is not None:
        found = expect_text in text
        checks.append(_check("app response text", PASS if found else FAIL,
                             f"{'found' if found else 'missing'} {expect_text!r} in {len(text)} byte response"))
    return checks


def image_digests(ps_rows, image_inspect):
    """Map service -> image reference, image ID and repo digests from compose ps and docker image inspect."""
    by_id = {img.get("Id"): img for img in image_inspect}
    by_ref = {}
    for img in image_inspect:
        for tag in img.get("RepoTags") or []:
            by_ref[tag] = img
    result = {}
    for row in ps_rows:
        ref = row.get("Image") or ""
        img = by_id.get(ref) or by_ref.get(ref) or by_ref.get(ref + ":latest") or {}
        result[row.get("Service")] = {"image": ref, "image_id": img.get("Id"), "repo_digests": img.get("RepoDigests") or []}
    return result


def _collect_images(ps_rows):
    refs = sorted({r.get("Image") for r in ps_rows if r.get("Image")})
    if not refs:
        return {}
    result = _run(["docker", "image", "inspect"] + refs, timeout=60)
    try:
        inspect = json.loads(result.stdout or "[]")
    except ValueError:
        inspect = []
    return image_digests(ps_rows, inspect)


def current_release(directory):
    history = _load_json(directory / "history.json") or {}
    current = history.get("current")
    return {"id": current.get("id"), "commit": current.get("commit"), "manifest": current.get("manifest")} if current else None


def verify(project, manifest, url, method="GET", data=None, expect_status=200, expect_text=None, model_url=None, model=None,
           timeout=30, system=None, directory=None):
    system = system or platform.system()
    base = base_command(project, manifest)
    checks = http_check(url, method, data, expect_status, expect_text, timeout)
    config, err = _compose_json(base, "config", "--format", "json")
    rows, ps_err = _compose_json(base, "ps", "--all", "--format", "json")
    if rows is None:
        checks.append(_check("services", FAIL, f"docker compose ps failed: {ps_err[:300]}"))
        rows = []
    else:
        checks += service_state_checks(rows, (config or {}).get("services", {}).keys())
    if model_url:
        checks += model_endpoint_checks(model_url, model, system, timeout=timeout)
    directory = directory or state_dir(project)
    now = time.time()
    record = {
        "id": time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(now)) + "-" + uuid.uuid4().hex[:8],
        "action": "verify", "project": project, "file": str(Path(manifest).resolve()), "url": url, "method": method,
        "timestamp": now, "release": current_release(directory), "images": _collect_images(rows), "checks": checks,
        "passed": exit_code(checks) == 0,
    }
    record["record_path"] = str(_write_private_json(directory / "verifications", record["id"] + ".json", record))
    return record


# --------------------------------------------------------------------------- runbook

def _records(directory, pattern, key):
    items = [r for r in (_load_json(p) for p in sorted(directory.glob(pattern))) if isinstance(r, dict)]
    return sorted(items, key=lambda r: r.get(key) or 0, reverse=True)


def gather_runbook_state(project, manifest, directory=None):
    base = base_command(project, manifest)
    directory = directory or state_dir(project)
    config, _ = _compose_json(base, "config", "--format", "json")
    rows, _ = _compose_json(base, "ps", "--all", "--format", "json")
    rows = rows or []
    volumes = {}
    for key, spec in ((config or {}).get("volumes") or {}).items():
        name = (spec or {}).get("name") or f"{project}_{key}"
        inspect = _run(["docker", "volume", "inspect", name], timeout=30)
        try:
            mount = (json.loads(inspect.stdout or "[]") or [{}])[0].get("Mountpoint")
        except (ValueError, AttributeError, IndexError):
            mount = None
        volumes[key] = {"name": name, "mountpoint": mount, "external": bool((spec or {}).get("external"))}
    return {
        "project": project, "file": str(Path(manifest).resolve()), "state_dir": str(directory), "generated_at": time.time(),
        "host": f"{platform.node()} ({platform.system()} {platform.machine()})",
        "config": config or {}, "ps": rows, "images": _collect_images(rows), "volumes": volumes,
        "history": _load_json(directory / "history.json") or {"current": None, "operations": []},
        "backups": _records(directory, "backups/*/meta.json", "created_at"),
        "drills": _records(directory, "drills/*.json", "finished_at"),
        "verifications": _records(directory, "verifications/*.json", "timestamp"),
    }


def _ts(value):
    try:
        return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(float(value)))
    except (TypeError, ValueError):
        return "unknown"


def _cell(value):
    return str(value if value not in (None, "") else "-").replace("|", "\\|").replace("\n", " ")


def _table(headers, rows):
    lines = ["| " + " | ".join(headers) + " |", "|" + "---|" * len(headers)]
    lines += ["| " + " | ".join(_cell(v) for v in row) + " |" for row in rows]
    return lines


def _size(num):
    num = float(num or 0)
    for unit in ("B", "KiB", "MiB", "GiB"):
        if num < 1024:
            return f"{num:.0f} {unit}" if unit == "B" else f"{num:.1f} {unit}"
        num /= 1024
    return f"{num:.1f} TiB"


def previous_release(history):
    current = (history.get("current") or {}).get("id")
    succeeded = [op["release"] for op in history.get("operations", []) if op.get("status") == "succeeded" and op.get("release")]
    return next((r for r in reversed(succeeded) if r.get("id") != current), None)


def _ports(rows):
    out = {}
    for row in rows:
        pubs = [f"{p.get('URL') or '0.0.0.0'}:{p.get('PublishedPort')}->{p.get('TargetPort')}/{p.get('Protocol', 'tcp')}"
                for p in row.get("Publishers") or [] if p.get("PublishedPort")]
        out.setdefault(row.get("Service"), []).extend(pubs)
    return out


def _services_section(state):
    services = (state["config"].get("services") or {})
    states = {r.get("Service"): r for r in state["ps"]}
    ports = _ports(state["ps"])
    rows = []
    for name in sorted(set(services) | set(states)):
        svc, ps, img = services.get(name, {}), states.get(name, {}), state["images"].get(name, {})
        digest = ", ".join(img.get("repo_digests") or []) or img.get("image_id")
        rows.append([name, svc.get("image") or ps.get("Image") or "(built locally)", digest,
                     ", ".join(ports.get(name) or []) or "none", svc.get("restart") or "none (deploy adds unless-stopped)",
                     f"{ps.get('State', 'not created')} {ps.get('Health') or ''}".strip()])
    return ["## Services", ""] + _table(["Service", "Image", "Digest / image ID", "Published ports", "Restart policy", "State"], rows)


def _volumes_section(state):
    rows = [[k, v["name"], v["mountpoint"] or "(not created yet)", "yes" if v["external"] else "no"] for k, v in sorted(state["volumes"].items())]
    lines = ["## Data volumes", "", "Named volumes hold persistent data. `fereld host remove` and rollbacks never delete them.", ""]
    return lines + (_table(["Volume", "Docker name", "Mountpoint on host", "External"], rows) if rows else ["No named volumes declared."])


def _release_section(state):
    history = state["history"]
    current = history.get("current")
    lines = ["## Releases", ""]
    if current:
        lines.append(f"Current release: `{current.get('id')}` (commit `{current.get('commit')}`, manifest `{current.get('manifest')}`)")
    else:
        lines.append("No Git release recorded (deployed with `fereld host deploy`, or not yet deployed).")
    ops = history.get("operations", [])[-10:]
    if ops:
        lines += ["", "Recent release operations (newest last):", ""]
        lines += _table(["When", "Kind", "Status", "Release", "Commit"], [
            [_ts(op.get("timestamp")), op.get("kind"), op.get("status"), (op.get("release") or {}).get("id"),
             ((op.get("release") or {}).get("commit") or "")[:12]] for op in ops])
    return lines


def _application_section(state):
    from .dbrecovery import verify_report
    lines = ["## Application recovery", ""]
    records = state["history"].get("application_backups", [])
    if not records:
        return lines + ["No application recovery record. Database checks alone do not verify the application."]
    record = records[-1]
    if not verify_report(record):
        return lines + ["**Unverified application record.** Check for interruption, missing key or edits before use."]
    action = {"rehearse": "rehearsal", "backup": "backup"}[record["action"]]
    lines.append(f"Latest {action} at {_ts(record['started_at'])} — **{record['status']}** (local HMAC verified).")
    if record["status"] != "succeeded":
        return lines + ["Investigate the failure before handover. No recovery pass for this attempt."]
    lines += [f"- Release `{record['release']}`, captured {_ts(record['captured_at'])}",
              f"- Backup manifest SHA-256 `{record['metadata_sha256']}`"]
    if record["release"] != (state["history"].get("current") or {}).get("id"):
        lines.append("**This backup covers a different release than the current deployment.**")
    if "drill" in record:
        drill = record["drill"]
        lines += [f"- Application check passed in `{drill['verification_service']}` on `{drill['project']}`.",
                  f"- Restore {drill['duration_seconds']}s. Retrieval through cleanup {record['retrieval_through_cleanup_seconds']}s.",
                  f"- Verification argv SHA-256 `{record['verification_sha256']}`"]
    else:
        lines.append("No application rehearsal recorded for this backup.")
    storage = ["--snapshot", record["snapshot"]] if "snapshot" in record else ["--backup-dir", record["backup_dir"]]
    lines += ["", "On a replacement host, supply the original environment, storage access and approved verification command.",
              "Use a fresh project name. This does not switch live traffic.", "", "~~~sh",
              'fereld host restore --project "${NEW_PROJECT:?}" ' + shlex.join(storage) +
              ' --verify-service "${CHECK_SERVICE:?}" --verify-argv "${CHECK_ARGV:?}"', "~~~"]
    return lines


def _backups_section(state):
    lines = ["## Database backups", ""]
    if not state["backups"]:
        return lines + ["**No backups recorded.** Run a backup and a restore drill before handover."]
    lines += _table(["Backup ID", "Created", "Service", "Engine", "Size", "Reason", "File", "SHA-256"], [
        [b.get("id"), _ts(b.get("created_at")), b.get("service"), b.get("engine"), _size(b.get("size_bytes")),
         b.get("reason"), b.get("file"), (b.get("sha256") or "")[:16]] for b in state["backups"][:10]])
    age_hours = (state["generated_at"] - float(state["backups"][0].get("created_at") or 0)) / 3600
    lines += ["", f"Latest backup is {age_hours:.1f} hours old."]
    return lines


def _drill_section(state):
    lines = ["## Latest database restore drill", ""]
    if not state["drills"]:
        return lines + ["**No restore drill recorded.** A backup that has never been restored is not a proven backup."]
    d = state["drills"][0]
    try:
        from .dbrecovery import verify_report
        sig_state = "verified on this host" if verify_report(dict(d)) else "**DOES NOT VERIFY: report edited or signed elsewhere**"
    except (OSError, ValueError):
        sig_state = "could not be checked"
    lines += [f"- Result: **{'PASSED' if d.get('passed') else 'FAILED'}** ({d.get('id')})",
              f"- Finished: {_ts(d.get('finished_at'))}; service `{d.get('service')}`; backup `{d.get('backup_id')}`",
              f"- Timing: backup {d.get('backup_seconds', '?')}s, restore {d.get('restore_seconds', '?')}s, total {d.get('total_seconds', '?')}s",
              f"- Signature: {(d.get('signature') or {}).get('alg', 'none')} key `{(d.get('signature') or {}).get('key_id', '-')}` "
              f"({sig_state})", ""]
    lines += _table(["Check", "Passed", "Detail"], [[c.get("name"), "yes" if c.get("passed") else "NO", c.get("detail")] for c in d.get("checks") or []])
    return lines


def _verification_section(state):
    lines = ["## Latest acceptance verification", ""]
    if not state["verifications"]:
        return lines + ["**No verification recorded.** Run `fereld host verify` against a real request path."]
    v = state["verifications"][0]
    lines += [f"- Result: **{'PASSED' if v.get('passed') else 'FAILED'}** ({v.get('id')}) at {_ts(v.get('timestamp'))}",
              f"- Request: `{v.get('method')} {v.get('url')}`; release `{(v.get('release') or {}).get('commit') or 'n/a'}`", ""]
    return lines + _table(["Status", "Check", "Detail"], [[c.get("status"), c.get("name"), c.get("detail")] for c in v.get("checks") or []])


def _commands_section(state):
    p, f = shlex.quote(state["project"]), shlex.quote(state["file"])
    common = f"--project {p} --file {f}"
    prev = previous_release(state["history"])
    current = state["history"].get("current")
    latest_backup = state["backups"][0]["id"] if state["backups"] else "BACKUP_ID"
    rollback = (f"fereld host rollback --project {p} --release {prev['id']} --yes   # commit {prev.get('commit', '')[:12]}"
                if prev else "# No previous successful release recorded; see `fereld host history`.")
    deploy = f"fereld host deploy {common}"
    if current:
        deploy += f"\n# Git release flow used for this project:\nfereld host git-deploy --project {p} --repo /path/to/reviewed/checkout --ref <commit> --file {shlex.quote(current.get('manifest') or 'compose.yaml')}"
    blocks = [
        ("Status", f"fereld host status {common}\nfereld host verify {common} --url <APP_URL>"),
        ("Logs", f"fereld host logs {common} --tail 200\nfereld host logs {common} --follow"),
        ("Deploy", deploy),
        ("Roll back to the previous release (code/config only, not data)", f"fereld host history --project {p}\n{rollback}"),
        ("Backup", f"fereld host db-backup {common}\nfereld host db-backups --project {p}"),
        ("Isolated restore drill (does not touch live data)", f"fereld host drill {common}"),
        ("Restore database into an isolated target", f"fereld host db-restore {common} --backup {latest_backup} --yes"),
        ("Pre-change checks", f"fereld host preflight {common}"),
    ]
    lines = ["## Operating commands", ""]
    for title, body in blocks:
        lines += [f"### {title}", "", "```sh", body, "```", ""]
    return lines


def render_runbook(state):
    p = state["project"]
    lines = [f"# Handover runbook: {p}", "",
             f"Generated {_ts(state['generated_at'])} on {state['host']} by `fereld host runbook` from live Docker state. "
             "Regenerate after every deploy, backup or drill; this file is a snapshot.", "",
             f"- Compose file: `{state['file']}`", f"- Compose project: `{p}`", f"- Fereld state directory: `{state['state_dir']}`", ""]
    lines += _services_section(state) + [""] + _volumes_section(state) + [""] + _release_section(state) + [""]
    lines += _application_section(state) + [""]
    lines += _backups_section(state) + [""] + _drill_section(state) + [""] + _verification_section(state) + [""]
    lines += _commands_section(state)
    lines += ["## Where things live", "",
              f"- Release history and retained release checkouts: `{state['state_dir']}/history.json`, `{state['state_dir']}/releases/`",
              f"- Backups: `{state['state_dir']}/backups/<backup_id>/` (dump file plus meta.json with SHA-256)",
              f"- Restore drill reports: `{state['state_dir']}/drills/`",
              f"- Acceptance verifications: `{state['state_dir']}/verifications/`",
              "- Live data: the Docker named volumes listed above (and any bind mounts declared in the Compose file)", "",
              "## Who owns what", ""]
    lines += ["| Area | Owner (name, contact) | Backup owner / escalation |", "|---|---|---|"]
    lines += [f"| {area} |  |  |" for area in ("Host OS, patching, disk", "Docker Engine and Compose", "Application releases", "Database and backups",
                                    "Off-host db-backup copies", "Model server / GPU", "TLS, DNS, reverse proxy", "Monitoring and alerting")]
    lines += ["", "## Known limits", "",
              "- Rollback reapplies the previous release's source and Compose configuration. It does **not** revert database or volume "
              "data; schema migrations are not reversed. Reverting data requires restoring a backup.",
              "- Database-only backups are written to this host's disk. A disk or host loss destroys them together with the data. Copy them off-host "
              "(object storage, another machine) on a schedule and test restoring from that copy.",
              "- A restore drill proves a backup restored into an isolated copy at that moment; it does not prove future backups.",
              "- Mutable image tags can change between deploys. Pin digests (shown above) for reproducible rollbacks.",
              "- Single host: no automatic failover, no zero-downtime deploys, no multi-operator coordination.",
              "- Secrets and environment files outside the Compose file are not captured by releases or this runbook.", ""]
    return "\n".join(lines)


def write_runbook(project, manifest, output=None):
    state = gather_runbook_state(project, manifest)
    path = Path(output).expanduser().resolve() if output else Path(state["state_dir"]) / "RUNBOOK.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_runbook(state))
    return path


# --------------------------------------------------------------------------- CLI

def add_handover_actions(host_subparsers):
    p = host_subparsers.add_parser("preflight", help="Check this host is ready to run the Compose project")
    p.add_argument("--project", required=True)
    p.add_argument("--file", required=True)
    p.add_argument("--model-url", help="Ollama or OpenAI-compatible base URL to probe")
    p.add_argument("--model", help="Model name that must be listed by --model-url")
    p.add_argument("--min-free-gb", type=float, default=20.0)
    p.add_argument("--json", action="store_true")
    v = host_subparsers.add_parser("verify", help="Acceptance check: a real request flows through the deployed stack")
    v.add_argument("--project", required=True)
    v.add_argument("--file", required=True)
    v.add_argument("--url", required=True, help="Application URL to request")
    v.add_argument("--method", choices=("GET", "POST"), default="GET")
    v.add_argument("--data", help="JSON request body (POST)")
    v.add_argument("--expect-status", type=int, default=200)
    v.add_argument("--expect-text")
    v.add_argument("--model-url")
    v.add_argument("--model")
    v.add_argument("--timeout", type=int, default=30)
    v.add_argument("--json", action="store_true")
    r = host_subparsers.add_parser("runbook", help="Generate a Markdown handover runbook from live state")
    r.add_argument("--project", required=True)
    r.add_argument("--file", required=True)
    r.add_argument("--output", help="Output path (default <state dir>/RUNBOOK.md)")
    return host_subparsers


def run_handover(args):
    try:
        if args.host_action == "preflight":
            report = preflight(args.project, args.file, args.model_url, args.model, args.min_free_gb)
            _emit(report, args.json)
            return 0 if report["passed"] else 1
        if args.host_action == "verify":
            record = verify(args.project, args.file, args.url, args.method, args.data, args.expect_status, args.expect_text,
                            args.model_url, args.model, args.timeout)
            _emit(record, args.json)
            if not args.json:
                print(f"Recorded {record['record_path']}")
            return 0 if record["passed"] else 1
        if args.host_action == "runbook":
            print(write_runbook(args.project, args.file, args.output))
            return 0
        raise ValueError(f"Unknown handover action {args.host_action}")
    except (OSError, ValueError, subprocess.CalledProcessError) as exc:
        print(f"Fereld handover failed: {exc}", file=sys.stderr)
        return 1
