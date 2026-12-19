"""Minimal unauthenticated probes: no tenant data or secrets are exposed."""
from contextlib import closing

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..database import get_db
from ..ha_coordinator import HACoordinator

router = APIRouter(tags=["health"])


@router.get("/health/live")
def live():
    return {"status": "ok"}


@router.get("/health/ready")
def ready():
    # A draining replica (POST /v1/cluster/ha/drain) stays live but reports not ready, so load
    # balancers stop sending it new work before a rolling upgrade.
    if HACoordinator.is_draining():
        return JSONResponse(status_code=503, content={"status": "draining"})
    try:
        with closing(get_db()) as conn:
            conn.execute("SELECT 1 FROM tasks LIMIT 1").fetchone()
    except Exception:
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    return {"status": "ready"}
