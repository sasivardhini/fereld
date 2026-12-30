"""Authorization for physical shared volumes used by API and task dispatch."""
from contextlib import contextmanager
import os
from pathlib import Path
import stat
from typing import Any, Iterator

from fastapi import HTTPException

from .database import Database
from .storage import STAGING_DIRECTORY

VOLUMES_DIR = Path("/tmp/fereld_volumes")


def volume_path(name: str, subpath: str = "") -> Path:
    if not isinstance(name, str) or name != name.strip() or name.casefold() in ("", ".", "..", STAGING_DIRECTORY) or "/" in name or "\\" in name:
        raise HTTPException(status_code=400, detail="Invalid volume name")
    root = VOLUMES_DIR.resolve()
    base = root / name
    try:
        if base.resolve() != base:
            raise HTTPException(status_code=400, detail="Volume root cannot be a symbolic link")
        target = (base / subpath.lstrip("/")).resolve()
    except (OSError, RuntimeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail="Invalid volume path") from exc
    if not target.is_relative_to(base):
        raise HTTPException(status_code=400, detail="Invalid volume path traversal")
    return target


@contextmanager
def volume_parent(target: Path, *, create: bool = False) -> Iterator[int]:
    """Open the folder that holds a path from volume_path(), without following links.

    A running task can swap a folder for a link after the path was checked. Work on this descriptor, not on the path.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    root = VOLUMES_DIR.resolve()
    folder = os.open(root, flags)
    try:
        for part in target.relative_to(root).parts[:-1]:
            if create:
                try:
                    os.mkdir(part, dir_fd=folder)
                except FileExistsError:
                    pass
            inner = os.open(part, flags, dir_fd=folder)
            os.close(folder)
            folder = inner
        yield folder
    finally:
        os.close(folder)


def remove_from(folder: int, name: str) -> None:
    """Delete a file, or a folder and its contents, without following links."""
    if not stat.S_ISDIR(os.stat(name, dir_fd=folder, follow_symlinks=False).st_mode):
        os.unlink(name, dir_fd=folder)
        return
    for _, directories, files, inner in os.fwalk(name, topdown=False, dir_fd=folder):
        for entry in files:
            os.unlink(entry, dir_fd=inner)
        for entry in directories:
            is_link = stat.S_ISLNK(os.stat(entry, dir_fd=inner, follow_symlinks=False).st_mode)
            (os.unlink if is_link else os.rmdir)(entry, dir_fd=inner)
    os.rmdir(name, dir_fd=folder)


def authorize_volume(
    name: str, org_id: str, *, claim: bool = False, is_root: bool = False, require_claim: bool = False,
) -> None:
    root = volume_path(name)
    owner = Database.get_volume_owner(name)
    if owner is None and require_claim:
        raise HTTPException(status_code=403, detail="Volume ownership must be established before dispatch")
    if owner is None and root.exists():
        owner = "default-org"
    if owner is not None and owner != org_id and not is_root:
        raise HTTPException(status_code=403, detail="Volume belongs to another organization")
    if claim:
        # The database decides which organization won a concurrent first claim.
        owner = Database.claim_volume(name, owner or org_id)
        if owner != org_id and not is_root:
            raise HTTPException(status_code=403, detail="Volume belongs to another organization")


def authorize_volume_mounts(mounts: dict[str, Any], org_id: str, *, claim: bool = False) -> None:
    for mount in mounts.values():
        if not isinstance(mount, dict) or not isinstance(mount.get("name"), str):
            raise HTTPException(status_code=400, detail="Volume mounts require a volume name")
        authorize_volume(mount["name"], org_id, claim=claim, require_claim=not claim)
