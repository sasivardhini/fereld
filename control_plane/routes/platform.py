from typing import Any, Dict, List, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..agent_platform import AgentPlatform, InferenceMeter
from ..auth import require_role, verify_api_key
from ..gpu_manager import GPUInventoryManager, build_skypilot_task_yaml
from ..observability import export_diagnostic_bundle

router = APIRouter(tags=["platform"])


class WorkspaceCreateReq(BaseModel):
    sandbox_id: Optional[str] = None
    ttl_seconds: float = 3600.0


class CheckpointReq(BaseModel):
    checkpoint: Dict[str, Any]


class ApprovalCreateReq(BaseModel):
    action_name: str
    payload: Dict[str, Any] = {}
    workspace_id: Optional[str] = None
    task_id: Optional[str] = None


class ApprovalResolveReq(BaseModel):
    approved: bool


class CloudPlanReq(BaseModel):
    provider: str = "aws"
    gpu_type: str = "A100"
    count: int = 1
    region: str = "us-east-1"
    use_spot: bool = True
    max_hourly_usd: float = 5.0
    estimated_hourly_usd: float = 1.5


@router.get("/v1/gpus")
async def list_gpus(worker_id: Optional[str] = None, auth: dict = Depends(require_role("read_only"))):
    return {"devices": GPUInventoryManager.list_devices(worker_id=worker_id)}


@router.post("/v1/cloud/plan")
async def plan_cloud_provision(req: CloudPlanReq, auth: dict = Depends(require_role("admin"))):
    try:
        return build_skypilot_task_yaml(
            provider=req.provider,
            gpu_type=req.gpu_type,
            count=req.count,
            region=req.region,
            use_spot=req.use_spot,
            max_hourly_usd=req.max_hourly_usd,
            estimated_hourly_usd=req.estimated_hourly_usd,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@router.get("/v1/inference/usage")
async def get_inference_usage(auth: dict = Depends(require_role("read_only"))):
    return InferenceMeter.get_usage_summary(auth.get("org_id", "default-org"))


@router.post("/v1/agents/workspaces")
async def create_workspace(req: WorkspaceCreateReq, auth: dict = Depends(verify_api_key)):
    return AgentPlatform.create_workspace(auth.get("org_id", "default-org"), req.sandbox_id, req.ttl_seconds)


@router.post("/v1/agents/workspaces/{workspace_id}/checkpoint")
async def save_workspace_checkpoint(workspace_id: str, req: CheckpointReq, auth: dict = Depends(verify_api_key)):
    try:
        return AgentPlatform.save_checkpoint(workspace_id, auth.get("org_id", "default-org"), req.checkpoint)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/v1/agents/workspaces/{workspace_id}/pause")
async def pause_workspace(workspace_id: str, auth: dict = Depends(verify_api_key)):
    try:
        return AgentPlatform.pause_workspace(workspace_id, auth.get("org_id", "default-org"))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/v1/agents/workspaces/{workspace_id}/resume")
async def resume_workspace(workspace_id: str, auth: dict = Depends(verify_api_key)):
    try:
        return AgentPlatform.resume_workspace(workspace_id, auth.get("org_id", "default-org"))
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.post("/v1/agents/approvals")
async def request_approval(req: ApprovalCreateReq, auth: dict = Depends(verify_api_key)):
    return AgentPlatform.request_approval(
        auth.get("org_id", "default-org"),
        req.action_name,
        req.payload,
        workspace_id=req.workspace_id,
        task_id=req.task_id,
    )


@router.post("/v1/agents/approvals/{gate_id}/resolve")
async def resolve_approval(gate_id: str, req: ApprovalResolveReq, auth: dict = Depends(require_role("admin"))):
    try:
        return AgentPlatform.resolve_approval(
            gate_id,
            auth.get("org_id", "default-org"),
            req.approved,
            actor_id=auth.get("key_id", "admin"),
        )
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))


@router.get("/v1/ops/diagnostics")
async def get_diagnostics(auth: dict = Depends(require_role("admin"))):
    return export_diagnostic_bundle()
