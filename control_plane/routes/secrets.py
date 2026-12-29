from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Dict
from ..database import Database
from ..auth import verify_api_key, require_role

router = APIRouter()

class SecretCreateRequest(BaseModel):
    name: str
    env_vars: Dict[str, str]

@router.post("/v1/secrets")
async def create_or_update_secret(req: SecretCreateRequest, auth: dict = Depends(verify_api_key)):
    org_id = auth.get("org_id", "default-org")
    Database.save_secret(req.name, req.env_vars, org_id=org_id)
    return {"status": "success", "org_id": org_id, "secret_name": req.name, "keys": list(req.env_vars.keys())}

@router.get("/v1/secrets")
async def list_secrets(auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    return {"secrets": Database.list_secrets(org_id=org_id)}

@router.get("/v1/secrets/{name}")
async def get_secret(name: str, auth: dict = Depends(require_role("admin"))):
    """Return the values. Members can attach a secret to their tasks without reading it here."""
    org_id = auth.get("org_id", "default-org")
    env_vars = Database.get_secret(name, org_id=org_id)
    if env_vars is None:
        raise HTTPException(status_code=404, detail="Secret not found")
    return {"org_id": org_id, "secret_name": name, "env_vars": env_vars}

@router.delete("/v1/secrets/{name}")
async def delete_secret(name: str, auth: dict = Depends(verify_api_key)):
    org_id = auth.get("org_id", "default-org")
    deleted = Database.delete_secret(name, org_id=org_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Secret not found")
    return {"status": "deleted", "org_id": org_id, "secret_name": name}
