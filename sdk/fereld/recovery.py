"""Back up and verify recovery of a trusted, Git-backed Compose application."""

from contextlib import ExitStack
from copy import copy
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid

from .dbrecovery import sign_report
from .hosting import compose_action, compose_prefix, hardening_override
from .releases import _locked, _manifest, _project_dir, _read, _save, release_manifest

_METADATA = "backup.json"
_SOURCE = "release.tar"
_DATABASE = "postgres.dump"
_PG_ENV = 'export PGPASSWORD="${POSTGRES_PASSWORD:-}"; user="${POSTGRES_USER:-postgres}"; db="${POSTGRES_DB:-$user}"; '
_TIMEOUT = 3600


def _run(command, **options):
    options.setdefault("stdout", sys.stderr)
    return subprocess.run(command, check=True, timeout=_TIMEOUT, **options)


def _output(command):
    return _run(command, stdout=subprocess.PIPE, text=True).stdout.strip()


def _digest(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _read_archive(path, *, extract_to=None):
    # Archives contain only ordinary files and directories. In particular a
    # symlink must never redirect a later member outside the destination.
    try:
        with tarfile.open(path, "r:") as archive:
            for entry in archive:
                name = Path(entry.name)
                if name.is_absolute() or ".." in name.parts or not (entry.isfile() or entry.isdir()):
                    raise ValueError(f"Unsupported archive member: {entry.name!r}")
                if extract_to is not None:
                    archive.extract(entry, extract_to, set_attrs=False)
                    if entry.isfile():
                        (extract_to / name).chmod(0o700 if entry.mode & 0o111 else 0o600)
    except tarfile.TarError as exc:
        raise ValueError(f"Cannot read backup archive {path.name}: {exc}") from exc


def _plan(config, project, database):
    services = config["services"]
    if database not in services or set(services) == {database}:
        raise ValueError("Recovery requires PostgreSQL and at least one application service")
    db_service = services[database]
    image = db_service.get("image", "")
    if not re.fullmatch(r"(?:(?:docker\.io/)?library/)?postgres(?::[^@]+)?@sha256:[0-9a-f]{64}", image):
        raise ValueError("Use a digest-pinned official PostgreSQL image")
    if db_service.get("ports") or db_service.get("entrypoint") or db_service.get("command"):
        raise ValueError("The PostgreSQL service must use internal networking and its default entrypoint and command")
    if not (db_service.get("healthcheck") or {}).get("test"):
        raise ValueError("The PostgreSQL service requires a readiness healthcheck")
    if config.get("configs") or config.get("secrets"):
        raise ValueError("This recovery profile requires operator-supplied environment values; Compose configs and secrets are not supported")
    if {"POSTGRES_PASSWORD_FILE", "PGDATA"} & db_service.get("environment", {}).keys():
        raise ValueError("Recovery requires default PostgreSQL data paths and container environment credentials")

    volumes = config.get("volumes", {})
    for key, volume in volumes.items():
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", key):
            raise ValueError(f"Invalid volume key: {key!r}")
        if volume.get("name") != f"{project}_{key}" or volume.get("external") or volume.get("driver_opts") or volume.get("driver") not in (None, "local"):
            raise ValueError("Recovery requires project-owned local volumes with default names")
    for key, network in config.get("networks", {}).items():
        if network.get("name") != f"{project}_{key}" or network.get("external") or network.get("driver_opts") or network.get("driver") not in (None, "bridge"):
            raise ValueError("Recovery requires project-owned bridge networks")

    db_mounts = db_service.get("volumes", [])
    if len(db_mounts) != 1 or db_mounts[0].get("target") not in ("/var/lib/postgresql/data", "/var/lib/postgresql"):
        raise ValueError("Mount the PostgreSQL data directory on a dedicated named volume")
    db_volume = db_mounts[0].get("source")
    used = set()
    for name, service in services.items():
        if not re.search(r"@sha256:[0-9a-f]{64}$", service.get("image", "")) or "build" in service:
            raise ValueError(f"Service {name} must use a digest-pinned image without a build")
        if any(key in service for key in ("container_name", "network_mode", "volumes_from", "external_links",
                                          "devices", "ipc", "pid", "uts", "profiles")) or service.get("privileged"):
            raise ValueError(f"Service {name} uses settings outside the supported recovery profile")
        if int(service.get("scale", 1)) != 1 or int(service.get("deploy", {}).get("replicas", 1)) != 1:
            raise ValueError(f"Recovery currently requires one replica of {name}")
        for mount in service.get("volumes", []):
            source = mount.get("source")
            if mount.get("type") != "volume" or source not in volumes:
                raise ValueError(f"Service {name} must use project-owned named volumes")
            if source == db_volume and name != database:
                raise ValueError("Only PostgreSQL may mount its data volume")
            used.add(source)
    if used != volumes.keys():
        raise ValueError("Every declared volume must be mounted by a service")
    if db_service.get("depends_on"):
        raise ValueError("PostgreSQL must start independently")
    return image, sorted(used - {db_volume})


def _volume_command(image, volume, *, restore):
    mode = "rw" if restore else "ro"
    operation = "-xpf" if restore else "-cpf"
    return [
        "docker", "run", "--rm", "--interactive", "--network", "none",
        "--volume", f"{volume}:/data:{mode}", "--entrypoint", "tar",
        image, "-C", "/data", operation, "-", ".",
    ]


def _check_running(base, config):
    hashes = dict(line.split() for line in _output(base + ["config", "--hash", "*"]).splitlines())
    for service in config["services"]:
        containers = _output(base + ["ps", "--status", "running", "--quiet", service]).splitlines()
        if len(containers) != 1:
            raise ValueError(f"Expected one running container for {service}")
        current = _output(["docker", "inspect", "--format", '{{index .Config.Labels "com.docker.compose.config-hash"}}', containers[0]])
        if current != hashes.get(service):
            raise ValueError(f"Running configuration for {service} differs from the recorded release")


def _release_files(config_files, directory, manifest, hardening):
    """Return whether running containers used Fereld's override; raise if not from a release.

    A redeploy only recreates changed services, so an unchanged database container can
    still carry an earlier release checkout's path. Any release checkout of this project
    with the same manifest is accepted; _check_running then requires every running
    service's configuration hash to equal the current release's.
    """
    files = config_files.split(",")
    hardened = files[-1] == str(hardening)
    if hardened:
        files.pop()
    pattern = re.escape(str(directory / "releases")) + r"/[0-9a-f]{32}/" + re.escape(manifest)
    if len(files) != 1 or not re.fullmatch(pattern, files[0]):
        raise ValueError("Running Compose files differ from the recorded release")
    return hardened


def _backup_plan(project, database, directory, state):
    release = state["current"]
    operations = state["operations"]
    if release is None or not operations or operations[-1]["status"] != "succeeded":
        raise ValueError("Deploy a healthy Git-backed release before backing it up")
    manifest = release_manifest(directory, release)
    base = compose_prefix(project, str(manifest))
    config = json.loads(_output(base + ["config", "--format", "json"]))
    image, volumes = _plan(config, project, database)
    database_container = _output(base + ["ps", "--status", "running", "--quiet", database])
    if len(database_container.splitlines()) != 1:
        raise ValueError(f"Expected one running container for {database}")
    config_files = _output(["docker", "inspect", "--format",
                            '{{index .Config.Labels "com.docker.compose.project.config_files"}}', database_container])
    hardening = directory / "compose.fereld-override.yaml"
    hardened = _release_files(config_files, directory, release["manifest"], hardening)
    if hardened:
        if json.loads(hardening.read_text()) != hardening_override(config):
            raise ValueError("Running Compose override differs from Fereld's deployment settings")
        base = compose_prefix(project, str(manifest), (hardening,))
        config = json.loads(_output(base + ["config", "--format", "json"]))
    _check_running(base, config)
    for key, volume in config["volumes"].items():
        labels = json.loads(_output(["docker", "volume", "inspect", "--format", "{{json .Labels}}", volume["name"]]))
        if (labels or {}).get("com.docker.compose.project") != project or labels.get("com.docker.compose.volume") != key:
            raise ValueError(f"Volume {key} is not owned by the release project")
    encoding = _output(base + ["exec", "-T", database, "sh", "-ec", _PG_ENV +
                                'exec psql -XAt --host=127.0.0.1 --username="$user" --dbname="$db" -c "SHOW server_encoding"'])
    if encoding != "UTF8":
        raise ValueError("The application PostgreSQL database must use UTF8 encoding")
    return release, base, config, image, volumes, hardened


def recovery_preflight(project, database):
    directory = _project_dir(project)
    with _locked(directory):
        release, _, _, _, volumes, _ = _backup_plan(project, database, directory, _read(directory))
    return {"project": project, "release": release["id"], "database": database, "volumes": volumes,
            "database_encoding": "UTF8", "ready": True}


def _backup(args, directory, state, destination):
    if not args.allow_downtime:
        raise ValueError("Backup requires --allow-downtime to quiesce application writers")
    release, base, config, image, volumes, hardened = _backup_plan(args.project, args.database, directory, state)
    if args.host_action == "rehearse" and args.verify_service not in config["services"].keys() - {args.database}:
        raise ValueError("Verification requires an application service")
    checkout = directory / "releases" / release["id"]

    destination.mkdir(mode=0o700)
    artifacts = {}
    with (destination / _SOURCE).open("xb") as stream:
        _run(["git", "-C", str(checkout), "archive", "--format=tar", "HEAD"], stdout=stream)
    _read_archive(destination / _SOURCE)
    writers = sorted(config["services"].keys() - {args.database})
    try:
        _run(base + ["stop", *writers])
        for service in writers:
            if _output(base + ["ps", "--status", "running", "--quiet", service]):
                raise ValueError(f"Application writer {service} is still running")
        captured_at = time.time()
        with (destination / _DATABASE).open("xb") as stream:
            _run(base + ["exec", "-T", args.database, "sh", "-ec", _PG_ENV +
                         'exec pg_dump --format=custom --no-owner --no-privileges --host=127.0.0.1 --username="$user" --dbname="$db"'], stdout=stream)
        for key in volumes:
            path = destination / f"volume-{key}.tar"
            with path.open("xb") as stream:
                _run(_volume_command(image, config["volumes"][key]["name"], restore=False), stdout=stream)
    finally:
        _run(base + ["up", "--detach", "--no-build", "--no-recreate", "--wait", "--wait-timeout", "120", *writers])

    for key in volumes:
        _read_archive(destination / f"volume-{key}.tar")
    for path in destination.iterdir():
        with path.open("rb") as stream:
            os.fsync(stream.fileno())
        artifacts[path.name] = _digest(path)
    metadata = {"project": args.project, "release": release, "database": args.database,
                "captured_at": captured_at, "volumes": volumes, "sha256": artifacts, "hardened": hardened,
                "images": {name: service["image"] for name, service in config["services"].items()}}
    with (destination / ".backup.json").open("x") as stream:
        json.dump(metadata, stream, indent=2)
        stream.flush()
        os.fsync(stream.fileno())
    (destination / ".backup.json").rename(destination / _METADATA)
    for location in (destination, destination.parent):
        fd = os.open(location, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    return {**metadata, "backup_dir": str(destination)}


def _assert_unused_project(project, config):
    selector = f"label=com.docker.compose.project={project}"
    for command in (["docker", "ps", "-a"], ["docker", "volume", "ls"], ["docker", "network", "ls"]):
        if _output(command + ["--quiet", "--filter", selector]):
            raise ValueError("Restore project already has Docker resources; choose a new project name")
    for kind in ("volume", "network"):
        names = {item["name"] for item in config.get(kind + "s", {}).values()}
        existing = set(_output(["docker", kind, "ls", "--format", "{{.Name}}"]).splitlines())
        if existing & names:
            raise ValueError(f"Restore project would reuse an existing Docker {kind}; choose a new project name")


def _restored_compose(project, directory, recovery):
    root = directory / recovery["directory"]
    manifest = _manifest(root / "source", recovery["release"]["manifest"])
    return compose_prefix(project, str(manifest), (_manifest(root, name) for name in recovery["overrides"]))


def _verification(args):
    if bool(getattr(args, "ai_suite", None)) != bool(getattr(args, "ai_baseline", None)):
        raise ValueError("Supply --ai-suite and --ai-baseline together")
    if not 1 <= args.wait_timeout <= 3600:
        raise ValueError("Wait timeout must be 1-3600 seconds")
    argv = json.loads(args.verify_argv)
    if not isinstance(argv, list) or not argv or not all(isinstance(item, str) and item and "\0" not in item for item in argv):
        raise ValueError("Verification command must be a JSON array of nonempty arguments")
    return argv


def _restore(args, directory, state, destination, *, rehearsal_digest=None):
    started = time.monotonic()
    if state["operations"] or "recovery" in state:
        raise ValueError("Restore requires a new Fereld project name")
    if rehearsal_digest and _digest(destination / _METADATA) != rehearsal_digest:
        raise ValueError("Retrieved metadata differs from the captured backup")
    metadata = json.loads((destination / _METADATA).read_text())
    if not isinstance(metadata, dict):
        raise ValueError("Backup metadata must be a JSON object")
    release = metadata.get("release")
    if not isinstance(release, dict) or not isinstance(release.get("manifest"), str) or not all(
        field in metadata for field in ("project", "database", "captured_at", "volumes", "sha256", "images")
    ):
        raise ValueError("Backup metadata is incomplete")
    if args.project == metadata["project"]:
        raise ValueError("The restore project must differ from the original project")
    argv = _verification(args)
    approval = None
    if getattr(args, "ai_suite", None):
        approval = Path(args.ai_baseline).read_bytes()
        if json.loads(approval).get("passed") is not True:
            raise ValueError("A passing AI approval is required")
    volumes = metadata["volumes"]
    if not isinstance(volumes, list) or not all(
        isinstance(key, str) and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]*", key) for key in volumes
    ):
        raise ValueError("Invalid volume key in backup metadata")
    expected = {_SOURCE, _DATABASE, *(f"volume-{key}.tar" for key in volumes)}
    if not isinstance(metadata["sha256"], dict) or expected != metadata["sha256"].keys():
        raise ValueError("Backup manifest has missing or unexpected artifacts")
    for name in sorted(expected):
        path = destination / name
        if path.is_symlink() or not path.is_file() or _digest(path) != metadata["sha256"][name]:
            raise ValueError(f"Backup integrity check failed for {name}")
        if name.endswith(".tar"):
            _read_archive(path)

    database = metadata["database"]
    with ExitStack() as pending:
        root = Path(tempfile.mkdtemp(prefix="restore-", dir=directory))
        pending.callback(shutil.rmtree, root)
        source = root / "source"
        source.mkdir(mode=0o700)
        _read_archive(destination / _SOURCE, extract_to=source)
        manifest = _manifest(source, release["manifest"])
        base = compose_prefix(args.project, str(manifest))
        config = json.loads(_output(base + ["config", "--format", "json"]))
        image, volumes = _plan(config, args.project, database)
        _assert_unused_project(args.project, config)
        images = {name: service["image"] for name, service in config["services"].items()}
        if volumes != metadata["volumes"] or images != metadata["images"]:
            raise ValueError("Restore volume layout or pinned images differ from the backup")
        if args.verify_service not in config["services"] or args.verify_service == database:
            raise ValueError("Verification requires a service other than PostgreSQL")
        # Apply only the changes needed for the drill. Let Compose resolve the
        # original configuration from source instead of re-interpolating it.
        overrides = []
        if metadata.get("hardened"):
            (root / "hardening.yaml").write_text(json.dumps(hardening_override(config)))
            overrides.append("hardening.yaml")
        override = root / "restore.yaml"
        lines = ["services:"]
        for name, service in config["services"].items():
            lines.extend((f"  {json.dumps(name)}:", "    ports: !reset []"))
            mounts = [mount for mount in service.get("volumes", []) if mount["source"] in volumes]
            if mounts:
                for mount in mounts:
                    mount.setdefault("volume", {})["nocopy"] = True
                lines.append("    volumes: " + json.dumps(mounts).replace("$", "$$"))
        if rehearsal_digest:
            lines.append("networks:")
            for name in config["networks"]:
                lines.append(f"  {json.dumps(name)}: {{internal: true}}")
        override.write_text("\n".join(lines) + "\n")
        overrides.append(override.name)
        recovery = {"directory": root.name, "release": release, "captured_at": metadata["captured_at"],
                    "verification_service": args.verify_service, "status": "running", "overrides": overrides}
        base = _restored_compose(args.project, directory, recovery)
        resolved = json.loads(_output(base + ["config", "--format", "json"]))
        if any(service.get("ports") for service in resolved["services"].values()):
            raise ValueError("Restore must not publish ports")
        if rehearsal_digest and any(not net.get("internal") for net in resolved["networks"].values()):
            raise ValueError("Rehearsals require internal networks")
        state["recovery"] = recovery
        _save(directory, state)
        pending.pop_all()
        phases = recovery["phase_seconds"] = {}
        phase = time.monotonic()
        phases["prepare"] = round(phase - started, 3)
        try:
            _run(base + ["create", "--no-build"])
            for key in volumes:
                with (destination / f"volume-{key}.tar").open("rb") as stream:
                    _run(_volume_command(image, config["volumes"][key]["name"], restore=True), stdin=stream)
            wait = ["--wait", "--wait-timeout", str(args.wait_timeout)]
            _run(base + ["up", "--detach", "--no-build", "--no-deps", *wait, database])
            with (destination / _DATABASE).open("rb") as stream:
                _run(base + ["exec", "-T", database, "sh", "-ec", _PG_ENV +
                             'exec pg_restore --single-transaction --exit-on-error --no-owner --no-privileges --host=127.0.0.1 --username="$user" --dbname="$db"'], stdin=stream)
            phases["restore_data"] = round(time.monotonic() - phase, 3)
            phase = time.monotonic()
            _run(base + ["up", "--detach", "--no-build", *wait])
            phases["startup"] = round(time.monotonic() - phase, 3)
            phase = time.monotonic()
            try:
                _run(base + ["exec", "-T", args.verify_service, *argv], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except subprocess.SubprocessError:
                raise ValueError("Application verification failed or timed out") from None
            phases["application"] = round(time.monotonic() - phase, 3)
            if approval:
                phase = time.monotonic()
                recovery["ai_contract"] = json.loads(approval)["contract"]
                recovery["ai_verification"] = "failed"
                try:
                    _run(base + ["exec", "-T", args.verify_service, "fereld", "verify-ai", args.ai_suite,
                                 "--baseline", "/dev/stdin", "--no-history", "--json"],
                         input=approval, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                except subprocess.SubprocessError:
                    raise ValueError("Restored AI service failed its approved checks") from None
                finally:
                    phases["ai"] = round(time.monotonic() - phase, 3)
                recovery["ai_verification"] = "passed"
        except (OSError, ValueError, subprocess.SubprocessError, KeyboardInterrupt):
            recovery["status"] = "failed"
            _save(directory, state)
            raise
    recovery["status"] = "succeeded"
    recovery["duration_seconds"] = round(time.monotonic() - started, 3)
    _save(directory, state)
    return {"project": args.project, "release": release, "captured_at": recovery["captured_at"],
            "duration_seconds": recovery["duration_seconds"], "verification": "passed",
            "phase_seconds": phases, "ai_verification": recovery.get("ai_verification", "unobserved"),
            "ai_contract": recovery.get("ai_contract"), "verification_service": args.verify_service}


def run_recovery_lifecycle(args, directory, state):
    recovery = state.get("recovery")
    if recovery is None:
        raise ValueError("No recorded restore for this project; supply --file for an operator-managed Compose project")
    if recovery["status"] == "running" and args.host_action in ("start", "stop", "remove"):
        recovery["status"] = "interrupted"
        _save(directory, state)
    if args.host_action == "start" and recovery["status"] != "succeeded":
        raise ValueError("Start requires a verified restore")
    base = _restored_compose(args.project, directory, recovery)
    subprocess.run(compose_action(base, args.host_action, tail=getattr(args, "tail", 100),
                                  follow=getattr(args, "follow", False)), check=True)
    if args.host_action == "remove":
        recovery["status"] = "removed"
        _save(directory, state)


def _snapshot_id(value):
    if not isinstance(value, str) or not re.fullmatch(r"[0-9a-f]{64}", value):
        raise ValueError("Use a full, immutable Restic snapshot ID")
    return value


def _retrieve(args, directory, state, snapshot, digest=None):
    with tempfile.TemporaryDirectory(dir=directory) as staging:
        _run(["restic", "restore", _snapshot_id(snapshot), "--target", staging, "--verify"])
        result = _restore(args, directory, state, Path(staging), rehearsal_digest=digest)
        return {**result, "snapshot": snapshot}


def _rehearse(args, snapshot, digest):
    target = copy(args)
    target.project = "fereld-drill-" + uuid.uuid4().hex
    directory = _project_dir(target.project)
    with _locked(directory):
        state = _read(directory)
        if state["operations"] or "recovery" in state:
            raise ValueError("Rehearsal project already exists")
        try:
            return _retrieve(target, directory, state, snapshot, digest)
        finally:
            if "recovery" in state:
                base = _restored_compose(target.project, directory, state["recovery"])
                _run(base + ["down", "--volumes"])
                state["recovery"]["status"] = "removed"
                _save(directory, state)
                shutil.rmtree(directory / state["recovery"]["directory"])


def run_recovery(args, directory, state):
    rehearse = args.host_action == "rehearse"
    encrypted = rehearse or args.backup_dir is None
    if encrypted:
        if not os.environ.get("RESTIC_REPOSITORY") or not os.environ.get("RESTIC_PASSWORD_FILE"):
            raise ValueError("Set RESTIC_REPOSITORY and RESTIC_PASSWORD_FILE for encrypted storage")
        repository = os.environ["RESTIC_REPOSITORY"]
        if ":" not in repository and not Path(repository).is_absolute():
            raise ValueError("Use an absolute path for local Restic storage")
        if not Path(os.environ["RESTIC_PASSWORD_FILE"]).is_absolute():
            raise ValueError("Use an absolute RESTIC_PASSWORD_FILE path")
        if args.host_action == "restore":
            return _retrieve(args, directory, state, args.snapshot)
    elif args.host_action == "restore":
        return _restore(args, directory, state, Path(args.backup_dir).expanduser().resolve())

    record = {"started_at": time.time(), "status": "running", "database": args.database,
              "action": args.host_action}
    if rehearse:
        record["verification_service"] = args.verify_service
        record["verification_sha256"] = hashlib.sha256(json.dumps(_verification(args)).encode()).hexdigest()
    state.setdefault("application_backups", []).append(record)
    _save(directory, state)
    try:
        with ExitStack() as staging:
            if encrypted:
                _run(["restic", "cat", "config"], stdout=subprocess.DEVNULL)
                destination = Path(staging.enter_context(tempfile.TemporaryDirectory(dir=directory))) / "bundle"
            else:
                destination = Path(args.backup_dir).expanduser().resolve()
            result = _backup(args, directory, state, destination)
            record.update(captured_at=result["captured_at"], release=result["release"]["id"],
                          metadata_sha256=_digest(destination / _METADATA))
            if encrypted:
                output = _run(["restic", "--json", "backup", "--tag", "fereld-" + args.project, "."],
                              cwd=destination, stdout=subprocess.PIPE, text=True).stdout
                summaries = [item for item in map(json.loads, output.splitlines()) if item.get("message_type") == "summary"]
                if len(summaries) != 1:
                    raise ValueError("Expected one Restic backup summary")
                record["snapshot"] = _snapshot_id(summaries[0].get("snapshot_id"))
                result.pop("backup_dir")
                result["snapshot"] = record["snapshot"]
            else:
                record["backup_dir"] = result["backup_dir"]
        if rehearse:
            _save(directory, state)
            started = time.monotonic()
            record["drill"] = _rehearse(args, record["snapshot"], record["metadata_sha256"])
            record["retrieval_through_cleanup_seconds"] = round(time.monotonic() - started, 3)
            result["rehearsal"] = record["drill"]
        record["status"] = "succeeded"
        return result
    finally:
        if record["status"] == "running":
            record["status"] = "failed"
        record["finished_at"] = time.time()
        sign_report(record)
        _save(directory, state)


def verify_model_endpoint(endpoint_url: str, expected_model: str | None = None, timeout: float = 5.0) -> dict:
    """Verify a local AI model endpoint (Ollama /api/tags or OpenAI /v1/models) is live and serves expected_model."""
    import urllib.request
    from urllib.parse import urlparse

    base = str(endpoint_url or "").strip().rstrip("/")
    parsed = urlparse(base)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"Invalid model endpoint URL: {endpoint_url!r}")

    opener = (
        urllib.request.build_opener(urllib.request.ProxyHandler({}))
        if parsed.hostname in ("127.0.0.1", "localhost", "::1")
        else urllib.request.build_opener()
    )

    last_err: Exception | None = None
    for suffix, key in (("/api/tags", "models"), ("/v1/models", "data")):
        url = base + suffix
        try:
            with opener.open(url, timeout=timeout) as resp:
                if int(resp.status) != 200:
                    raise RuntimeError(f"Model endpoint {url} returned HTTP {resp.status}")
                payload = json.loads(resp.read().decode("utf-8"))
                items = payload.get(key) or []
                names = [str(m.get("name") or m.get("id") or "") for m in items if isinstance(m, dict)]
        except Exception as exc:
            last_err = exc
            continue
        if expected_model and expected_model not in names:
            raise RuntimeError(f"Expected model {expected_model!r} not found at {url}; available={names}")
        return {"ok": True, "url": url, "models": names, "expected_model": expected_model}
    raise RuntimeError(f"AI model endpoint verification failed for {base}: {last_err}")
