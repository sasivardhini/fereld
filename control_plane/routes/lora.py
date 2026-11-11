import time
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from ..database import Database
from ..auth import verify_api_key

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
    rec = Database.save_lora_adapter(
        adapter_id=req.adapter_id,
        base_model=req.base_model,
        app_name=req.app_name,
        adapter_path=req.adapter_path,
        config_json=req.config_json,
        payload_b64=req.payload_b64,
    )
    return {
        "status": "REGISTERED",
        "adapter": rec
    }

@router.get("")
async def list_loras(base_model: Optional[str] = None, auth=Depends(verify_api_key)):
    adapters = Database.list_lora_adapters(base_model=base_model)
    return {"adapters": adapters}

@router.get("/{adapter_id}")
async def get_lora(adapter_id: str, auth=Depends(verify_api_key)):
    adapter = Database.get_lora_adapter(adapter_id)
    if not adapter:
        raise HTTPException(status_code=404, detail="LoRA adapter not found")
    return {"adapter": adapter}

