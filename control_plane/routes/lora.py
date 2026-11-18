import time
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from ..database import Database
from ..auth import verify_api_key, require_role, enforce_org_ownership

router = APIRouter(prefix="/v1/lora", tags=["lora"])

class LoRARegisterRequest(BaseModel):
    adapter_id: str
    base_model: str
    app_name: str = "default-app"
    adapter_path: str = ""
    config_json: str = "{}"
    payload_b64: str = ""

@router.post("/register")
async def register_lora(req: LoRARegisterRequest, auth=Depends(verify_api_key)):
    existing = Database.get_lora_adapter(req.adapter_id)
    if existing:
        enforce_org_ownership(existing.get("org_id"), auth, "LoRA adapter")
    rec = Database.save_lora_adapter(
        adapter_id=req.adapter_id,
        base_model=req.base_model,
        app_name=req.app_name,
        adapter_path=req.adapter_path,
        config_json=req.config_json,
        payload_b64=req.payload_b64,
        org_id=auth.get("org_id", "default-org"),
    )
    return {
        "status": "REGISTERED",
        "adapter": rec
    }

@router.get("")
async def list_loras(base_model: Optional[str] = None, auth=Depends(require_role("read_only"))):
    adapters = Database.list_lora_adapters(base_model=base_model, org_id=auth.get("org_id", "default-org"))
    return {"adapters": adapters}

@router.get("/{adapter_id}")
async def get_lora(adapter_id: str, auth=Depends(require_role("read_only"))):
    adapter = Database.get_lora_adapter(adapter_id)
    if not adapter:
        raise HTTPException(status_code=404, detail="LoRA adapter not found")
    enforce_org_ownership(adapter.get("org_id"), auth, "LoRA adapter")
    return {"adapter": adapter}

