from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, Union
import time
from ..database import Database
from ..volume_access import authorize_volume_mounts
from ..auth import verify_api_key, require_role, enforce_org_ownership
from ..scheduler import next_cron_time

router = APIRouter(prefix="/v1/cron")

class CronRegisterRequest(BaseModel):
    app_name: str
    function_name: str
    schedule_type: str  # 'CRON' or 'PERIOD'
    schedule_expr: str  # '*/5 * * * *' or seconds '30'
    image: str
    image_recipe: Optional[Dict[str, Any]] = None
    volumes: Dict[str, Any] = Field(default_factory=dict)
    gpu: Union[bool, int, str] = False
    timeout: int = 300
    payload_b64: str

@router.post("/register")
async def register_cron_job(req: CronRegisterRequest, auth: dict = Depends(verify_api_key)):
    now = time.time()
    if req.schedule_type == "PERIOD":
        try:
            period_s = float(req.schedule_expr)
            if period_s <= 0:
                raise ValueError("Period must be > 0")
            next_run = now + period_s
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"Invalid period schedule '{req.schedule_expr}': {e}")
    else:
        try:
            next_run = next_cron_time(req.schedule_expr, after_ts=now)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"Invalid cron expression '{req.schedule_expr}': {e}")

    job_key = f"{req.app_name}/{req.function_name}"
    existing = Database.get_cron_job(job_key)
    if existing:
        enforce_org_ownership(existing.get("org_id"), auth, "Cron job")

    authorize_volume_mounts(req.volumes, auth["org_id"], claim=True)

    job_data = {
        "job_key": job_key,
        "org_id": auth.get("org_id", "default-org"),
        "app_name": req.app_name,
        "function_name": req.function_name,
        "schedule_type": req.schedule_type,
        "schedule_expr": req.schedule_expr,
        "image": req.image,
        "image_recipe": req.image_recipe,
        "volumes": req.volumes,
        "gpu": req.gpu,
        "timeout": req.timeout,
        "payload_b64": req.payload_b64,
        "last_run_at": None,
        "next_run_at": next_run,
        "total_runs": 0,
        "is_active": True
    }
    Database.save_cron_job(job_data)
    return {
        "status": "REGISTERED",
        "job_key": job_key,
        "next_run_at": next_run
    }

@router.get("/list")
async def list_cron_jobs(auth: dict = Depends(require_role("read_only"))):
    jobs = Database.load_cron_jobs(org_id=auth.get("org_id", "default-org"))
    return {"jobs": jobs}

@router.delete("/{app_name}/{function_name}")
async def delete_cron_job(app_name: str, function_name: str, auth: dict = Depends(verify_api_key)):
    caller_org = auth.get("org_id", "default-org")
    existing = Database.get_cron_job(f"{caller_org}/{app_name}/{function_name}") or Database.get_cron_job(f"{app_name}/{function_name}")
    if not existing:
        raise HTTPException(status_code=404, detail="Cron job not found")
    enforce_org_ownership(existing.get("org_id"), auth, "Cron job")
    Database.delete_cron_job(existing["job_key"])
    return {"status": "DELETED", "job_key": existing["job_key"]}

