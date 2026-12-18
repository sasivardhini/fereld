import os
import shutil
import uuid
from fastapi import APIRouter, HTTPException, Query, Request, Depends
from fastapi.responses import FileResponse
from starlette.requests import ClientDisconnect
from ..auth import verify_api_key, require_role
from ..volume_access import authorize_volume, volume_path

router = APIRouter()


def _get_vol_path(vol_name: str, subpath: str = "") -> str:
    return str(volume_path(vol_name, subpath))


@router.get("/v1/volumes/{name}/ls")
async def list_volume_files(name: str, path: str = "", auth: dict = Depends(require_role("read_only"))):
    target_dir = _get_vol_path(name, path)
    authorize_volume(name, auth["org_id"], is_root=auth.get("is_root_admin") is True)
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
    authorize_volume(name, auth["org_id"], claim=True, is_root=auth.get("is_root_admin") is True)
    os.makedirs(os.path.dirname(target_file), exist_ok=True)

    # Stage next to the target and rename on success, so an aborted or oversized upload never
    # leaves a truncated file (or clobbers the previous version) at the requested path.
    staged = f"{target_file}.upload-{uuid.uuid4().hex[:12]}"
    try:
        with open(staged, "wb") as f:
            async for chunk in request.stream():
                f.write(chunk)
        os.replace(staged, target_file)
        return {
            "status": "success",
            "volume": name,
            "path": path,
            "size_bytes": os.path.getsize(target_file)
        }
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="Upload aborted before the body was complete")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write file to volume: {e}")
    finally:
        if os.path.exists(staged):
            os.remove(staged)

@router.get("/v1/volumes/{name}/download")
async def download_volume_file(name: str, path: str = Query(...), auth: dict = Depends(require_role("read_only"))):
    target_file = _get_vol_path(name, path)
    authorize_volume(name, auth["org_id"], is_root=auth.get("is_root_admin") is True)
    if not os.path.exists(target_file) or os.path.isdir(target_file):
        raise HTTPException(status_code=404, detail=f"File not found on volume '{name}': {path}")
    return FileResponse(target_file, filename=os.path.basename(target_file))

@router.delete("/v1/volumes/{name}/file")
async def delete_volume_file(name: str, path: str = Query(...), auth: dict = Depends(verify_api_key)):
    target = _get_vol_path(name, path)
    authorize_volume(name, auth["org_id"], is_root=auth.get("is_root_admin") is True)
    if not os.path.exists(target):
        raise HTTPException(status_code=404, detail="File or directory not found")

    if os.path.isdir(target):
        shutil.rmtree(target)
    else:
        os.remove(target)
    return {"status": "deleted", "volume": name, "path": path}
