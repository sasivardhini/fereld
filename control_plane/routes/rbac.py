from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from typing import Optional, List
from ..database import Database
from ..auth import verify_token, require_role

router = APIRouter(prefix="/v1", tags=["RBAC & Multi-Tenancy"])

class OrgCreateRequest(BaseModel):
    name: str

class KeyCreateRequest(BaseModel):
    name: str
    org_id: Optional[str] = "default-org"
    role: Optional[str] = "member"  # 'admin', 'member', 'read_only'

@router.get("/orgs")
async def list_orgs(auth: dict = Depends(require_role("read_only"))):
    return {"organizations": Database.list_organizations()}

@router.post("/orgs")
async def create_org(req: OrgCreateRequest, auth: dict = Depends(require_role("admin"))):
    try:
        org = Database.create_organization(req.name)
        return org
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to create organization: {str(e)}")

@router.get("/keys")
async def list_keys(org_id: Optional[str] = None, auth: dict = Depends(require_role("read_only"))):
    return {"keys": Database.list_api_keys(org_id)}

@router.post("/keys")
async def create_key(req: KeyCreateRequest, auth: dict = Depends(require_role("admin"))):
    if req.role not in ("admin", "member", "read_only"):
        raise HTTPException(status_code=400, detail="Invalid role. Must be 'admin', 'member', or 'read_only'")
    key = Database.create_api_key(name=req.name, org_id=req.org_id, role=req.role)
    return key

@router.delete("/keys/{key_id}")
async def revoke_key(key_id: str, auth: dict = Depends(require_role("admin"))):
    success = Database.revoke_api_key(key_id)
    if not success:
        raise HTTPException(status_code=404, detail="API Key not found")
    return {"status": "revoked", "key_id": key_id}
