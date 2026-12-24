"""Limits, containers and files that the worker shares with tasks."""

from __future__ import annotations

import contextlib
import os
import re
import stat
import tarfile
from pathlib import Path, PurePosixPath
from typing import Optional

import docker

_MEMORY_LIMIT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(?:(b)|([kmg])(?:i?b?))?", re.IGNORECASE)


_MEMORY_UNIT_BYTES = {"k": 1024, "m": 1024 ** 2, "g": 1024 ** 3}


def _parse_cpu_limit(value) -> int:
    """CPU count to Docker nano-CPUs. A limit that cannot be applied fails the task instead of being dropped."""
    try:
        nano_cpus = int(float(value) * 1_000_000_000)
    except (TypeError, ValueError, OverflowError):
        nano_cpus = 0
    if nano_cpus <= 0:
        raise ValueError(f"Invalid CPU limit: {value!r}")
    return nano_cpus


def _parse_memory_limit(value) -> str:
    """Memory size to a Docker limit. A bare number is megabytes; "1.5g" becomes "1536m"."""
    match = _MEMORY_LIMIT_RE.fullmatch(str(value).strip())
    if not match or float(match.group(1)) <= 0:
        raise ValueError(f"Invalid memory limit: {value!r}")
    amount, is_bytes, unit = float(match.group(1)), match.group(2), (match.group(3) or "m").lower()
    if is_bytes:
        return f"{int(amount)}b"
    if amount.is_integer():
        return f"{int(amount)}{unit}"
    size = int(amount * _MEMORY_UNIT_BYTES[unit])
    return f"{size // _MEMORY_UNIT_BYTES['m']}m" if size % _MEMORY_UNIT_BYTES["m"] == 0 else f"{size}b"


def _discard_container(container, timeout: int = 1) -> bool:
    """Stops and removes a container. A failed stop must not skip the removal, or the container leaks."""
    try:
        container.stop(timeout=timeout)
    except docker.errors.NotFound:
        return True
    except Exception as exc:
        print(f"[Worker] Could not stop container, forcing removal: {exc}")
    try:
        container.remove(force=True)
    except docker.errors.NotFound:
        return True
    except Exception as exc:
        print(f"[Worker] Could not remove container: {exc}")
        return False
    return True


def _read_task_file(path: str) -> Optional[bytes]:
    """Reads a file the task wrote. The task controls the directory, so a link in it could point anywhere on this host."""
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise RuntimeError(f"Task left an unreadable {os.path.basename(path)}: {exc.strerror}") from exc
    with os.fdopen(fd, "rb") as handle:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise RuntimeError(f"Task left a {os.path.basename(path)} that is not a regular file")
        return handle.read()


def _write_task_file(path: str, content: bytes) -> None:
    """Replaces a workspace file without following a link that an earlier task in a warm container may have left."""
    with contextlib.suppress(FileNotFoundError):
        os.unlink(path)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
    with os.fdopen(fd, "wb") as handle:
        handle.write(content)


def _mount_member(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
    name = PurePosixPath(member.name)
    if name.is_absolute() or ".." in name.parts or not (member.isfile() or member.isdir()):
        raise tarfile.FilterError("Local mounts require regular files and directories under the workspace")
    return tarfile.data_filter(member, destination)


# Copied into each task container and run there, so it must stay free of worker imports.
RUNNER_SCRIPT = Path(__file__).with_name("container_runner.py").read_text(encoding="utf-8")
