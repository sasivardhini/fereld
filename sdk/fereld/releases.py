"""Versioned local Compose releases from reviewed Git commits.

Trusted Linux/macOS operator only. Docker and repository access are privileged.
A rollback reapplies source configuration, not database state or immutable images.
Each deploy and rollback first backs up running databases (see recovery.py),
so data can be restored with `fereld host restore` if a release changed it.
"""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import uuid

from .hosting import compose_command


def _output(args):
    return subprocess.check_output(args, text=True).strip()


def _project_dir(project):
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,62}", project):
        raise ValueError("Invalid Compose project name")
    context = _output(["docker", "context", "show"])
    endpoint = _output(["docker", "context", "inspect", context, "--format", "{{.Endpoints.docker.Host}}"])
    identity = json.dumps([context, endpoint, os.getenv("DOCKER_HOST"), os.getenv("DOCKER_CONTEXT")])
    scope = hashlib.sha256(identity.encode()).hexdigest()[:24]
    root = Path(os.environ.get("FERELD_HOST_STATE_DIR", str(Path.home() / ".local/state/fereld/hosting"))).expanduser().resolve()
    directory = root / scope / project
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    return directory


@contextmanager
def _locked(directory):
    # Import locally so non-hosting CLI commands remain usable on Windows.
    import fcntl
    with (directory / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _read(directory):
    path = directory / "history.json"
    if not path.exists():
        return {"current": None, "operations": []}
    return json.loads(path.read_text())


def _save(directory, state):
    fd, filename = tempfile.mkstemp(dir=directory, prefix=".history-")
    try:
        with os.fdopen(fd, "w") as file:
            json.dump(state, file, indent=2)
            file.flush()
            os.fsync(file.fileno())
        os.replace(filename, directory / "history.json")
    finally:
        if os.path.exists(filename):
            os.unlink(filename)


def _manifest(checkout, name):
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        raise ValueError("Manifest must be a repository-relative path")
    path = (checkout / relative).resolve(strict=True)
    if not path.is_relative_to(checkout.resolve()) or not path.is_file():
        raise ValueError("Manifest must be inside the release checkout")
    return path


def _release_checkout(directory, repo, ref, manifest):
    source = Path(repo).expanduser().resolve(strict=True)
    sha = _output(["git", "-C", str(source), "rev-parse", "--verify", "--end-of-options", ref + "^{commit}"])
    if not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha):
        raise ValueError("Git did not return a commit hash")
    # Every deployment receives a separate retained checkout; never mutate
    # an earlier release that may still contain mounted application files.
    release_id = uuid.uuid4().hex
    checkout = directory / "releases" / release_id
    checkout.parent.mkdir(mode=0o700, exist_ok=True)
    try:
        subprocess.run(["git", "clone", "--no-hardlinks", "--no-checkout", "--", str(source), str(checkout)], check=True)
        subprocess.run(["git", "-C", str(checkout), "checkout", "--detach", sha], check=True)
        path = _manifest(checkout, manifest)
        subprocess.run(["git", "-C", str(checkout), "ls-files", "--error-unmatch", "--", str(path.relative_to(checkout.resolve()))], check=True, stdout=subprocess.DEVNULL)
    except Exception:
        shutil.rmtree(checkout, ignore_errors=True)
        raise
    return {"id": release_id, "commit": sha, "manifest": manifest}


def release_manifest(directory, release):
    if not re.fullmatch(r"[0-9a-f]{32}", release["id"]):
        raise ValueError("Invalid stored release ID")
    checkout = directory / "releases" / release["id"]
    actual = _output(["git", "-C", str(checkout), "rev-parse", "HEAD"])
    if actual != release["commit"] or _output(["git", "-C", str(checkout), "status", "--porcelain", "--untracked-files=all"]):
        raise ValueError("Stored release checkout was modified; refusing deployment")
    return _manifest(checkout, release["manifest"])


def _apply(directory, project, release, timeout, harden=True, snapshot=True):
    path = release_manifest(directory, release)
    subprocess.run(compose_command(project, str(path), "validate"), check=True)
    from .hosting import prepare_deploy
    extra = prepare_deploy(project, str(path), harden, snapshot)
    cmd = compose_command(project, str(path), "deploy", wait_timeout=timeout, extra_files=extra)
    # This project is owned by the release manager. Remove old service
    # containers, but never delete named volumes.
    subprocess.run(cmd + ["--remove-orphans"], check=True)


def _operation(directory, state, project, release, timeout, kind, harden=True, snapshot=True):
    entry = {"kind": kind, "release": release, "status": "running", "timestamp": time.time()}
    state["operations"].append(entry)
    _save(directory, state)
    try:
        _apply(directory, project, release, timeout, harden, snapshot)
    except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError, KeyboardInterrupt):
        entry["status"] = "failed"
        _save(directory, state)
        raise
    entry["status"] = "succeeded"
    state["current"] = release
    _save(directory, state)


def run_release(args):
    try:
        if args.host_action == "rollback" and not args.yes:
            raise ValueError("Rollback requires --yes; application data is not rolled back")
        directory = _project_dir(args.project)
        if args.host_action in ("status", "logs"):
            from .recovery import run_recovery_lifecycle
            run_recovery_lifecycle(args, directory, _read(directory))
            return 0
        with _locked(directory):
            state = _read(directory)
            if args.host_action == "history":
                print(json.dumps(state, indent=2))
                return 0
            if args.host_action in ("backup", "restore", "rehearse"):
                from .recovery import run_recovery
                print(json.dumps(run_recovery(args, directory, state), indent=2))
                return 0
            if args.host_action in ("start", "stop", "remove"):
                from .recovery import run_recovery_lifecycle
                run_recovery_lifecycle(args, directory, state)
                return 0
            if "recovery" in state:
                raise ValueError("Use a separate project for Git deployments; this project is reserved for recovery")
            # A previous process may have died after modifying Docker but
            # before recording success. History preserves that uncertainty.
            for operation in state["operations"]:
                if operation["status"] == "running":
                    operation["status"] = "interrupted"
            _save(directory, state)
            if args.host_action == "git-deploy":
                release = _release_checkout(directory, args.repo, args.ref, args.file)
            else:
                candidates = [op["release"] for op in state["operations"] if op["status"] == "succeeded"]
                release = next((item for item in reversed(candidates) if item["id"] == args.release), None)
                if release is None:
                    raise ValueError("Unknown successful release ID; use host history")
            _operation(directory, state, args.project, release, args.wait_timeout, args.host_action,
                       not getattr(args, "no_harden", False), not getattr(args, "no_snapshot", False))
            print(json.dumps(release))
        return 0
    except (OSError, ValueError, RuntimeError, ImportError, subprocess.SubprocessError, KeyboardInterrupt) as exc:
        print(f"Fereld release failed: {exc}. Inspect history and actual Compose state before retrying.", file=sys.stderr)
        return 1
