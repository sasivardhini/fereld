import asyncio
import uuid
import time
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, Depends, Query
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, Union, List
from ..state import state, TaskRecord
from ..database import Database
from ..auth import verify_api_key, require_role, verify_ws_token

router = APIRouter()

class TaskCreateRequest(BaseModel):
    app_name: str
    function_name: str
    image: str
    image_recipe: Optional[Dict[str, Any]] = None
    volumes: Dict[str, Any] = Field(default_factory=dict)
    gpu: Union[bool, str] = False
    cpu: Optional[float] = None
    memory: Optional[str] = None
    retries: int = 0
    retry_backoff: float = 2.0
    concurrency_limit: Optional[int] = None
    timeout: int = 300
    keep_warm: int = 0
    ports: Optional[List[int]] = None
    secrets: Optional[List[Dict[str, Any]]] = None
    mounts: Optional[List[Dict[str, Any]]] = None
    region: Optional[str] = None
    sandbox: str = "docker"
    payload_b64: str

@router.post("/v1/tasks")
async def create_task(req: TaskCreateRequest, key_info: dict = Depends(verify_api_key)):
    # Resolve Secrets
    resolved_env = {}
    if req.secrets:
        for s in req.secrets:
            if isinstance(s, dict):
                if s.get("name"):
                    sec_vars = Database.get_secret(s["name"])
                    if sec_vars:
                        resolved_env.update(sec_vars)
                if s.get("env_vars") and isinstance(s["env_vars"], dict):
                    resolved_env.update(s["env_vars"])

    task_id = str(uuid.uuid4())

    # Check per-function concurrency limit
    if req.concurrency_limit:
        running_cnt = state.get_active_function_count(req.app_name, req.function_name)
        if running_cnt >= req.concurrency_limit:
            task = TaskRecord(
                task_id=task_id,
                app_name=req.app_name,
                function_name=req.function_name,
                image=req.image,
                image_recipe=req.image_recipe,
                volumes=req.volumes,
                gpu=req.gpu,
                cpu=req.cpu,
                memory=req.memory,
                retries=req.retries,
                retries_remaining=req.retries,
                retry_backoff=req.retry_backoff,
                retry_count=0,
                concurrency_limit=req.concurrency_limit,
                timeout=req.timeout,
                keep_warm=req.keep_warm,
                mounts=req.mounts or [],
                env=resolved_env,
                region=req.region,
                sandbox=req.sandbox,
                payload_b64=req.payload_b64,
                status="QUEUED",
                worker_id=None
            )
            state.tasks[task_id] = task
            Database.save_task(task.dict())
            state.pending_queue.append(task_id)
            print(f"⏳ [Concurrency Throttled] Function {req.app_name}.{req.function_name} reached limit ({running_cnt}/{req.concurrency_limit}). Task {task_id[:8]} queued.")
            return {
                "task_id": task_id,
                "worker_id": "queued",
                "status": "QUEUED"
            }

    # 1. Find suitable worker
    worker = state.find_available_worker(require_gpu=req.gpu, require_region=req.region)

    if not worker:
        # Check if there are ANY matching workers regardless of capacity
        has_any_match = False
        for w in state.workers.values():
            if req.region and w.region.lower() != req.region.lower():
                continue
            if req.gpu:
                if isinstance(req.gpu, str) and req.gpu.lower() not in ("true", "1", "yes"):
                    if any(req.gpu.lower() in (g.get("name") or "").lower() for g in w.gpus):
                        has_any_match = True
                        break
                elif len(w.gpus) > 0:
                    has_any_match = True
                    break
            else:
                has_any_match = True
                break

        if not has_any_match:
            if req.region:
                raise HTTPException(
                    status_code=503,
                    detail=f"No worker nodes available in region '{req.region}'. Connect a worker in this region first!"
                )
            req_name = req.gpu if isinstance(req.gpu, str) else "any"
            if req.gpu:
                raise HTTPException(
                    status_code=503,
                    detail=f"No worker nodes with GPU matching '{req_name}' available. Connect a matching GPU node first!"
                )
            else:
                raise HTTPException(
                    status_code=503,
                    detail="No active worker nodes connected. Run the OpenModal worker agent on a machine!"
                )

        # Worker exists but is currently at max capacity -> Buffer into queue!
        task = TaskRecord(
            task_id=task_id,
            app_name=req.app_name,
            function_name=req.function_name,
            image=req.image,
            image_recipe=req.image_recipe,
            volumes=req.volumes,
            gpu=req.gpu,
            cpu=req.cpu,
            memory=req.memory,
            retries=req.retries,
            retries_remaining=req.retries,
            retry_backoff=req.retry_backoff,
            retry_count=0,
            concurrency_limit=req.concurrency_limit,
            timeout=req.timeout,
            keep_warm=req.keep_warm,
            mounts=req.mounts or [],
            env=resolved_env,
            region=req.region,
            sandbox=req.sandbox,
            payload_b64=req.payload_b64,
            status="QUEUED",
            worker_id=None
        )
        state.tasks[task_id] = task
        Database.save_task(task.dict())
        state.pending_queue.append(task_id)
        print(f"⏳ [Queue Buffered] All workers at capacity. Task {task_id[:8]} queued in position #{len(state.pending_queue)}")

        return {
            "task_id": task_id,
            "worker_id": "queued",
            "status": "QUEUED"
        }

    # Worker is immediately available
    task = TaskRecord(
        task_id=task_id,
        app_name=req.app_name,
        function_name=req.function_name,
        image=req.image,
        image_recipe=req.image_recipe,
        volumes=req.volumes,
        gpu=req.gpu,
        cpu=req.cpu,
        memory=req.memory,
        retries=req.retries,
        retries_remaining=req.retries,
        retry_backoff=req.retry_backoff,
        retry_count=0,
        concurrency_limit=req.concurrency_limit,
        timeout=req.timeout,
        keep_warm=req.keep_warm,
        mounts=req.mounts or [],
        env=resolved_env,
        region=req.region,
        sandbox=req.sandbox,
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
    dispatch_ok = False
    if ws:
        try:
            await ws.send_json({
                "type": "RUN_TASK",
                "task_id": task_id,
                "app_name": req.app_name,
                "function_name": req.function_name,
                "image": req.image,
                "image_recipe": req.image_recipe,
                "volumes": req.volumes,
                "gpu": req.gpu,
                "cpu": req.cpu,
                "memory": req.memory,
                "timeout": req.timeout,
                "keep_warm": req.keep_warm,
                "ports": req.ports or [],
                "env": resolved_env,
                "mounts": req.mounts or [],
                "region": req.region,
                "sandbox": req.sandbox,
                "payload_b64": req.payload_b64
            })
            dispatch_ok = True
        except Exception:
            dispatch_ok = False

    if not dispatch_ok:
        worker.active_tasks = max(0, worker.active_tasks - 1)
        task.status = "QUEUED"
        task.worker_id = None
        Database.save_task(task.dict())
        state.pending_queue.append(task_id)
        return {
            "task_id": task_id,
            "worker_id": "queued",
            "status": "QUEUED"
        }

    return {
        "task_id": task_id,
        "worker_id": worker.worker_id,
        "status": "DISPATCHED"
    }

@router.get("/api/ps")
async def get_active_tasks(auth: dict = Depends(require_role("read_only"))):
    active = []
    now = time.time()
    for t in state.tasks.values():
        if t.status in ("RUNNING", "QUEUED"):
            active.append({
                "task_id": t.task_id,
                "app_name": t.app_name,
                "function_name": t.function_name,
                "status": t.status,
                "worker_id": t.worker_id or "queued",
                "cpu": t.cpu,
                "memory": t.memory,
                "gpu": t.gpu,
                "uptime_seconds": round(now - t.started_at, 1) if t.started_at else 0
            })
    return {"active_tasks": active}

def _find_task(task_id: str) -> Optional[TaskRecord]:
    if task_id in state.tasks:
        return state.tasks[task_id]
    for tid, t in state.tasks.items():
        if tid.startswith(task_id):
            return t

    # Query SQLite database for prefix match
    try:
        from ..database import get_db
        conn = get_db()
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM tasks WHERE task_id LIKE ? || '%' ORDER BY created_at DESC LIMIT 1", (task_id,))
        row = cursor.fetchone()
        conn.close()
        if row:
            import json
            return TaskRecord(
                task_id=row["task_id"],
                app_name=row["app_name"] or "default",
                function_name=row["function_name"] or "default",
                image=row["image"] or "python:3.10-slim",
                status=row["status"] or "UNKNOWN",
                logs=json.loads(row["logs"]) if row["logs"] else [],
                error=row["error"]
            )
    except Exception:
        pass
    return None

@router.get("/v1/tasks/{task_id}/logs")
async def get_task_logs(task_id: str, auth: dict = Depends(require_role("read_only"))):
    task = _find_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {
        "task_id": task.task_id,
        "status": task.status,
        "logs": task.logs,
        "error": task.error
    }

@router.post("/v1/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, auth: dict = Depends(verify_api_key)):
    task = _find_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    if task.status in ("COMPLETED", "FAILED", "CANCELED"):
        return {"status": "already_finished", "task_id": task.task_id, "current_status": task.status}

    async with state.lock:
        if task.status == "QUEUED":
            if task.task_id in state.pending_queue:
                state.pending_queue.remove(task.task_id)
            task.status = "CANCELED"
            task.completed_at = time.time()
            task.error = "Canceled by user"
            Database.save_task(task.dict())
        elif task.status == "RUNNING":
            task.status = "CANCELED"
            task.completed_at = time.time()
            task.error = "Canceled by user"
            if task.worker_id and task.worker_id in state.workers:
                state.workers[task.worker_id].active_tasks = max(0, state.workers[task.worker_id].active_tasks - 1)
                ws = state.worker_sockets.get(task.worker_id)
                if ws:
                    try:
                        await ws.send_json({"type": "CANCEL_TASK", "task_id": task.task_id})
                    except Exception:
                        pass
            Database.save_task(task.dict())

    # Trigger wait event if any
    if task.task_id in state.task_wait_events:
        state.task_wait_events[task.task_id].set()

    # Notify any websocket stream subscribers
    subscribers = state.client_subscribers.get(task.task_id, [])
    for sub in subscribers:
        try:
            await sub.send_json({"type": "error", "error": "Task was canceled by user"})
        except Exception:
            pass

    asyncio.create_task(state.dispatch_next_pending())
    return {"status": "canceled", "task_id": task.task_id}

@router.get("/v1/tasks/{task_id}")
async def get_task(task_id: str, auth: dict = Depends(require_role("read_only"))):
    task = _find_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task

class DebugEvalRequest(BaseModel):
    expression: str
    frame_index: int = -1

@router.get("/v1/tasks/{task_id}/debug")
async def get_task_debug_context(task_id: str, auth: dict = Depends(require_role("read_only"))):
    task = _find_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return {
        "task_id": task.task_id,
        "status": task.status,
        "error": task.error,
        "debug_context": task.debug_context,
    }

@router.post("/v1/tasks/{task_id}/debug/eval")
async def eval_in_task_debug(task_id: str, req: DebugEvalRequest, auth: dict = Depends(verify_api_key)):
    task = _find_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")

    ws = state.worker_sockets.get(task.worker_id) if task.worker_id else None
    if ws:
        req_id = f"dbg-{uuid.uuid4().hex[:8]}"
        await ws.send_json({
            "type": "DEBUG_EVAL",
            "request_id": req_id,
            "task_id": task.task_id,
            "expression": req.expression,
            "frame_index": req.frame_index,
        })
        resp = await state.await_debug_response(req_id, timeout=15.0)
        if resp and resp.get("status") == "OK":
            return resp

    # Fallback: read-only inspect against captured frame locals from debug_context
    dbg = task.debug_context or {}
    frames = dbg.get("frames") or []
    if not frames:
        raise HTTPException(status_code=404, detail="No debug context available for this task")
    try:
        frame = frames[req.frame_index]
    except IndexError:
        frame = frames[-1]
    expr = req.expression.strip()
    locals_map = frame.get("locals") or {}
    if expr in locals_map:
        return {"status": "OK", "source": "captured_locals", "result": locals_map[expr]}
    if expr == "locals()":
        return {"status": "OK", "source": "captured_locals", "result": locals_map}
    raise HTTPException(status_code=400, detail=f"Live container not held; variable '{expr}' not in captured locals")

@router.post("/v1/tasks/{task_id}/debug/release")
async def release_task_debug(task_id: str, auth: dict = Depends(verify_api_key)):
    task = _find_task(task_id)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    ws = state.worker_sockets.get(task.worker_id) if task.worker_id else None
    if ws:
        try:
            await ws.send_json({"type": "DEBUG_RELEASE", "task_id": task.task_id})
        except Exception:
            pass
    return {"status": "RELEASED", "task_id": task.task_id}

@router.websocket("/v1/tasks/{task_id}/stream")
async def stream_task_logs(websocket: WebSocket, task_id: str, token: str = Query(...)):
    if not verify_ws_token(token, required_role="read_only"):
        await websocket.close(code=4001, reason="Unauthorized")
        return

    await websocket.accept()

    if task_id not in state.client_subscribers:
        state.client_subscribers[task_id] = []
    state.client_subscribers[task_id].append(websocket)

    try:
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
                await websocket.close()
                return
            elif state.tasks[task_id].status == "FAILED":
                err_data = {"type": "error", "error": state.tasks[task_id].error}
                if state.tasks[task_id].debug_context:
                    err_data["debug_context"] = state.tasks[task_id].debug_context
                await websocket.send_json(err_data)
                await websocket.close()
                return

        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        if task_id in state.client_subscribers and websocket in state.client_subscribers[task_id]:
            state.client_subscribers[task_id].remove(websocket)
            if not state.client_subscribers[task_id]:
                del state.client_subscribers[task_id]
