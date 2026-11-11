from fastapi import APIRouter, Depends
from pydantic import BaseModel
from typing import Optional
from ..autoscaler import autoscaler
from ..auth import verify_api_key

router = APIRouter(prefix="/v1/autoscaler", tags=["autoscaler"])

class AutoscalerConfigRequest(BaseModel):
    enabled: Optional[bool] = None
    scale_up_queue_threshold: Optional[int] = None
    idle_timeout_seconds: Optional[float] = None
    max_cloud_workers: Optional[int] = None

@router.get("/status")
async def get_autoscaler_status(key_info: dict = Depends(verify_api_key)):
    return autoscaler.get_status()

@router.post("/check")
async def trigger_scale_check(key_info: dict = Depends(verify_api_key)):
    new_wid = await autoscaler.check_and_scale()
    reaped = await autoscaler.reap_idle_workers()
    return {
        "status": "ok",
        "new_worker_provisioned": new_wid,
        "workers_reaped": reaped,
        "current_status": autoscaler.get_status()
    }

@router.post("/config")
async def configure_autoscaler(req: AutoscalerConfigRequest, key_info: dict = Depends(verify_api_key)):
    if req.enabled is not None:
        autoscaler.enabled = req.enabled
    if req.scale_up_queue_threshold is not None:
        autoscaler.scale_up_queue_threshold = req.scale_up_queue_threshold
    if req.idle_timeout_seconds is not None:
        autoscaler.idle_timeout_seconds = req.idle_timeout_seconds
    if req.max_cloud_workers is not None:
        autoscaler.max_cloud_workers = req.max_cloud_workers
    return {"status": "configured", "current_config": autoscaler.get_status()}
