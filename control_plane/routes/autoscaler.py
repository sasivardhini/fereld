from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from typing import Optional
from ..autoscaler import autoscaler
from ..auth import require_role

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
    outcome = await autoscaler.check_and_scale()
    if outcome == "error":
        raise HTTPException(status_code=502, detail="Scale-out check failed. Inspect recent autoscaler events.")
    return {"status": outcome, "configured": True, "current_status": autoscaler.get_status()}


@router.post("/config")
async def configure_autoscaler(req: AutoscalerConfigRequest, key_info: dict = Depends(require_role("admin"))):
    if not key_info.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required")
    if req.enabled is True and not autoscaler.is_provider_configured():
        raise HTTPException(
            status_code=501,
            detail="Configure an AWS group, scale-out policy and region first.",
        )
    if req.idle_timeout_seconds is not None:
        raise HTTPException(status_code=422, detail="Scale-in requires operator-managed worker draining")
    if req.enabled is not None:
        autoscaler.enabled = req.enabled
    if req.scale_up_queue_threshold is not None:
        autoscaler.scale_up_queue_threshold = req.scale_up_queue_threshold
    if req.max_cloud_workers is not None:
        autoscaler.max_cloud_workers = req.max_cloud_workers
    return {"status": "configured", "current_config": autoscaler.get_status()}
