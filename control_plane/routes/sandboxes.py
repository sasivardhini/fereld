import logging
import uuid
import time
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field
from typing import Literal, Optional, List, Union
from ..database import Database
from ..state import state
from ..auth import verify_api_key, require_role, enforce_org_ownership

log = logging.getLogger("fereld.sandboxes")

router = APIRouter(prefix="/v1/sandboxes", tags=["sandboxes"])

class SandboxCreateRequest(BaseModel):
    image: str = "python:3.10-slim"
    app_name: str = "default-app"
    timeout: int = Field(default=600, ge=1, le=86400)
    cpu: float = Field(default=1.0, gt=0, le=64, allow_inf_nan=False)
    memory: str = Field(default="2GiB", pattern=r"^[1-9][0-9]*(?:MiB|GiB|Mi|Gi|m|g|M|G)$")
    allow_network: Optional[bool] = None
    runtime: Literal["docker", "gvisor"] = "docker"

class SandboxExecRequest(BaseModel):
    command: Union[str, List[str]]
    workdir: Optional[str] = None

@router.post("")
async def create_sandbox(req: SandboxCreateRequest, auth=Depends(verify_api_key)):
    if req.runtime == "gvisor" and req.allow_network is True:
        raise HTTPException(status_code=400, detail="gVisor preview requires network isolation")
    candidates = [w for w in state.workers.values() if req.runtime in w.sandbox_runtimes and w.worker_id in state.worker_sockets and w.active_tasks < w.max_containers]
    worker = min(candidates, key=lambda w: (w.active_tasks, w.ping_ms), default=None)
    if not worker:
        raise HTTPException(status_code=503, detail=f"No available worker supports the requested sandbox runtime {req.runtime!r}")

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
        "timeout": req.timeout,
        "runtime": req.runtime,
        "allow_network": req.allow_network if req.allow_network is not None else req.runtime == "docker",
    })

    resp = await state.await_sandbox_response(req_id, timeout=30.0)
    if not resp or resp.get("status") != "CREATED":
        err_msg = resp.get("error", "Unexpected sandbox boot response") if resp else "Worker timeout"
        raise HTTPException(status_code=500, detail=f"Failed to create sandbox: {err_msg}")

    if req.runtime == "gvisor" and resp.get("runtime") != "gvisor":
        await ws.send_json({"type": "TERMINATE_SANDBOX", "request_id": f"req-{uuid.uuid4().hex[:8]}", "sandbox_id": sandbox_id})
        raise HTTPException(status_code=502, detail="Worker did not confirm gVisor execution")

    sb_record = Database.save_sandbox(
        sandbox_id=sandbox_id,
        app_name=req.app_name,
        worker_id=worker.worker_id,
        image=req.image,
        status="RUNNING",
        timeout=req.timeout,
        cpu=req.cpu,
        memory=req.memory,
        org_id=auth.get("org_id", "default-org"),
        runtime=req.runtime,
    )
    return {
        "status": "RUNNING",
        "sandbox": sb_record
    }

async def _expire_sandbox_if_needed(sb: dict) -> dict:
    if (
        sb.get("status") == "RUNNING"
        and sb.get("timeout", 0) > 0
        and (sb.get("created_at", 0) + sb.get("timeout", 0)) <= time.time()
    ):
        worker_id = sb.get("worker_id")
        ws = state.worker_sockets.get(worker_id) if worker_id else None
        if ws:
            try:
                await ws.send_json({
                    "type": "TERMINATE_SANDBOX",
                    "request_id": f"ttl-{uuid.uuid4().hex[:8]}",
                    "sandbox_id": sb["sandbox_id"],
                })
            except Exception:
                log.warning("Could not send TERMINATE_SANDBOX for sandbox %s to worker %s", sb["sandbox_id"][:8], worker_id, exc_info=True)
        Database.update_sandbox_status(sb["sandbox_id"], "TERMINATED", terminated=True)
        sb = Database.get_sandbox(sb["sandbox_id"]) or sb
    return sb

@router.get("")
async def list_sandboxes(app_name: Optional[str] = None, auth=Depends(require_role("read_only"))):
    sandboxes = Database.list_sandboxes(app_name=app_name, org_id=auth.get("org_id", "default-org"))
    refreshed = [await _expire_sandbox_if_needed(sb) for sb in sandboxes]
    return {"sandboxes": refreshed}

@router.get("/{sandbox_id}")
async def get_sandbox(sandbox_id: str, auth=Depends(require_role("read_only"))):
    sb = Database.get_sandbox(sandbox_id)
    if not sb:
        raise HTTPException(status_code=404, detail="Sandbox not found")
    enforce_org_ownership(sb.get("org_id"), auth, "Sandbox")
    sb = await _expire_sandbox_if_needed(sb)
    return {"sandbox": sb}

@router.post("/{sandbox_id}/exec")
async def exec_sandbox(sandbox_id: str, req: SandboxExecRequest, auth=Depends(verify_api_key)):
    sb = Database.get_sandbox(sandbox_id)
    if not sb:
        raise HTTPException(status_code=404, detail="Active sandbox not found")
    enforce_org_ownership(sb.get("org_id"), auth, "Sandbox")
    sb = await _expire_sandbox_if_needed(sb)
    if sb["status"] != "RUNNING":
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
    enforce_org_ownership(sb.get("org_id"), auth, "Sandbox")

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
            log.warning("Could not terminate sandbox %s on worker %s", sandbox_id[:8], worker_id, exc_info=True)

    Database.update_sandbox_status(sandbox_id, "TERMINATED", terminated=True)
    return {"status": "TERMINATED", "sandbox_id": sandbox_id}

