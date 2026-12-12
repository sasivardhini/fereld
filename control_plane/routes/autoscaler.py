from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from typing import Optional
from ..autoscaler import autoscaler
from ..auth import verify_api_key, require_role

router = APIRouter(prefix="/v1/autoscaler", tags=["autoscaler"])

class AutoscalerConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    scale_up_queue_threshold: Optional[int] = Field(default=None, ge=1)
    idle_timeout_seconds: Optional[float] = Field(default=None, gt=0, allow_inf_nan=False)
    max_cloud_workers: Optional[int] = Field(default=None, ge=1)

@router.get("/status")
async def get_autoscaler_status(key_info: dict = Depends(require_role("read_only"))):
    return autoscaler.get_status()

@router.post("/check")
async def trigger_scale_check(key_info: dict = Depends(require_role("admin"))):
    if not key_info.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required")
    if not autoscaler.is_provider_configured():
        return {
            "status": "disabled",
            "configured": False,
            "detail": "Cloud-bursting is disabled because no real cloud infrastructure provider is configured.",
            "new_worker_provisioned": None,
            "workers_reaped": [],
            "current_status": autoscaler.get_status(),
        }
    new_wid = await autoscaler.check_and_scale()
    reaped = await autoscaler.reap_idle_workers()
    return {
        "status": "unimplemented",
        "configured": True,
        "new_worker_provisioned": new_wid,
        "workers_reaped": reaped,
        "current_status": autoscaler.get_status()
    }

@router.post("/config")
async def configure_autoscaler(req: AutoscalerConfigRequest, key_info: dict = Depends(require_role("admin"))):
    if not key_info.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required")
    if req.enabled is True:
        raise HTTPException(
            status_code=501,
            detail="Cannot enable cloud bursting: no infrastructure provisioning adapter is implemented.",
        )
    if req.enabled is not None:
        autoscaler.enabled = req.enabled
    if req.scale_up_queue_threshold is not None:
        autoscaler.scale_up_queue_threshold = req.scale_up_queue_threshold
    if req.idle_timeout_seconds is not None:
        autoscaler.idle_timeout_seconds = req.idle_timeout_seconds
    if req.max_cloud_workers is not None:
        autoscaler.max_cloud_workers = req.max_cloud_workers
    return {"status": "configured", "current_config": autoscaler.get_status()}
