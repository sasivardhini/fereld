from fastapi import APIRouter, Depends
from typing import Optional
from ..database import Database
from ..auth import require_role

router = APIRouter(prefix="/v1/telemetry", tags=["Compute Telemetry & Cost Metering"])

@router.get("/usage")
async def get_usage_summary(auth: dict = Depends(require_role("read_only"))):
    """
    Returns aggregated compute consumption metrics:
    - Total tasks executed
    - Total CPU cores & seconds
    - Total GPU seconds
    - Estimated self-hosted compute cost ($USD)
    - Estimated cloud savings ($USD saved vs AWS / Modal)
    - Per-app consumption breakdown
    """
    org_id = None if auth.get("is_root_admin") else auth.get("org_id", "default-org")
    summary = Database.get_compute_summary(org_id=org_id)
    return summary
