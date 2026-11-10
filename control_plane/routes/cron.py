from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, List
import time
from ..database import Database

router = APIRouter(prefix="/v1/cron")

class CronRegisterRequest(BaseModel):
    app_name: str
    function_name: str
    schedule_type: str  # 'CRON' or 'PERIOD'
    schedule_expr: str  # '*/5 * * * *' or seconds '30'
    image: str
    image_recipe: Optional[Dict[str, Any]] = None
    volumes: Dict[str, Any] = Field(default_factory=dict)
    gpu: bool = False
    timeout: int = 300
    payload_b64: str

@router.post("/register")
async def register_cron_job(req: CronRegisterRequest):
    now = time.time()
    next_run = now + (float(req.schedule_expr) if req.schedule_type == "PERIOD" else 60)

    job_data = {
        "job_key": f"{req.app_name}/{req.function_name}",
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
        "job_key": f"{req.app_name}/{req.function_name}",
        "next_run_at": next_run
    }

@router.get("/list")
async def list_cron_jobs():
    jobs = Database.load_cron_jobs()
    return {"jobs": jobs}

