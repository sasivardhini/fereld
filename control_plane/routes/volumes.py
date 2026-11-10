import os
import shutil
import time
from fastapi import APIRouter, HTTPException, Header, Query, Request
from fastapi.responses import FileResponse
from typing import Optional, List, Dict, Any

router = APIRouter()

API_KEY = "dev-secret-key"
VOLUMES_DIR = "/tmp/openmodal_volumes"

def _verify_auth(authorization: Optional[str]):
    token = ""
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ")[1]
    if token != API_KEY and token != "cluster-secret-token":
        raise HTTPException(status_code=401, detail="Unauthorized")

def _get_vol_path(vol_name: str, subpath: str = "") -> str:
    base = os.path.abspath(os.path.join(VOLUMES_DIR, vol_name))
    if not subpath:
        return base
    target = os.path.abspath(os.path.join(base, subpath.lstrip("/")))
    if not target.startswith(base):
        raise HTTPException(status_code=400, detail="Invalid volume path traversal")
    return target

@router.get("/v1/volumes/{name}/ls")
async def list_volume_files(name: str, path: str = "", authorization: Optional[str] = Header(None)):
    _verify_auth(authorization)
    target_dir = _get_vol_path(name, path)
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
    authorization: Optional[str] = Header(None)
):
    _verify_auth(authorization)
    target_file = _get_vol_path(name, path)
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
async def download_volume_file(name: str, path: str = Query(...), authorization: Optional[str] = Header(None)):
    _verify_auth(authorization)
    target_file = _get_vol_path(name, path)
    if not os.path.exists(target_file) or os.path.isdir(target_file):
        raise HTTPException(status_code=404, detail=f"File not found on volume '{name}': {path}")
    return FileResponse(target_file, filename=os.path.basename(target_file))

@router.delete("/v1/volumes/{name}/file")
async def delete_volume_file(name: str, path: str = Query(...), authorization: Optional[str] = Header(None)):
    _verify_auth(authorization)
    target = _get_vol_path(name, path)
    if not os.path.exists(target):
        raise HTTPException(status_code=404, detail="File or directory not found")

    if os.path.isdir(target):
        shutil.rmtree(target)
    else:
        os.remove(target)
    return {"status": "deleted", "volume": name, "path": path}
