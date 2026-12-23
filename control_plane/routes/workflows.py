from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from typing import Literal, Optional
import time
from ..database import Database
from ..auth import verify_api_key, enforce_org_ownership

router = APIRouter(prefix="/v1/workflows", tags=["workflows"])

class WorkflowCreateRequest(BaseModel):
    workflow_id: str
    name: str
    app_name: str = "default"
    status: Literal["RUNNING"] = "RUNNING"
    created_at: float = Field(default_factory=time.time)

class WorkflowStepUpdateRequest(BaseModel):
    task_id: Optional[str] = None
    status: Literal["PENDING", "RUNNING", "COMPLETED", "FAILED"]
    duration_seconds: float = 0.0
    result_json: str = ""
    error: Optional[str] = None

class WorkflowCompleteRequest(BaseModel):
    status: Literal["COMPLETED", "FAILED"] = "COMPLETED"
    completed_at: float = Field(default_factory=time.time)

@router.post("")
async def create_workflow(req: WorkflowCreateRequest, key_info: dict = Depends(verify_api_key)):
    existing = Database.get_workflow(req.workflow_id)
    if existing:
        enforce_org_ownership(existing.get("org_id"), key_info, "Workflow")
    wf_data = req.model_dump()
    wf_data["org_id"] = key_info["org_id"]
    try:
        Database.save_workflow(wf_data)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "created", "org_id": wf_data["org_id"], "workflow_id": req.workflow_id}

@router.patch("/{workflow_id}/steps/{step_name}")
async def update_step(
    workflow_id: str,
    step_name: str,
    req: WorkflowStepUpdateRequest,
    key_info: dict = Depends(verify_api_key)
):
    wf = Database.get_workflow(workflow_id)
    if not wf:
        raise HTTPException(status_code=404, detail="Workflow not found")
    enforce_org_ownership(wf.get("org_id"), key_info, "Workflow")
    try:
        Database.update_workflow_step(
            workflow_id=workflow_id,
            step_name=step_name,
            task_id=req.task_id,
            status=req.status,
            duration_seconds=req.duration_seconds,
            result_json=req.result_json,
            error=req.error
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "updated", "workflow_id": workflow_id, "step_name": step_name}

@router.patch("/{workflow_id}/complete")
async def complete_workflow(
    workflow_id: str,
    req: WorkflowCompleteRequest,
    key_info: dict = Depends(verify_api_key)
):
    wf = Database.get_workflow(workflow_id)
    if not wf:
        raise HTTPException(status_code=404, detail="Workflow not found")
    enforce_org_ownership(wf.get("org_id"), key_info, "Workflow")
    try:
        Database.finish_workflow(workflow_id, wf["org_id"], req.status, req.completed_at)
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return {"status": "completed", "workflow_id": workflow_id}

@router.get("/{workflow_id}")
async def get_workflow(workflow_id: str, key_info: dict = Depends(verify_api_key)):
    wf = Database.get_workflow(workflow_id)
    if not wf:
        raise HTTPException(status_code=404, detail="Workflow not found")
    enforce_org_ownership(wf.get("org_id"), key_info, "Workflow")
    return wf

@router.post("/{workflow_id}/recover")
async def recover_workflow(workflow_id: str, key_info: dict = Depends(verify_api_key)):
    existing = Database.get_workflow(workflow_id)
    if not existing:
        raise HTTPException(status_code=404, detail="Workflow not found")
    enforce_org_ownership(existing.get("org_id"), key_info, "Workflow")
    wf = Database.recover_workflow(workflow_id)
    if not wf:
        raise HTTPException(status_code=404, detail="Workflow not found")
    return {"status": "RECOVERED", "workflow": wf}

@router.get("")
async def list_workflows(limit: int = 50, key_info: dict = Depends(verify_api_key)):
    return {"workflows": Database.list_workflows(limit=limit, org_id=key_info.get("org_id", "default-org"))}
