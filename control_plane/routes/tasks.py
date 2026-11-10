import uuid
import time
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, Header, Query
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, Union
from ..state import state, TaskRecord
from ..database import Database

router = APIRouter()

API_KEY = "dev-secret-key"

class TaskCreateRequest(BaseModel):
    app_name: str
    function_name: str
    image: str
    image_recipe: Optional[Dict[str, Any]] = None
    volumes: Dict[str, Any] = Field(default_factory=dict)
    gpu: Union[bool, str] = False
    timeout: int = 300
    keep_warm: int = 0
    payload_b64: str

@router.post("/v1/tasks")
async def create_task(req: TaskCreateRequest, authorization: Optional[str] = Header(None)):
    token = ""
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ")[1]

    if token != API_KEY:
        raise HTTPException(status_code=401, detail="Invalid API Key")

    # 1. Find suitable worker (supports string GPU names like '4090', 'A100')
    worker = state.find_available_worker(require_gpu=req.gpu)
    if not worker:
        if req.gpu:
            req_name = req.gpu if isinstance(req.gpu, str) else "any"
            raise HTTPException(
                status_code=503,
                detail=f"No worker nodes with GPU matching '{req_name}' available. Connect a matching GPU node first!"
            )
        else:
            raise HTTPException(
                status_code=503,
                detail="No active worker nodes connected. Run the OpenModal worker agent on a machine!"
            )

    task_id = str(uuid.uuid4())
    task = TaskRecord(
        task_id=task_id,
        app_name=req.app_name,
        function_name=req.function_name,
        image=req.image,
        image_recipe=req.image_recipe,
        volumes=req.volumes,
        gpu=req.gpu,
        timeout=req.timeout,
        keep_warm=req.keep_warm,
        payload_b64=req.payload_b64,
        status="RUNNING",
        worker_id=worker.worker_id,
        started_at=time.time()
    )

    state.tasks[task_id] = task
    Database.save_task(task.dict())
    worker.active_tasks += 1

    # 2. Forward execution order to the worker node over WebSocket
    ws = state.worker_sockets.get(worker.worker_id)
    if ws:
        await ws.send_json({
            "type": "RUN_TASK",
            "task_id": task_id,
            "app_name": req.app_name,
            "function_name": req.function_name,
            "image": req.image,
            "image_recipe": req.image_recipe,
            "volumes": req.volumes,
            "gpu": req.gpu,
            "timeout": req.timeout,
            "keep_warm": req.keep_warm,
            "payload_b64": req.payload_b64
        })

    return {
        "task_id": task_id,
        "worker_id": worker.worker_id,
        "status": "DISPATCHED"
    }

@router.get("/v1/tasks/{task_id}")
async def get_task(task_id: str):
    if task_id not in state.tasks:
        raise HTTPException(status_code=404, detail="Task not found")
    return state.tasks[task_id]

@router.websocket("/v1/tasks/{task_id}/stream")
async def stream_task_logs(websocket: WebSocket, task_id: str, token: str = Query(...)):
    if token != API_KEY:
        await websocket.close(code=4001, reason="Unauthorized")
        return

    await websocket.accept()

    if task_id not in state.client_subscribers:
        state.client_subscribers[task_id] = []
    state.client_subscribers[task_id].append(websocket)

    # Replay any logs already buffered
    if task_id in state.tasks:
        for past_log in state.tasks[task_id].logs:
            await websocket.send_json({"type": "log", "data": past_log})

        # Check if already finished
        if state.tasks[task_id].status == "COMPLETED":
            await websocket.send_json({
                "type": "done",
                "result_b64": state.tasks[task_id].result_b64
            })
            return
        elif state.tasks[task_id].status == "FAILED":
            await websocket.send_json({
                "type": "error",
                "error": state.tasks[task_id].error
            })
            return

    try:
        while True:
            await websocket.receive_text()
    except WebSocketDisconnect:
        if task_id in state.client_subscribers and websocket in state.client_subscribers[task_id]:
            state.client_subscribers[task_id].remove(websocket)
