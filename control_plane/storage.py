"""Durability boundary for publishing a staged file on a local POSIX filesystem."""

from contextlib import ExitStack, contextmanager
import hashlib
import os
import stat
import tempfile
from pathlib import Path

STAGING_DIRECTORY = ".fereld-uploads"


def download_digest(stream) -> str:
    """Hash the very descriptor that will be sent, then rewind it."""
    checksum = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        checksum.update(block)
    stream.seek(0)
    return checksum.hexdigest()


def publish_file(staged: Path, destination: str | Path, folder: int | None = None) -> None:
    """Commit file contents and the atomic directory entry before reporting success.

    With `folder`, an open directory, only the name of the destination is used.
    """
    destination = Path(destination)
    with staged.open("rb") as file:
        os.fsync(file.fileno())
    directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY) if folder is None else os.dup(folder)
    try:
        os.replace(staged, destination.name, dst_dir_fd=directory)
        os.fsync(directory)
    finally:
        os.close(directory)


@contextmanager
def staged_upload(root: Path):
    """Keep partial uploads private. Reap abandoned files on the next upload."""
    import fcntl

    staging = root / STAGING_DIRECTORY
    staging.mkdir(mode=0o700, exist_ok=True)
    info = staging.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("Upload staging directory must be private and owned by the service")
    # Lock the directory only for creation and reclamation. Each writer holds its
    # own file lock from creation through publication, including during idle reads.
    with ExitStack() as stack:
        directory = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            fcntl.flock(directory, fcntl.LOCK_EX)
            for candidate in staging.glob("upload-*.part"):
                try:
                    with candidate.open("rb") as previous:
                        fcntl.flock(previous, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        candidate.unlink(missing_ok=True)
                except (BlockingIOError, FileNotFoundError):
                    continue
            stream = stack.enter_context(tempfile.NamedTemporaryFile(
                dir=staging, prefix="upload-", suffix=".part", delete=False
            ))
            stack.callback(Path(stream.name).unlink, missing_ok=True)
            fcntl.flock(stream, fcntl.LOCK_EX)
        finally:
            os.close(directory)
        yield stream
