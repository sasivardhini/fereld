import os
import shutil
import stat
from fastapi import APIRouter, HTTPException, Query, Request, Depends
from urllib.parse import quote
from fastapi.responses import StreamingResponse
from starlette.requests import ClientDisconnect
from ..atomic_io import AtomicFileWriter, is_partial_name, sweep_stale_partials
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
            if is_partial_name(entry.name):
                continue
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

    try:
        # Readers (API downloads and mounted containers) only ever see the complete old or new file.
        with AtomicFileWriter(target_file) as writer:
            size_bytes = 0
            async for chunk in request.stream():
                writer.write(chunk)
                size_bytes += len(chunk)
            writer.commit()
        sweep_stale_partials(os.path.dirname(target_file), os.path.basename(target_file))
        return {
            "status": "success",
            "volume": name,
            "path": path,
            "size_bytes": size_bytes
        }
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="Upload aborted before the body was complete")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to write file to volume: {e}")

@router.get("/v1/volumes/{name}/download")
async def download_volume_file(name: str, path: str = Query(...), auth: dict = Depends(require_role("read_only"))):
    target_file = _get_vol_path(name, path)
    authorize_volume(name, auth["org_id"], is_root=auth.get("is_root_admin") is True)
    try:
        # Stream from one open descriptor so a concurrent replacement cannot mix two versions.
        f = open(target_file, "rb")
    except (FileNotFoundError, IsADirectoryError, NotADirectoryError):
        raise HTTPException(status_code=404, detail=f"File not found on volume '{name}': {path}")
    st = os.fstat(f.fileno())
    if not stat.S_ISREG(st.st_mode):
        f.close()
        raise HTTPException(status_code=404, detail=f"File not found on volume '{name}': {path}")

    def _chunks():
        with f:
            while chunk := f.read(1024 * 1024):
                yield chunk

    filename = os.path.basename(target_file)
    quoted = quote(filename)
    disposition = f'attachment; filename="{filename}"' if quoted == filename else f"attachment; filename*=utf-8''{quoted}"
    return StreamingResponse(
        _chunks(),
        media_type="application/octet-stream",
        headers={"Content-Length": str(st.st_size), "Content-Disposition": disposition},
    )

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
