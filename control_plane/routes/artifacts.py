import os
import hashlib
from fastapi import APIRouter, HTTPException, UploadFile, File, Form, Depends, Request
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, List
from ..database import Database
from ..auth import verify_api_key

router = APIRouter(prefix="/v1/artifacts", tags=["artifacts"])

ARTIFACTS_DIR = os.getenv("OPENMODAL_ARTIFACTS_DIR", "/tmp/openmodal_artifacts")
BLOBS_DIR = os.path.join(ARTIFACTS_DIR, "blobs")
os.makedirs(BLOBS_DIR, exist_ok=True)

class ArtifactRegisterRequest(BaseModel):
    name: str
    version: str = "v1"
    manifest: Dict[str, Any] = Field(default_factory=dict) # filename -> {"sha256": "...", "size": 1234}
    total_bytes: int = 0

@router.post("/register")
async def register_artifact(req: ArtifactRegisterRequest, auth=Depends(verify_api_key)):
    Database.save_artifact(req.name, req.version, req.manifest, req.total_bytes)
    return {
        "status": "REGISTERED",
        "name": req.name,
        "version": req.version,
        "total_bytes": req.total_bytes,
        "file_count": len(req.manifest)
    }

@router.get("/blobs/{sha256}/check")
async def check_blob_exists(sha256: str):
    blob_path = os.path.join(BLOBS_DIR, sha256)
    existing = Database.get_artifact_blob(sha256)
    if existing and os.path.exists(blob_path):
        return {"exists": True, "sha256": sha256, "size_bytes": existing["size_bytes"]}
    return {"exists": False, "sha256": sha256}

@router.post("/blobs/{sha256}")
async def upload_blob(sha256: str, request: Request, auth=Depends(verify_api_key)):
    blob_path = os.path.join(BLOBS_DIR, sha256)
    data = await request.body()
    
    # Check deduplication
    existing = Database.get_artifact_blob(sha256)
    if existing and os.path.exists(blob_path):
        return {
            "status": "EXISTS",
            "sha256": sha256,
            "deduplicated": True,
            "size_bytes": existing["size_bytes"]
        }
    actual_sha = hashlib.sha256(data).hexdigest()
    if actual_sha != sha256:
        raise HTTPException(status_code=400, detail=f"SHA256 checksum mismatch: expected {sha256}, got {actual_sha}")

    with open(blob_path, "wb") as f:
        f.write(data)

    size_bytes = len(data)
    Database.save_artifact_blob(sha256, size_bytes, blob_path)
    return {
        "status": "UPLOADED",
        "sha256": sha256,
        "deduplicated": False,
        "size_bytes": size_bytes
    }

@router.get("/blobs/{sha256}")
async def get_blob(sha256: str):
    blob_path = os.path.join(BLOBS_DIR, sha256)
    if not os.path.exists(blob_path):
        raise HTTPException(status_code=404, detail="Blob not found")
    return FileResponse(blob_path, media_type="application/octet-stream")

@router.get("")
@router.get("/list")
async def list_artifacts():
    return {
        "artifacts": Database.list_artifacts()
    }

@router.get("/{name}")
async def get_artifact_details(name: str):
    art = Database.get_artifact(name, "latest")
    if not art:
        raise HTTPException(status_code=404, detail=f"Artifact '{name}' not found")
    return art

@router.get("/{name}/{version}")
async def get_artifact_version(name: str, version: str):
    art = Database.get_artifact(name, version)
    if not art:
        raise HTTPException(status_code=404, detail=f"Artifact '{name}' (version {version}) not found")
    return art

@router.delete("/{name}/{version}")
async def delete_artifact_version(name: str, version: str, auth=Depends(verify_api_key)):
    Database.delete_artifact(name, version)
    return {"status": "DELETED", "name": name, "version": version}
