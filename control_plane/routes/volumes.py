import os
import shutil
import time
from fastapi import APIRouter, HTTPException, Query, Request, Depends
from fastapi.responses import FileResponse
from ..auth import verify_api_key, require_role, enforce_org_ownership
from ..database import Database

router = APIRouter()

VOLUMES_DIR = "/tmp/openmodal_volumes"


def _authorize_volume(volume_name: str, auth: dict, claim: bool = False) -> str:
    caller_org = auth.get("org_id", "default-org")
    owner = Database.get_volume_owner(volume_name)
    if owner:
        enforce_org_ownership(owner, auth, "Volume")
        return owner
    vol_root = _get_vol_path(volume_name)
    if os.path.exists(vol_root):
        enforce_org_ownership("default-org", auth, "Volume")
        if claim:
            Database.claim_volume(volume_name, org_id="default-org")
        return "default-org"
    if claim:
        return Database.claim_volume(volume_name, org_id=caller_org)
    return caller_org

def _get_vol_path(vol_name: str, subpath: str = "") -> str:
    root_vol_dir = os.path.abspath(VOLUMES_DIR)
    clean_vol = vol_name.strip()
    if not clean_vol or "/" in clean_vol or "\\" in clean_vol or ".." in clean_vol:
        raise HTTPException(status_code=400, detail="Invalid volume name")
    base = os.path.abspath(os.path.join(root_vol_dir, clean_vol))
    if not (base == root_vol_dir or base.startswith(root_vol_dir + os.sep)):
        raise HTTPException(status_code=400, detail="Invalid volume name traversal")
    if not subpath:
        return base
    target = os.path.abspath(os.path.join(base, subpath.lstrip("/")))
    if not (target == base or target.startswith(base + os.sep)):
        raise HTTPException(status_code=400, detail="Invalid volume path traversal")
    return target

@router.get("/v1/volumes/{name}/ls")
async def list_volume_files(name: str, path: str = "", auth: dict = Depends(require_role("read_only"))):
    target_dir = _get_vol_path(name, path)
    _authorize_volume(name, auth, claim=False)
    if not os.path.exists(target_dir):
        return {"volume": name, "path": path, "files": []}

    entries = []
    try:
        for entry in os.scandir(target_dir):
            is_dir = entry.is_dir()
            size = 0 if is_dir else entry.stat().st_size
            mtime = entry.stat().st_mtime
            entries.append({
                "name": entry.name,
                "is_dir": is_dir,
                "size_bytes": size,
                "modified_at": mtime,
                "path": os.path.join(path, entry.name).replace("\\", "/")
            })
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to scan volume: {e}")

    entries.sort(key=lambda x: (not x["is_dir"], x["name"]))
    return {"volume": name, "path": path, "files": entries}

@router.post("/v1/volumes/{name}/upload")
async def upload_volume_file(
    name: str,
    request: Request,
    path: str = Query(...),
    auth: dict = Depends(verify_api_key)
):
    target_file = _get_vol_path(name, path)
    _authorize_volume(name, auth, claim=True)
    os.makedirs(os.path.dirname(target_file), exist_ok=True)

    try:
        with open(target_file, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        return {
            "status": "success",
            "volume": name,
            "path": path,
            "size_bytes": os.path.getsize(target_file)
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write file to volume: {e}")

@router.get("/v1/volumes/{name}/download")
async def download_volume_file(name: str, path: str = Query(...), auth: dict = Depends(require_role("read_only"))):
    target_file = _get_vol_path(name, path)
    _authorize_volume(name, auth, claim=False)
    if not os.path.exists(target_file) or os.path.isdir(target_file):
        raise HTTPException(status_code=404, detail=f"File not found on volume '{name}': {path}")
    return FileResponse(target_file, filename=os.path.basename(target_file))

@router.delete("/v1/volumes/{name}/file")
async def delete_volume_file(name: str, path: str = Query(...), auth: dict = Depends(verify_api_key)):
    target = _get_vol_path(name, path)
    _authorize_volume(name, auth, claim=False)
    if not os.path.exists(target):
        raise HTTPException(status_code=404, detail="File or directory not found")

    if os.path.isdir(target):
        shutil.rmtree(target)
    else:
        os.remove(target)
    return {"status": "deleted", "volume": name, "path": path}
