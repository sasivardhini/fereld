from contextlib import suppress
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from ..state import state
from ..auth import require_platform_operator, require_role
from ..security import AuditLog, WorkerIdentityManager

router = APIRouter(prefix="/v1/security", tags=["security"])


class EnrollmentTokenRequest(BaseModel):
    ttl_seconds: float = Field(300.0, ge=10, allow_inf_nan=False)
    max_uses: int = Field(1, ge=1, le=2147483647)


class WorkerEnrollRequest(BaseModel):
    enrollment_token: str
    worker_id: str
    cert_fingerprint: Optional[str] = None


@router.get("/audit-logs")
def get_audit_logs(limit: int = Query(100, ge=1, le=1000), auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    return {"org_id": org_id, "logs": AuditLog.list_logs(org_id=org_id, limit=limit)}


@router.get("/audit-logs/verify")
def verify_audit_chain(auth: dict = Depends(require_role("admin"))):
    return AuditLog.verify_chain()


@router.post("/workers/enroll-token")
async def create_worker_enrollment_token(req: EnrollmentTokenRequest, auth: dict = Depends(require_role("admin"))):
    require_platform_operator(auth)
    org_id = auth.get("org_id", "default-org")
    res = WorkerIdentityManager.mint_enrollment_token(
        org_id=org_id,
        created_by=auth.get("key_id", "admin"),
        ttl_seconds=req.ttl_seconds,
        max_uses=req.max_uses,
    )
    AuditLog.record(
        org_id=org_id,
        actor_id=auth.get("key_id", "admin"),
        actor_role=auth.get("role", "admin"),
        action="MINT_WORKER_ENROLLMENT_TOKEN",
        resource_type="worker_enrollment_token",
        status="ALLOWED",
    )
    return res


@router.delete("/workers/invitations/{invitation_id}")
async def revoke_invitation(invitation_id: str, auth: dict = Depends(require_role("admin"))):
    require_platform_operator(auth)
    org_id = auth["org_id"]
    if not WorkerIdentityManager.revoke_invitation(invitation_id, org_id):
        raise HTTPException(status_code=404, detail="Invitation not found")
    AuditLog.record(
        org_id=org_id, actor_id=auth["key_id"], actor_role=auth["role"],
        action="REVOKE_WORKER_INVITATION", resource_type="worker_enrollment_token",
        resource_id=invitation_id, status="ALLOWED",
    )
    return {"status": "REVOKED"}


@router.post("/workers/enroll")
async def enroll_worker(req: WorkerEnrollRequest):
    res = WorkerIdentityManager.enroll_worker(
        enrollment_token=req.enrollment_token,
        worker_id=req.worker_id,
        cert_fingerprint=req.cert_fingerprint,
    )
    if not res:
        raise HTTPException(status_code=401, detail="Invalid, expired, or exhausted worker enrollment token")
    AuditLog.record(
        org_id=res["org_id"],
        actor_id=req.worker_id,
        actor_role="worker",
        action="WORKER_ENROLL",
        resource_type="worker",
        resource_id=req.worker_id,
        status="ALLOWED",
    )
    return res


@router.post("/workers/{worker_id}/revoke")
async def revoke_worker(worker_id: str, auth: dict = Depends(require_role("admin"))):
    require_platform_operator(auth)
    ok = WorkerIdentityManager.revoke_worker(worker_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Worker identity not found")
    AuditLog.record(
        org_id=auth.get("org_id", "default-org"),
        actor_id=auth.get("key_id", "admin"),
        actor_role=auth.get("role", "admin"),
        action="WORKER_REVOKE",
        resource_type="worker",
        resource_id=worker_id,
        status="ALLOWED",
    )
    socket = state.worker_sockets.get(worker_id)
    if socket is not None:
        await state.unregister_worker(worker_id, reason="Worker identity revoked")
        with suppress(RuntimeError, OSError):
            await socket.close(code=4003, reason="Worker identity revoked")
    return {"status": "REVOKED", "worker_id": worker_id}
