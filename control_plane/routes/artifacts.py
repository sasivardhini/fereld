import os
import re
import hashlib
from pathlib import Path, PurePosixPath
import tempfile
from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import StreamingResponse
from ..storage import publish_file
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect
from pydantic import BaseModel, Field
from typing import Dict, Any
from ..database import Database
from ..auth import verify_api_key, require_role

router = APIRouter(prefix="/v1/artifacts", tags=["artifacts"])

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")

def _validate_sha256(sha256: str) -> str:
    clean = sha256.lower().strip()
    if not _SHA256_RE.match(clean):
        raise HTTPException(status_code=400, detail="Invalid SHA-256 digest format")
    return clean

ARTIFACTS_DIR = os.getenv("FERELD_ARTIFACTS_DIR", "/tmp/fereld_artifacts")
BLOBS_DIR = os.path.join(ARTIFACTS_DIR, "blobs")
os.makedirs(BLOBS_DIR, exist_ok=True)

def _open_verified_blob(sha: str, org_id: str):
    """Transfer ownership of the same descriptor whose content was verified."""
    blob = Database.get_artifact_blob(sha, org_id)
    if not blob:
        return None
    try:
        stream = (Path(BLOBS_DIR) / sha).open("rb")
    except (FileNotFoundError, IsADirectoryError):
        return None
    verified = False
    try:
        if os.fstat(stream.fileno()).st_size != blob["size_bytes"]:
            return None
        digest = hashlib.sha256()
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        if digest.hexdigest() != sha:
            return None
        stream.seek(0)
        verified = True
        return stream, blob
    finally:
        if not verified:
            stream.close()


def _verified_blob(sha: str, org_id: str):
    result = _open_verified_blob(sha, org_id)
    if result:
        stream, blob = result
        stream.close()
        return blob


class BlobResponse(StreamingResponse):
    def __init__(self, stream, size: int):
        self.stream = stream
        super().__init__(iter(lambda: stream.read(1024 * 1024), b""),
                         headers={"Content-Length": str(size)}, media_type="application/octet-stream")

    async def __call__(self, scope, receive, send):
        with self.stream:
            await super().__call__(scope, receive, send)


class ArtifactRegisterRequest(BaseModel):
    name: str
    version: str = "v1"
    manifest: Dict[str, Any] = Field(default_factory=dict) # filename -> {"sha256": "...", "size": 1234}
    total_bytes: int = 0

@router.post("/register")
async def register_artifact(req: ArtifactRegisterRequest, auth=Depends(verify_api_key)):
    org_id = auth["org_id"]
    if not req.version.strip() or req.version == "latest" or "/" in req.version:
        raise HTTPException(status_code=400, detail="Specify a concrete artifact version")
    canonical_manifest = {}
    total_bytes = 0
    verified = {}
    for filename, entry in req.manifest.items():
        path = PurePosixPath(filename)
        if not path.parts or path.is_absolute() or ".." in path.parts or '\\' in filename:
            raise HTTPException(status_code=400, detail="Artifact paths must be relative POSIX paths")
        if any(str(parent) in req.manifest for parent in path.parents):
            raise HTTPException(status_code=400, detail="A manifest file cannot also be a directory")
        if "\x00" in filename or str(path) != filename:
            raise HTTPException(status_code=400, detail="Artifact paths must be canonical")
        if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str):
            raise HTTPException(status_code=400, detail="Manifest entries require a SHA-256 digest")
        sha = _validate_sha256(entry["sha256"])
        if sha not in verified:
            verified[sha] = await run_in_threadpool(_verified_blob, sha, org_id)
        blob = verified[sha]
        if not blob:
            raise HTTPException(status_code=409, detail="Upload each referenced blob before registering the artifact")
        size = blob["size_bytes"]
        for field in ("size", "size_bytes"):
            if field in entry and (type(entry[field]) is not int or entry[field] != size):
                raise HTTPException(status_code=400, detail="Manifest size does not match stored blob")
        canonical_manifest[filename] = {**entry, "sha256": sha, "size_bytes": size}
        total_bytes += size
    # Never trust a client-supplied aggregate size.
    if not Database.save_artifact(req.name, req.version, canonical_manifest, total_bytes, org_id=org_id):
        raise HTTPException(status_code=409, detail="Artifact version already exists with different content")
    return {
        "status": "REGISTERED",
        "org_id": org_id,
        "name": req.name,
        "version": req.version,
        "total_bytes": total_bytes,
        "file_count": len(req.manifest)
    }

