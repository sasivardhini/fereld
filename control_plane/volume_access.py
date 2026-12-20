"""Authorization for physical shared volumes used by API and task dispatch."""
from pathlib import Path
from typing import Any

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
