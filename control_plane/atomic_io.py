"""Crash-safe file replacement for volumes and artifact blobs.

Bytes are written to a hidden temporary file in the target's directory, flushed
and fsynced, then renamed over the target with ``os.replace``. A reader that opens
the path therefore sees either the complete old file or the complete new one, even
if the writer or the server is killed part-way through. A killed writer can leave a
``*.fereld-partial`` temporary behind; it is never visible under the target's name.
"""
import os
import tempfile
import time
from pathlib import Path

PARTIAL_SUFFIX = ".fereld-partial"


def is_partial_name(name: str) -> bool:
    return name.startswith(".") and name.endswith(PARTIAL_SUFFIX)


def _fsync_dir(directory: Path) -> None:
    try:
        fd = os.open(directory, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


class AtomicFileWriter:
    """Write a file under a temporary name and publish it with one atomic rename."""

    def __init__(self, target: "str | os.PathLike[str]"):
        self.target = Path(target)
        self.target.parent.mkdir(parents=True, exist_ok=True)
        try:
            mode = os.stat(self.target).st_mode & 0o777
        except FileNotFoundError:
            mode = 0o644
        fd, tmp = tempfile.mkstemp(dir=self.target.parent, prefix=f".{self.target.name}.", suffix=PARTIAL_SUFFIX)
        self._tmp = Path(tmp)
        os.fchmod(fd, mode)
        self._file = os.fdopen(fd, "wb")
        self._committed = False

    def write(self, data: bytes) -> None:
        self._file.write(data)

    def commit(self) -> None:
        self._file.flush()
        os.fsync(self._file.fileno())
        self._file.close()
        os.replace(self._tmp, self.target)
        self._committed = True
        _fsync_dir(self.target.parent)

    def abort(self) -> None:
        if not self._file.closed:
            self._file.close()
        self._tmp.unlink(missing_ok=True)

    def __enter__(self) -> "AtomicFileWriter":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if not self._committed:
            self.abort()


def sweep_stale_partials(directory: "str | os.PathLike[str]", target_name: str, max_age_seconds: float = 3600) -> None:
    """Remove temporaries left by killed writers of ``target_name`` that are older than ``max_age_seconds``."""
    cutoff = time.time() - max_age_seconds
    prefix = f".{target_name}."
    try:
        entries = list(os.scandir(directory))
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith(prefix) and entry.name.endswith(PARTIAL_SUFFIX):
            try:
                if entry.is_file(follow_symlinks=False) and entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    os.unlink(entry.path)
            except OSError:
                pass
