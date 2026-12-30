import os
import stat
from pathlib import Path
from starlette.requests import ClientDisconnect
from fastapi import APIRouter, HTTPException, Query, Request, Depends
from .file_response import OpenFileResponse
from ..auth import verify_api_key, require_role
from starlette.concurrency import run_in_threadpool
from ..storage import publish_file, staged_upload
from ..volume_access import authorize_volume, remove_from, volume_parent, volume_path

router = APIRouter()


def _get_vol_path(vol_name: str, subpath: str = "") -> Path:
    return volume_path(vol_name, subpath)


@router.get("/v1/volumes/{name}/ls")
async def list_volume_files(name: str, path: str = "", auth: dict = Depends(require_role("read_only"))):
    target_dir = _get_vol_path(name, path)
    authorize_volume(name, auth["org_id"], is_root=auth.get("is_root_admin") is True)
    entries = []
    try:
        with volume_parent(target_dir) as folder:
            directory = os.open(target_dir.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=folder)
        try:
            for entry in os.scandir(directory):
                is_dir = entry.is_dir()
                info = entry.stat(follow_symlinks=False)
                entries.append({
                    "name": entry.name,
                    "is_dir": is_dir,
                    "size_bytes": 0 if is_dir else info.st_size,
                    "modified_at": info.st_mtime,
                    "path": os.path.join(path, entry.name).replace("\\", "/")
                })
        finally:
            os.close(directory)
    except FileNotFoundError:
        return {"volume": name, "path": path, "files": []}
    except OSError:
        raise HTTPException(status_code=400, detail="This path is not a folder that can be listed") from None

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

    size = 0
    try:
        root = volume_path(name).parent
        root.mkdir(parents=True, exist_ok=True)
        with volume_parent(target_file, create=True) as folder, staged_upload(root) as f:
            staged = Path(f.name)
            async for chunk in request.stream():
                size += len(chunk)
                f.write(chunk)
            f.flush()
            # Preserve an existing file's access permissions across replacement.
            try:
                previous = os.stat(target_file.name, dir_fd=folder, follow_symlinks=False)
            except FileNotFoundError:
                previous = None
            if previous and stat.S_ISREG(previous.st_mode):
                os.chmod(staged, previous.st_mode & 0o777)
            await run_in_threadpool(publish_file, staged, target_file, folder)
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
        with volume_parent(target_file) as folder:
            # Without O_NONBLOCK, opening a pipe that a task left here would wait forever.
            descriptor = os.open(target_file.name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder)
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            os.close(descriptor)
            raise FileNotFoundError
        stream = os.fdopen(descriptor, "rb")
    except PermissionError:
        raise HTTPException(status_code=403, detail="The server may not read this file") from None
    except OSError:
        raise HTTPException(status_code=404, detail=f"File not found on volume '{name}': {path}") from None
    return OpenFileResponse(stream, filename=target_file.name)

@router.delete("/v1/volumes/{name}/file")
async def delete_volume_file(name: str, path: str = Query(...), auth: dict = Depends(verify_api_key)):
    target = _get_vol_path(name, path)
    authorize_volume(name, auth["org_id"], is_root=auth.get("is_root_admin") is True)
    try:
        with volume_parent(target) as folder:
            await run_in_threadpool(remove_from, folder, target.name)
    except (FileNotFoundError, NotADirectoryError):
        raise HTTPException(status_code=404, detail="File or directory not found") from None
    except OSError:
        raise HTTPException(status_code=500, detail="Failed to delete from the volume") from None
    return {"status": "deleted", "volume": name, "path": path}
