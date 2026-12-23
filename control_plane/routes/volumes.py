import os
import shutil
from pathlib import Path
from starlette.requests import ClientDisconnect
from fastapi import APIRouter, HTTPException, Query, Request, Depends
from .file_response import OpenFileResponse
from ..auth import verify_api_key, require_role
from starlette.concurrency import run_in_threadpool
from ..storage import publish_file, staged_upload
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

    size = 0
    try:
        with staged_upload(volume_path(name).parent) as f:
            staged = Path(f.name)
            async for chunk in request.stream():
                size += len(chunk)
                f.write(chunk)
            f.flush()
            # Preserve an existing file's access permissions across replacement.
            if os.path.isfile(target_file):
                os.chmod(staged, os.stat(target_file).st_mode & 0o777)
            await run_in_threadpool(publish_file, staged, target_file)
            return {"status": "success", "volume": name, "path": path, "size_bytes": size}
    except HTTPException:
        raise
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="Volume upload interrupted") from None
    except OSError:
        raise HTTPException(status_code=500, detail="Failed to write file to volume") from None

@router.head("/v1/volumes/{name}/download", include_in_schema=False)
@router.get("/v1/volumes/{name}/download")
def download_volume_file(name: str, path: str = Query(...), auth: dict = Depends(require_role("read_only"))):
    target_file = _get_vol_path(name, path)
    authorize_volume(name, auth["org_id"], is_root=auth.get("is_root_admin") is True)
    try:
        stream = open(target_file, "rb")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        raise HTTPException(status_code=404, detail=f"File not found on volume '{name}': {path}") from None
    return OpenFileResponse(stream, filename=os.path.basename(target_file))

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
