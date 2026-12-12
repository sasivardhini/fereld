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
    orgs = Database.list_organizations()
    if auth.get("is_root_admin"):
        return {"organizations": orgs}
    caller_org = auth.get("org_id", "default-org")
    return {"organizations": [o for o in orgs if o.get("org_id") == caller_org]}

@router.post("/orgs")
async def create_org(req: OrgCreateRequest, auth: dict = Depends(require_role("admin"))):
    if not auth.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required to create organizations")
    try:
        org = Database.create_organization(req.name)
        return org
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Failed to create organization: {str(e)}")

@router.get("/keys")
async def list_keys(org_id: Optional[str] = None, auth: dict = Depends(require_role("read_only"))):
    caller_org = auth.get("org_id", "default-org")
    target_org = org_id if auth.get("is_root_admin") else caller_org
    if org_id and not auth.get("is_root_admin") and org_id != caller_org:
        raise HTTPException(status_code=403, detail="Forbidden: Cannot list keys of another organization")
    return {"keys": Database.list_api_keys(target_org)}

@router.post("/keys")
async def create_key(req: KeyCreateRequest, auth: dict = Depends(require_role("admin"))):
    if req.role not in ("admin", "member", "read_only"):
        raise HTTPException(status_code=400, detail="Invalid role. Must be 'admin', 'member', or 'read_only'")
    caller_org = auth.get("org_id", "default-org")
    target_org = req.org_id or caller_org
    if not auth.get("is_root_admin") and target_org != caller_org:
        raise HTTPException(status_code=403, detail="Forbidden: Cannot create API keys for another organization")
    key = Database.create_api_key(name=req.name, org_id=target_org, role=req.role)
    return key

@router.delete("/keys/{key_id}")
async def revoke_key(key_id: str, auth: dict = Depends(require_role("admin"))):
    if not auth.get("is_root_admin"):
        caller_keys = {k["key_id"] for k in Database.list_api_keys(auth.get("org_id", "default-org"))}
        if key_id not in caller_keys:
            raise HTTPException(status_code=403, detail="Forbidden: API Key does not belong to your organization")
    success = Database.revoke_api_key(key_id)
    if not success:
        raise HTTPException(status_code=404, detail="API Key not found")
    return {"status": "revoked", "key_id": key_id}
