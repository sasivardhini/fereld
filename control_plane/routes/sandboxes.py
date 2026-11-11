import uuid
import time
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any, Union
from ..database import Database
from ..state import state
from ..auth import verify_api_key

router = APIRouter(prefix="/v1/sandboxes", tags=["sandboxes"])

class SandboxCreateRequest(BaseModel):
    image: str = "python:3.10-slim"
    app_name: str = "default-app"
    timeout: int = 600
    cpu: float = 1.0
    memory: str = "2GiB"

class SandboxExecRequest(BaseModel):
    command: Union[str, List[str]]
    workdir: Optional[str] = None

@router.post("")
async def create_sandbox(req: SandboxCreateRequest, auth=Depends(verify_api_key)):
    worker = state.find_available_worker()
    if not worker:
        raise HTTPException(status_code=503, detail="No worker nodes available to host sandbox")

    ws = state.worker_sockets.get(worker.worker_id)
    if not ws:
        raise HTTPException(status_code=503, detail="Worker socket disconnected")

    sandbox_id = f"sb-{uuid.uuid4().hex[:12]}"
    req_id = f"req-{uuid.uuid4().hex[:8]}"

    await ws.send_json({
        "type": "CREATE_SANDBOX",
        "request_id": req_id,
        "sandbox_id": sandbox_id,
        "image": req.image,
        "cpu": req.cpu,
        "memory": req.memory,
        "timeout": req.timeout
    })

    resp = await state.await_sandbox_response(req_id, timeout=30.0)
    if not resp or resp.get("status") == "ERROR":
        err_msg = resp.get("error", "Timeout waiting for sandbox boot") if resp else "Worker timeout"
        raise HTTPException(status_code=500, detail=f"Failed to create sandbox: {err_msg}")

    sb_record = Database.save_sandbox(
        sandbox_id=sandbox_id,
        app_name=req.app_name,
        worker_id=worker.worker_id,
        image=req.image,
        status="RUNNING",
        timeout=req.timeout,
        cpu=req.cpu,
        memory=req.memory
    )
    return {
        "status": "RUNNING",
        "sandbox": sb_record
    }

@router.get("")
async def list_sandboxes(app_name: Optional[str] = None, auth=Depends(verify_api_key)):
    return {"sandboxes": Database.list_sandboxes(app_name=app_name)}

@router.get("/{sandbox_id}")
async def get_sandbox(sandbox_id: str, auth=Depends(verify_api_key)):
    sb = Database.get_sandbox(sandbox_id)
    if not sb:
        raise HTTPException(status_code=404, detail="Sandbox not found")
    return {"sandbox": sb}

@router.post("/{sandbox_id}/exec")
async def exec_sandbox(sandbox_id: str, req: SandboxExecRequest, auth=Depends(verify_api_key)):
    sb = Database.get_sandbox(sandbox_id)
    if not sb or sb["status"] != "RUNNING":
        raise HTTPException(status_code=404, detail="Active sandbox not found")

    worker_id = sb["worker_id"]
    ws = state.worker_sockets.get(worker_id)
    if not ws:
        raise HTTPException(status_code=503, detail="Worker node hosting sandbox is disconnected")

    req_id = f"exec-{uuid.uuid4().hex[:8]}"
    await ws.send_json({
        "type": "EXEC_SANDBOX",
        "request_id": req_id,
        "sandbox_id": sandbox_id,
        "command": req.command,
        "workdir": req.workdir
    })

    resp = await state.await_sandbox_response(req_id, timeout=60.0)
    if not resp or resp.get("status") == "ERROR":
        err_msg = resp.get("error", "Execution timeout") if resp else "Execution timed out"
        raise HTTPException(status_code=500, detail=f"Sandbox exec failed: {err_msg}")

    return {
        "status": "COMPLETED",
        "sandbox_id": sandbox_id,
        "exit_code": resp.get("exit_code", 0),
        "stdout": resp.get("stdout", ""),
        "stderr": resp.get("stderr", "")
    }

@router.post("/{sandbox_id}/terminate")
async def terminate_sandbox(sandbox_id: str, auth=Depends(verify_api_key)):
    sb = Database.get_sandbox(sandbox_id)
    if not sb:
        raise HTTPException(status_code=404, detail="Sandbox not found")

    worker_id = sb["worker_id"]
    ws = state.worker_sockets.get(worker_id)
    if ws:
        req_id = f"term-{uuid.uuid4().hex[:8]}"
        try:
            await ws.send_json({
                "type": "TERMINATE_SANDBOX",
                "request_id": req_id,
                "sandbox_id": sandbox_id
            })
            await state.await_sandbox_response(req_id, timeout=5.0)
        except Exception:
            pass

    Database.update_sandbox_status(sandbox_id, "TERMINATED", terminated=True)
    return {"status": "TERMINATED", "sandbox_id": sandbox_id}

