#!/usr/bin/env python3
"""Create a consistent SQLite backup without stopping OpenModal."""
import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
import tempfile


def backup_database(source: Path, destination: Path) -> None:
    source = source.resolve(strict=True)
    destination = destination.absolute()
    if not source.is_file():
        raise ValueError("Source must be a database file")
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    # mkstemp creates a private file (0600 on POSIX). Publish only a verified
    # snapshot, and never overwrite an existing backup.
    fd, name = tempfile.mkstemp(prefix=".openmodal-backup-", dir=destination.parent)
    os.close(fd)
    temp = Path(name)
    try:
        with closing(sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=30)) as src:
            with closing(sqlite3.connect(str(temp), timeout=30)) as dst:
                src.backup(dst)
                if dst.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                    raise RuntimeError("SQLite backup integrity check failed")
                dst.commit()
        with temp.open("rb") as handle:
            os.fsync(handle.fileno())
        os.link(temp, destination)
    finally:
        temp.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    backup_database(args.source, args.destination)
    print(f"Verified backup created: {args.destination}")


if __name__ == "__main__":
    main()
