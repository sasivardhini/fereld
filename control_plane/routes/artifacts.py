import os
import re
import hashlib
import logging
from pathlib import PurePosixPath
from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Dict, Any
from ..database import Database
from ..auth import verify_api_key, require_role
from ..atomic_io import AtomicFileWriter

logger = logging.getLogger("fereld.artifacts")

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
_READ_CHUNK = 1024 * 1024


def _file_sha256(path: str) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while chunk := f.read(_READ_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _stored_blob_ok(path: str, sha256: str, size_bytes: int) -> bool:
    try:
        return os.path.getsize(path) == size_bytes and _file_sha256(path) == sha256
    except OSError:
        return False

class ArtifactRegisterRequest(BaseModel):
    name: str
    version: str = "v1"
    manifest: Dict[str, Any] = Field(default_factory=dict) # filename -> {"sha256": "...", "size": 1234}
    total_bytes: int = 0

@router.post("/register")
async def register_artifact(req: ArtifactRegisterRequest, auth=Depends(verify_api_key)):
    org_id = auth["org_id"]
    for filename, entry in req.manifest.items():
        path = PurePosixPath(filename)
        if not path.parts or path.is_absolute() or ".." in path.parts or '\\' in filename:
            raise HTTPException(status_code=400, detail="Artifact paths must be relative POSIX paths")
        if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str):
            raise HTTPException(status_code=400, detail="Manifest entries require a SHA-256 digest")
        sha = _validate_sha256(entry["sha256"])
        if not Database.get_artifact_blob(sha, org_id):
            raise HTTPException(status_code=409, detail="Upload each referenced blob before registering the artifact")
    # Published versions are immutable: the first writer of (org, name, version) wins, an identical
    # re-registration is an idempotent no-op, and any different manifest is rejected with 409.
    outcome = Database.save_artifact(req.name, req.version, req.manifest, req.total_bytes, org_id=org_id)
    if outcome == "conflict":
        raise HTTPException(
            status_code=409,
            detail=f"Artifact '{req.name}' version '{req.version}' is already published with a different manifest; "
                   "published versions are immutable, register a new version instead",
        )
    return {
        "status": "REGISTERED" if outcome == "created" else "UNCHANGED",
        "org_id": org_id,
        "name": req.name,
        "version": req.version,
        "total_bytes": req.total_bytes,
        "file_count": len(req.manifest)
    }

@router.get("/blobs/{sha256}/check")
async def check_blob_exists(sha256: str, auth: dict = Depends(require_role("read_only"))):
    sha_clean = _validate_sha256(sha256)
    blob_path = os.path.join(BLOBS_DIR, sha_clean)
    existing = Database.get_artifact_blob(sha_clean, auth["org_id"])
    if existing and os.path.isfile(blob_path) and os.path.getsize(blob_path) == existing["size_bytes"]:
        return {"exists": True, "sha256": sha_clean, "size_bytes": existing["size_bytes"]}
    return {"exists": False, "sha256": sha_clean}

@router.post("/blobs/{sha256}")
async def upload_blob(sha256: str, request: Request, auth=Depends(verify_api_key)):
    sha_clean = _validate_sha256(sha256)
    blob_path = os.path.join(BLOBS_DIR, sha_clean)
    data = await request.body()

    # Check deduplication; a stored copy that no longer matches its digest is rewritten below.
    existing = Database.get_artifact_blob(sha_clean, auth["org_id"])
    if existing and _stored_blob_ok(blob_path, sha_clean, existing["size_bytes"]):
        return {
            "status": "EXISTS",
            "sha256": sha_clean,
            "deduplicated": True,
            "size_bytes": existing["size_bytes"]
        }
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != sha_clean:
        raise HTTPException(status_code=400, detail=f"SHA256 checksum mismatch: expected {sha_clean}, got {actual_sha}")

    with AtomicFileWriter(blob_path) as writer:
        writer.write(data)
        writer.commit()

    size_bytes = len(data)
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
    blob_path = os.path.join(BLOBS_DIR, sha_clean)
    record = Database.get_artifact_blob(sha_clean, auth["org_id"])
    if not record:
        raise HTTPException(status_code=404, detail="Blob not found")
    try:
        f = open(blob_path, "rb")
    except (FileNotFoundError, IsADirectoryError):
        raise HTTPException(status_code=404, detail="Blob not found")
    size = os.fstat(f.fileno()).st_size
    if size != record["size_bytes"]:
        f.close()
        logger.error("Artifact blob %s has size %d, expected %d", sha_clean, size, record["size_bytes"])
        raise HTTPException(status_code=500, detail="Stored blob failed integrity verification; re-upload it")
    if size == 0 and sha_clean != hashlib.sha256(b"").hexdigest():
        f.close()
        raise HTTPException(status_code=500, detail="Stored blob failed integrity verification; re-upload it")

    def _verified_chunks():
        # Hash while streaming and hold back the final chunk until the digest matches, so a
        # corrupted blob never reaches the client as a complete response: the connection is cut instead.
        digest = hashlib.sha256()
        sent = 0
        with f:
            while True:
                chunk = f.read(min(_READ_CHUNK, size - sent))
                if not chunk:
                    break
                digest.update(chunk)
                if sent + len(chunk) >= size and digest.hexdigest() != sha_clean:
                    logger.error("Artifact blob %s failed SHA-256 verification during download", sha_clean)
                    raise RuntimeError(f"artifact blob {sha_clean} failed SHA-256 verification")
                sent += len(chunk)
                yield chunk
        if sent != size:
            raise RuntimeError(f"artifact blob {sha_clean} was truncated while streaming")

    return StreamingResponse(
        _verified_chunks(),
        media_type="application/octet-stream",
        headers={"Content-Length": str(size), "X-Fereld-SHA256": sha_clean},
    )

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
    art = Database.get_artifact(name, version, org_id=auth["org_id"])
    if not art:
        raise HTTPException(status_code=404, detail=f"Artifact '{name}' (version {version}) not found")
    Database.delete_artifact(name, version, org_id=art.get("org_id"))
    return {"status": "DELETED", "name": name, "version": version}
