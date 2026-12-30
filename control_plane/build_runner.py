"""Builds hosted apps with BuildKit, Docker Compose or buildpacks."""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Callable, Deque, Dict, List, Optional

import yaml


COMPOSE_FILES = ("compose.yaml", "compose.yml", "docker-compose.yaml", "docker-compose.yml")
_BUILD_KEYS = {"context", "dockerfile", "args", "target"}
_NAME_RE = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]*")


def _inside(repo_dir: str, *parts: str) -> str:
    """Resolve a path from a repository, following links, and refuse one that leaves the checkout."""
    root = Path(repo_dir).resolve()
    target = root.joinpath(*parts).resolve()
    if not target.is_relative_to(root):
        raise ValueError("The build uses a file outside the repository")
    return str(target)


def _dockerfile_build(image_tag: str, context: str, dockerfile: str, *options: str) -> List[str]:
    # Docker looks for a relative -f path in the server's own directory, so give the full path.
    return ["docker", "buildx", "build", "--load", "-f", dockerfile, "-t", image_tag, *options, context]


def _compose_build(repo_dir: str, image_tag: str, compose_path: Optional[str]) -> List[str]:
    """Build the one service that a Compose file builds, without running Compose.

    Compose itself would let a repository read any file on the server, through `context`, `secrets` and others.
    """
    names = [compose_path] if compose_path else COMPOSE_FILES
    found = next((path for path in (_inside(repo_dir, name) for name in names) if os.path.isfile(path)), None)
    if found is None:
        raise ValueError("The repository has no Compose file")
    try:
        document = yaml.safe_load(Path(found).read_text(encoding="utf-8"))
        builds = [service["build"] for service in document["services"].values() if service.get("build") is not None]
    except (yaml.YAMLError, UnicodeDecodeError, AttributeError, KeyError, TypeError):
        raise ValueError("The Compose file cannot be read") from None
    if len(builds) != 1:
        raise ValueError(f"The Compose file must build exactly one service, and this one builds {len(builds)}")
    build = {"context": builds[0]} if isinstance(builds[0], str) else builds[0]
    if not isinstance(build, dict) or set(build) - _BUILD_KEYS:
        raise ValueError("Only context, dockerfile, args and target are supported under 'build'")
    args = build.get("args") or {}
    if isinstance(args, list):
        # `NAME` without a value would take it from the server's environment.
        if any(not isinstance(item, str) or "=" not in item for item in args):
            raise ValueError("Give every build argument a value")
        args = dict(item.split("=", 1) for item in args)
    texts = [build.get("context", "."), build.get("dockerfile", "Dockerfile"), build.get("target", "")]
    if not isinstance(args, dict) or any(not isinstance(text, str) for text in texts):
        raise ValueError("The 'build' section is not valid")
    if any("$" in str(text) for text in (*texts, *args, *args.values())):
        raise ValueError("Variables are not supported under 'build'")
    context, dockerfile, target = texts
    options = []
    for name, value in args.items():
        if not _NAME_RE.fullmatch(str(name)) or not isinstance(value, (str, int, float)):
            raise ValueError("Give every build argument a plain name and a value")
        options += ["--build-arg", f"{name}={str(value).lower() if isinstance(value, bool) else value}"]
    if target:
        if not _NAME_RE.fullmatch(target):
            raise ValueError("The build target is not valid")
        options += ["--target", target]
    # `context` can also be a web address, which Docker would download. As a path it stays inside the checkout.
    return _dockerfile_build(image_tag, _inside(repo_dir, context), _inside(repo_dir, context, dockerfile), *options)


def build_image_plan(
    *,
    repo_dir: str,
    image_tag: str,
    build_type: str = "dockerfile",
    dockerfile_path: str = "Dockerfile",
    compose_path: Optional[str] = None,
) -> List[str]:
    """Constructs the exact non-interactive build command for Dockerfile, Compose, or Buildpacks."""
    bt = (build_type or "dockerfile").lower().strip()
    if bt == "dockerfile":
        return _dockerfile_build(image_tag, _inside(repo_dir), _inside(repo_dir, dockerfile_path))
    if bt == "compose":
        return _compose_build(repo_dir, image_tag, compose_path)
    if bt == "buildpacks":
        return ["pack", "build", image_tag, "--path", repo_dir, "--builder", "paketobuildpacks/builder-jammy-base"]
    raise ValueError(f"Unsupported build_type '{build_type}'")


def _terminate_process_group(proc: subprocess.Popen[str]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError:
        try:
            proc.terminate()
        except OSError:
            return
    try:
        proc.wait(timeout=2.0)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=2.0)


def _drain_stream(stream: Any, chunks: Deque[str]) -> None:
    """Continuously drains a child pipe into a fixed-size ring buffer (<= 16 * 4KB = 64KB)."""
    if stream is None:
        return
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk or not isinstance(chunk, str):
                break
            chunks.append(chunk)
    finally:
        try:
            stream.close()
        except Exception:
            pass


def run_build_if_available(
    *,
    repo_dir: str,
    image_tag: str,
    build_type: str = "dockerfile",
    dockerfile_path: str = "Dockerfile",
    compose_path: Optional[str] = None,
    dry_run: bool = False,
    cancel_event: Optional[threading.Event] = None,
    fencing_check: Optional[Callable[[], None]] = None,
    timeout_seconds: float = 300.0,
) -> Dict[str, Any]:
    cmd = build_image_plan(
        repo_dir=repo_dir,
        image_tag=image_tag,
        build_type=build_type,
        dockerfile_path=dockerfile_path,
        compose_path=compose_path,
    )
    if dry_run or not shutil.which(cmd[0]):
        return {"status": "PLANNED" if dry_run else "BINARY_UNAVAILABLE", "command": cmd}

    proc = subprocess.Popen(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    out_chunks: Deque[str] = deque(maxlen=16)
    err_chunks: Deque[str] = deque(maxlen=16)
    t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, out_chunks), daemon=True)
    t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, err_chunks), daemon=True)
    t_out.start()
    t_err.start()

    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            _terminate_process_group(proc)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            return {
                "status": "CANCELLED",
                "returncode": -signal.SIGTERM,
                "command": cmd,
                "stdout": "".join(out_chunks)[-4000:],
                "stderr": "Build cancelled by graceful shutdown",
            }
        if fencing_check is not None:
            try:
                fencing_check()
            except Exception:
                _terminate_process_group(proc)
                t_out.join(timeout=1.0)
                t_err.join(timeout=1.0)
                raise
        if time.monotonic() >= deadline:
            _terminate_process_group(proc)
            t_out.join(timeout=1.0)
            t_err.join(timeout=1.0)
            return {
                "status": "FAILED",
                "returncode": -1,
                "command": cmd,
                "stdout": "".join(out_chunks)[-4000:],
                "stderr": f"Build timed out after {timeout_seconds}s",
            }
        time.sleep(0.05)

    t_out.join(timeout=2.0)
    t_err.join(timeout=2.0)
    return {
        "status": "SUCCEEDED" if proc.returncode == 0 else "FAILED",
        "returncode": proc.returncode,
        "command": cmd,
        "stdout": "".join(out_chunks)[-4000:],
        "stderr": "".join(err_chunks)[-4000:],
    }
