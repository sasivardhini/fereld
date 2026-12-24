from typing import Any, Dict, Optional
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from ..agent_platform import (
    AgentPlatform,
    BrowserSandboxRunner,
    InferenceEngineAdapter,
    InferenceMeter,
)
from ..durable_scheduler import PersistentWorkflowEngine
from ..auth import require_platform_operator, require_role
from ..gpu_manager import GPUInventoryManager
from ..observability import export_diagnostic_bundle

router = APIRouter(tags=["platform"])


class ApprovalCreateReq(BaseModel):
    action_name: str
    payload: Dict[str, Any] = {}
    workspace_id: Optional[str] = None
    task_id: Optional[str] = None


class ApprovalResolveReq(BaseModel):
    approved: bool


@router.get("/v1/gpus")
async def list_gpus(worker_id: Optional[str] = None, auth: dict = Depends(require_role("read_only"))):
    if worker_id is not None:
        require_platform_operator(auth)
    devices = GPUInventoryManager.list_devices(worker_id=worker_id)
    if auth.get("is_root_admin") is not True:
        # Workers are shared, so an organization sees which GPU types it can ask for, not the inventory.
        fields = ("name", "vram_total_mb", "mig_profile")
        types = {tuple(device[field] for field in fields) for device in devices}
        devices = [dict(zip(fields, gpu)) for gpu in sorted(types, key=str)]
    return {"devices": devices}


@router.get("/v1/inference/usage")
async def get_inference_usage(auth: dict = Depends(require_role("read_only"))):
    return InferenceMeter.get_usage_summary(auth.get("org_id", "default-org"))


@router.get("/v1/inference/engines")
async def get_inference_engines(auth: dict = Depends(require_role("read_only"))):
    return {"engines": InferenceEngineAdapter.probe_engines()}


@router.post("/v1/inference/chat/completions")
async def forward_inference_chat(payload: dict, auth: dict = Depends(require_role("member"))):
    import asyncio
    from fastapi.responses import StreamingResponse

    try:
        engine = str(payload.get("engine") or "vllm")
        body = {k: v for k, v in payload.items() if k != "engine"}
        org_id = auth.get("org_id", "default-org")
        if body.get("stream"):
            return StreamingResponse(
                InferenceEngineAdapter.stream_chat_completion(
                    org_id=org_id,
                    engine=engine,
                    request_body=body,
                ),
                media_type="text/event-stream",
            )
        return await asyncio.to_thread(
            InferenceEngineAdapter.forward_chat_completion,
            org_id=org_id,
            engine=engine,
            request_body=body,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        status_code = 502 if "Inference upstream" in str(exc) else 503
        raise HTTPException(status_code=status_code, detail=str(exc))


@router.post("/v1/agents/approvals")
async def request_approval(req: ApprovalCreateReq, auth: dict = Depends(require_role("member", allow_agent=True))):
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


class ApprovalConsumeReq(BaseModel):
    action_name: str
    payload: dict = {}
    approval_token: str


@router.post("/v1/agents/approvals/{gate_id}/consume")
async def consume_approval(gate_id: str, req: ApprovalConsumeReq, auth: dict = Depends(require_role("member"))):
    try:
        return AgentPlatform.consume_approval(
            gate_id=gate_id,
            org_id=auth.get("org_id", "default-org"),
            action_name=req.action_name,
            payload=req.payload,
            approval_token=req.approval_token,
        )
    except PermissionError as e:
        raise HTTPException(status_code=403, detail=str(e))


@router.get("/v1/ops/diagnostics")
async def get_diagnostics(auth: dict = Depends(require_role("admin"))):
    require_platform_operator(auth)
    return export_diagnostic_bundle()


@router.post("/v1/workflows/dag")
async def create_dag_workflow(payload: dict, auth: dict = Depends(require_role("member"))):
    try:
        if payload.get("use_temporal") or payload.get("require_temporal"):
            raise ValueError("Temporal workflow adapter has been removed; use Fereld workflows instead")
        return PersistentWorkflowEngine.create_run(
            org_id=auth["org_id"],
            workflow_name=payload["workflow_name"],
            steps=payload["steps"],
            payload=payload.get("payload"),
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))


@router.get("/v1/workflows/dag/{run_id}")
async def get_dag_workflow(run_id: str, auth: dict = Depends(require_role("viewer"))):
    run = PersistentWorkflowEngine.get_run(run_id, auth["org_id"])
    if not run:
        raise HTTPException(status_code=404, detail="Workflow run not found")
    return run


@router.post("/v1/agents/browser/session")
async def create_browser_session(payload: dict, auth: dict = Depends(require_role("member"))):
    import asyncio
    try:
        if payload.get("execute"):
            return await asyncio.to_thread(
                BrowserSandboxRunner.execute_session,
                org_id=auth["org_id"],
                workspace_id=payload.get("workspace_id", "default"),
                target_url=payload["target_url"],
                runtime=payload.get("runtime", "gvisor"),
                timeout_seconds=int(payload.get("timeout_seconds", 30)),
                selector=payload.get("selector"),
                allowed_domains=payload.get("allowed_domains"),
            )
        return BrowserSandboxRunner.create_session_spec(
            org_id=auth["org_id"],
            workspace_id=payload.get("workspace_id", "default"),
            target_url=payload["target_url"],
            runtime=payload.get("runtime", "gvisor"),
            timeout_seconds=int(payload.get("timeout_seconds", 120)),
            allowed_domains=payload.get("allowed_domains"),
        )
    except (KeyError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc))
