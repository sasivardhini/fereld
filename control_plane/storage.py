"""Durability boundary for publishing a staged file on a local POSIX filesystem."""

import os
from pathlib import Path


def publish_file(staged: Path, destination: str | Path) -> None:
    """Commit file contents and the atomic directory entry before reporting success."""
    destination = Path(destination)
    with staged.open("rb") as file:
        os.fsync(file.fileno())
    directory = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.replace(staged, destination)
        os.fsync(directory)
    finally:
        os.close(directory)
