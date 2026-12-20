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
    unavailable = JSONResponse(status_code=503, content={"status": "not_ready"})
    if HACoordinator.is_draining():
        return unavailable
    try:
        with closing(get_db()) as conn:
            if conn.is_postgres:
                mode = conn.execute("SHOW transaction_read_only").fetchone()
                if mode["transaction_read_only"] != "off":
                    return unavailable
            conn.execute("SELECT 1 FROM tasks LIMIT 1").fetchone()
    except Exception:
        return unavailable
    return {"status": "ready"}
