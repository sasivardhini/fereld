"""Minimal unauthenticated probes: no tenant data or secrets are exposed."""
from contextlib import closing

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..database import get_db

router = APIRouter(tags=["health"])


@router.get("/health/live")
def live():
    return {"status": "ok"}


@router.get("/health/ready")
def ready():
    try:
        with closing(get_db()) as conn:
            conn.execute("SELECT 1 FROM tasks LIMIT 1").fetchone()
    except Exception:
        return JSONResponse(status_code=503, content={"status": "not_ready"})
    return {"status": "ready"}
