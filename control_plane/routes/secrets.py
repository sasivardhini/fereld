from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Dict, List, Optional
from ..database import Database
from ..auth import verify_api_key

router = APIRouter()

class SecretCreateRequest(BaseModel):
    name: str
    env_vars: Dict[str, str]

@router.post("/v1/secrets")
async def create_or_update_secret(req: SecretCreateRequest, auth: dict = Depends(verify_api_key)):
    Database.save_secret(req.name, req.env_vars)
    return {"status": "success", "secret_name": req.name, "keys": list(req.env_vars.keys())}

@router.get("/v1/secrets")
async def list_secrets(auth: dict = Depends(verify_api_key)):
    return {"secrets": Database.list_secrets()}

@router.get("/v1/secrets/{name}")
async def get_secret(name: str, auth: dict = Depends(verify_api_key)):
    env_vars = Database.get_secret(name)
    if not env_vars:
        raise HTTPException(status_code=404, detail="Secret not found")
    return {"secret_name": name, "env_vars": env_vars}

@router.delete("/v1/secrets/{name}")
async def delete_secret(name: str, auth: dict = Depends(verify_api_key)):
    deleted = Database.delete_secret(name)
    if not deleted:
        raise HTTPException(status_code=404, detail="Secret not found")
    return {"status": "deleted", "secret_name": name}