@router.get("/blobs/{sha256}/check")
async def check_blob_exists(sha256: str, auth: dict = Depends(require_role("read_only"))):
    sha_clean = _validate_sha256(sha256)
    existing = await run_in_threadpool(_verified_blob, sha_clean, auth["org_id"])
    if existing:
        return {"exists": True, "sha256": sha_clean, "size_bytes": existing["size_bytes"]}
    return {"exists": False, "sha256": sha_clean}

@router.post("/blobs/{sha256}")
async def upload_blob(sha256: str, request: Request, auth=Depends(verify_api_key)):
    sha_clean = _validate_sha256(sha256)
    blob_path = os.path.join(BLOBS_DIR, sha_clean)
    limit = int(os.getenv("FERELD_MAX_REQUEST_BYTES", str(32 * 1024 * 1024)))
    digest = hashlib.sha256()
    size_bytes = 0
    staged = None
    try:
        with tempfile.NamedTemporaryFile(dir=BLOBS_DIR, delete=False) as f:
            staged = Path(f.name)
            async for chunk in request.stream():
                size_bytes += len(chunk)
                if size_bytes > limit:
                    raise HTTPException(status_code=413, detail="Request payload too large")
                digest.update(chunk)
                f.write(chunk)

        actual_sha = digest.hexdigest()
        if actual_sha != sha_clean:
            raise HTTPException(status_code=400, detail="SHA256 checksum mismatch")

        existing = await run_in_threadpool(_verified_blob, sha_clean, auth["org_id"])
        if existing:
            return {
                "status": "EXISTS",
                "sha256": sha_clean,
                "deduplicated": True,
                "size_bytes": existing["size_bytes"],
            }
        await run_in_threadpool(publish_file, staged, blob_path)
    except ClientDisconnect:
        raise HTTPException(status_code=400, detail="Upload interrupted") from None
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)

    Database.save_artifact_blob(sha_clean, size_bytes, blob_path, auth["org_id"])
    return {
        "status": "UPLOADED",
        "sha256": sha_clean,
        "deduplicated": False,
        "size_bytes": size_bytes
    }

@router.get("/blobs/{sha256}")
async def get_blob(sha256: str, auth: dict = Depends(require_role("read_only"))):
    sha_clean = _validate_sha256(sha256)
    result = await run_in_threadpool(_open_verified_blob, sha_clean, auth["org_id"])
    if not result:
        raise HTTPException(status_code=404, detail="Blob not found")
    stream, blob = result
    return BlobResponse(stream, blob["size_bytes"])


@router.get("")
@router.get("/list")
async def list_artifacts(auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    return {
        "artifacts": Database.list_artifacts(org_id=org_id)
    }

@router.get("/{name}")
async def get_artifact_details(name: str, auth: dict = Depends(require_role("read_only"))):
    art = Database.get_artifact(name, "latest", org_id=auth["org_id"])
    if not art:
        raise HTTPException(status_code=404, detail=f"Artifact '{name}' not found")
    return art

@router.get("/{name}/{version}")
async def get_artifact_version(name: str, version: str, auth: dict = Depends(require_role("read_only"))):
    art = Database.get_artifact(name, version, org_id=auth["org_id"])
    if not art:
        raise HTTPException(status_code=404, detail=f"Artifact '{name}' (version {version}) not found")
    return art

@router.delete("/{name}/{version}")
async def delete_artifact_version(name: str, version: str, auth=Depends(verify_api_key)):
    if version == "latest":
        raise HTTPException(status_code=400, detail="Specify the exact version to delete")
    art = Database.get_artifact(name, version, org_id=auth["org_id"])
    if not art:
        raise HTTPException(status_code=404, detail=f"Artifact '{name}' (version {version}) not found")
    Database.delete_artifact(name, version, org_id=art.get("org_id"))
    return {"status": "DELETED", "name": name, "version": version}
