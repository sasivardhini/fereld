import logging
import asyncio
import uuid
import time
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, Depends, Query, Header
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, Union, List
from ..state import public_task_view, state, TaskRecord
from ..database import Database
from ..volume_access import authorize_volume_mounts
from ..durable_scheduler import DurableScheduler, DEFAULT_LEASE_TTL_SECONDS, _gpu_matches
from ..auth import (
    verify_api_key,
    require_role,
    verify_ws_token,
    websocket_credentials,
    enforce_org_ownership,
    mint_task_store_token,
)

log = logging.getLogger("fereld.tasks")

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
    idempotency_key: Optional[str] = None
    max_worker_recoveries: int = 2
    priority: int = 0
    deadline_seconds: Optional[float] = None


def _has_matching_worker(require_gpu: Union[bool, str], require_region: Optional[str]) -> bool:
    for w in state.workers.values():
        if require_region and w.region.lower() != require_region.lower():
            continue
        if _gpu_matches(w.gpus, require_gpu):
            return True
    return False


@router.post("/v1/tasks")
async def create_task(
    req: TaskCreateRequest,
    idempotency_key_header: Optional[str] = Header(default=None, alias="Idempotency-Key"),
    key_info: dict = Depends(verify_api_key),
):
    org_id = key_info.get("org_id", "default-org")

    # Idempotent submission deduplication
    idem_key = (req.idempotency_key or idempotency_key_header or "").strip() or None
    if idem_key:
        existing = Database.get_task_by_idempotency_key(org_id, idem_key)
        if existing:
            ex_id = existing["task_id"]
            live = state.tasks.get(ex_id)
            status_val = live.status if live else existing["status"]
            worker_val = (live.worker_id if live else existing.get("worker_id")) or "queued"
            return {
                "task_id": ex_id,
                "worker_id": worker_val,
                "status": "DISPATCHED" if status_val == "RUNNING" else status_val,
                "task_status": status_val,
                "deduplicated": True,
            }

    authorize_volume_mounts(req.volumes, org_id, claim=True)

    # Resolve Secrets scoped to caller's organization
    resolved_env: Dict[str, str] = {}
    if req.secrets:
        for s in req.secrets:
            if isinstance(s, dict):
                if s.get("name"):
                    sec_vars = Database.get_secret(s["name"], org_id=org_id)
                    if sec_vars:
                        resolved_env.update(sec_vars)
                if s.get("env_vars") and isinstance(s["env_vars"], dict):
                    resolved_env.update(s["env_vars"])

    # Backpressure & admission control
    admitted, reason = DurableScheduler.check_admission_control(org_id)
    if not admitted:
        raise HTTPException(status_code=429, detail=reason or "Queue capacity exceeded")

    task_id = str(uuid.uuid4())
    resolved_env.setdefault("FERELD_STORE_TOKEN", mint_task_store_token(task_id, org_id))
    deadline_at = (time.time() + req.deadline_seconds) if req.deadline_seconds and req.deadline_seconds > 0 else None

    def _build_task(status: str = "QUEUED", worker_id: Optional[str] = None, started_at: Optional[float] = None, attempt_count: int = 0) -> TaskRecord:
        return TaskRecord(
            task_id=task_id,
            org_id=org_id,
            idempotency_key=idem_key,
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
            ports=req.ports or [],
            mounts=req.mounts or [],
            env=resolved_env,
            secrets=req.secrets or [],
            region=req.region,
            sandbox=req.sandbox,
            payload_b64=req.payload_b64,
            max_worker_recoveries=max(0, req.max_worker_recoveries),
            attempt_count=attempt_count,
            priority=req.priority,
            deadline_at=deadline_at,
            status=status,
            worker_id=worker_id,
            started_at=started_at,
        )

    dispatch_ws = None
    dispatch_worker_id = None
    claimed_data = None

    async with state.lock:
        has_worker = _has_matching_worker(req.gpu, req.region)
        if not has_worker:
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
            raise HTTPException(
                status_code=503,
                detail="No active worker nodes connected. Run the Fereld worker agent on a machine!"
            )

        task = _build_task(status="QUEUED", attempt_count=0)
        enq = DurableScheduler.enqueue_task(task.model_dump())
        if enq.get("deduplicated"):
            ex = enq["task"]
            ex_id = ex["task_id"]
            status_val = ex["status"]
            worker_val = ex.get("worker_id") or "queued"
            return {
                "task_id": ex_id,
                "worker_id": worker_val,
                "status": "DISPATCHED" if status_val == "RUNNING" else status_val,
                "task_status": status_val,
                "deduplicated": True,
            }

        state.tasks[task_id] = task
        if task_id not in state.pending_queue:
            state.pending_queue.append(task_id)

        # Try immediate atomic claim on an available worker
        worker = state.find_available_worker(require_gpu=req.gpu, require_region=req.region)
        if worker and worker.worker_id in state.worker_sockets:
            claimed_data = DurableScheduler.claim_next_task_for_worker(
                worker_id=worker.worker_id,
                worker_gpus=worker.gpus,
                worker_region=worker.region,
                max_containers=worker.max_containers,
                cpu_count=worker.cpu_count,
                ram_gb=worker.ram_gb,
                lease_ttl=DEFAULT_LEASE_TTL_SECONDS,
                target_task_id=task_id,
            )

        if not claimed_data:
            log.info("Task %s queued at position %d", task_id[:8], len(state.pending_queue))
            return {
                "task_id": task_id,
                "worker_id": "queued",
                "status": "QUEUED"
            }

        if task_id in state.pending_queue:
            state.pending_queue.remove(task_id)
        task.status = "RUNNING"
        task.worker_id = worker.worker_id
        task.lease_owner = worker.worker_id
        task.attempt_id = claimed_data.get("attempt_id")
        task.fencing_token = claimed_data.get("fencing_token", 1)
        task.attempt_count = claimed_data.get("attempt_count", 1)
        task.lease_expires_at = claimed_data.get("lease_expires_at")
        task.heartbeat_at = claimed_data.get("heartbeat_at")
        task.started_at = claimed_data.get("started_at")
        worker.active_tasks += 1
        dispatch_worker_id = worker.worker_id
        dispatch_ws = state.worker_sockets.get(worker.worker_id)

    dispatch_ok = False
    if dispatch_ws:
        try:
            await dispatch_ws.send_json({
                "type": "RUN_TASK",
                "task_id": task_id,
                "attempt_id": task.attempt_id,
                "fencing_token": task.fencing_token,
                "lease_ttl": DEFAULT_LEASE_TTL_SECONDS,
                "org_id": org_id,
                "app_name": req.app_name,
                "function_name": req.function_name,
                "image": req.image,
                "image_recipe": req.image_recipe,
                "volumes": req.volumes,
                "gpu": req.gpu,
                "allocated_gpu_uuids": claimed_data.get("allocated_gpu_uuids", []),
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
        async with state.lock:
            w = state.workers.get(dispatch_worker_id) if dispatch_worker_id else None
            if w:
                w.active_tasks = max(0, w.active_tasks - 1)
            task.status = "QUEUED"
            task.worker_id = None
            task.lease_owner = None
            task.attempt_id = None
            task.started_at = None
            Database.save_task(task.model_dump())
            if task_id not in state.pending_queue:
                state.pending_queue.append(task_id)
        return {
            "task_id": task_id,
            "worker_id": "queued",
            "status": "QUEUED"
        }

    return {
        "task_id": task_id,
        "worker_id": dispatch_worker_id,
        "attempt_id": task.attempt_id,
        "fencing_token": task.fencing_token,
        "status": "DISPATCHED"
    }

@router.get("/api/ps")
async def get_active_tasks(auth: dict = Depends(require_role("read_only"))):
    caller_org = auth.get("org_id", "default-org")
    active = []
    now = time.time()
    for t in state.tasks.values():
        if (t.org_id or "default-org") != caller_org:
            continue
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

def _find_task(task_id: str, auth: Optional[dict] = None) -> Optional[TaskRecord]:
    """Finds a task by full id, or by id prefix within the caller's organization."""
    if task_id in state.tasks:
        return state.tasks[task_id]
    scope_org = None if (auth or {}).get("is_root_admin") is True else ((auth or {}).get("org_id") or "default-org")
    for tid, t in state.tasks.items():
        if tid.startswith(task_id) and (scope_org is None or (t.org_id or "default-org") == scope_org):
            return t

    from ..database import get_db
    pattern = task_id.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    sql = "SELECT * FROM tasks WHERE task_id LIKE ? ESCAPE '\\'"
    params: list = [pattern]
    if scope_org is not None:
        sql += " AND COALESCE(org_id, 'default-org') = ?"
        params.append(scope_org)
    sql += " ORDER BY created_at DESC LIMIT 1"
    conn = get_db()
    try:
        cursor = conn.cursor()
        cursor.execute(sql, tuple(params))
        row = cursor.fetchone()
    finally:
        conn.close()
    if not row:
        return None
    hydrated = Database._hydrate_task_row(row)
    valid = {k: v for k, v in hydrated.items() if k in TaskRecord.model_fields}
    return TaskRecord(**valid)

@router.get("/v1/tasks/{task_id}/logs")
async def get_task_logs(task_id: str, auth: dict = Depends(require_role("read_only"))):
    task = _find_task(task_id, auth)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    enforce_org_ownership(task.org_id, auth, "Task")
    return {
        "task_id": task.task_id,
        "status": task.status,
        "logs": task.logs,
        "error": task.error
    }

@router.post("/v1/tasks/{task_id}/cancel")
async def cancel_task(task_id: str, auth: dict = Depends(verify_api_key)):
    task = _find_task(task_id, auth)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    enforce_org_ownership(task.org_id, auth, "Task")

    if task.status in ("COMPLETED", "FAILED", "CANCELED"):
        return {"status": "already_finished", "task_id": task.task_id, "current_status": task.status}

    cancel_worker = None
    async with state.lock:
        res = DurableScheduler.cancel_task_durable(task.task_id)
        if not res["cancelled"] and res.get("reason") == "not_found":
            # A task that only lives in memory (never persisted) is cancelled in memory.
            res = {"cancelled": task.status in ("QUEUED", "RUNNING"), "previous_status": task.status,
                   "worker_id": task.worker_id if task.status == "RUNNING" else None, "completed_at": time.time()}
            if not res["cancelled"]:
                res["status"] = task.status
        if not res["cancelled"]:
            # Completion (or failure) committed first, possibly on another replica: report it as is.
            current = res.get("status") or task.status
            if task.status in ("QUEUED", "RUNNING") and current != task.status:
                task.status = current
            return {"status": "already_finished", "task_id": task.task_id, "current_status": current}
        if task.task_id in state.pending_queue:
            state.pending_queue.remove(task.task_id)
        task.status = "CANCELED"
        task.completed_at = res.get("completed_at") or time.time()
        task.error = "Canceled by user"
        task.lease_owner = None
        if res.get("previous_status") == "RUNNING" and res.get("worker_id"):
            cancel_worker = res["worker_id"]
            if cancel_worker in state.workers:
                state.workers[cancel_worker].active_tasks = max(0, state.workers[cancel_worker].active_tasks - 1)

    if cancel_worker:
        # Routed through the replica that owns the worker's socket when it is not connected here.
        if not await state.send_to_worker(cancel_worker, {"type": "CANCEL_TASK", "task_id": task.task_id}):
            log.warning("Could not deliver CANCEL_TASK for task %s to worker %s", task.task_id[:8], cancel_worker)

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

@router.get("/v1/tasks/dlq")
async def list_dead_letter_tasks(auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    return {"org_id": org_id, "tasks": DurableScheduler.list_dead_letter_tasks(org_id=org_id)}


@router.post("/v1/tasks/dlq/{task_id}/requeue")
async def requeue_dead_letter_task(task_id: str, auth: dict = Depends(verify_api_key)):
    org_id = auth.get("org_id", "default-org")
    ok = DurableScheduler.requeue_dead_letter_task(task_id, org_id=org_id)
    if not ok:
        raise HTTPException(status_code=404, detail="Dead-letter task not found")
    if task_id in state.tasks:
        state.tasks[task_id].status = "QUEUED"
        state.tasks[task_id].dead_lettered = False
        state.tasks[task_id].error = None
    if task_id not in state.pending_queue:
        state.pending_queue.append(task_id)
    asyncio.create_task(state.dispatch_next_pending())
    return {"status": "requeued", "task_id": task_id}


@router.get("/v1/tasks/{task_id}")
async def get_task(task_id: str, auth: dict = Depends(require_role("read_only"))):
    task = _find_task(task_id, auth)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    enforce_org_ownership(task.org_id, auth, "Task")
    return public_task_view(task)

class DebugEvalRequest(BaseModel):
    expression: str
    frame_index: int = -1

@router.get("/v1/tasks/{task_id}/debug")
async def get_task_debug_context(task_id: str, auth: dict = Depends(require_role("read_only"))):
    task = _find_task(task_id, auth)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    enforce_org_ownership(task.org_id, auth, "Task")
    return {
        "task_id": task.task_id,
        "status": task.status,
        "error": task.error,
        "debug_context": task.debug_context,
    }

@router.post("/v1/tasks/{task_id}/debug/eval")
async def eval_in_task_debug(task_id: str, req: DebugEvalRequest, auth: dict = Depends(verify_api_key)):
    task = _find_task(task_id, auth)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    enforce_org_ownership(task.org_id, auth, "Task")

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
    task = _find_task(task_id, auth)
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    enforce_org_ownership(task.org_id, auth, "Task")
    ws = state.worker_sockets.get(task.worker_id) if task.worker_id else None
    if ws:
        try:
            await ws.send_json({"type": "DEBUG_RELEASE", "task_id": task.task_id})
        except Exception:
            pass
    return {"status": "RELEASED", "task_id": task.task_id}

@router.websocket("/v1/tasks/{task_id}/stream")
async def stream_task_logs(websocket: WebSocket, task_id: str, token: Optional[str] = Query(None)):
    token, accept_proto = websocket_credentials(websocket, token)
    auth = verify_ws_token(token, required_role="read_only")
    if not auth:
        await websocket.close(code=4001, reason="Unauthorized")
        return

    task = _find_task(task_id, auth)
    if task:
        try:
            enforce_org_ownership(task.org_id, auth, "Task")
        except HTTPException:
            await websocket.close(code=4003, reason="Forbidden")
            return

    await websocket.accept(subprotocol=accept_proto)
    target_id = task.task_id if task else task_id

    if target_id not in state.client_subscribers:
        state.client_subscribers[target_id] = []
    state.client_subscribers[target_id].append(websocket)

    try:
        current = state.tasks.get(target_id) or task
        if current:
            for past_log in current.logs:
                await websocket.send_json({"type": "log", "data": past_log})

            if current.status == "COMPLETED":
                await websocket.send_json({
                    "type": "done",
                    "result_b64": current.result_b64,
                    "result_json": current.result_json,
                })
                await websocket.close()
                return
            elif current.status in ("FAILED", "CANCELED"):
                err_data = {"type": "error", "error": current.error or f"Task {current.status}"}
                if current.debug_context:
                    err_data["debug_context"] = current.debug_context
                await websocket.send_json(err_data)
                await websocket.close()
                return

        while True:
            await websocket.receive_text()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        if target_id in state.client_subscribers and websocket in state.client_subscribers[target_id]:
            state.client_subscribers[target_id].remove(websocket)
            if not state.client_subscribers[target_id]:
                del state.client_subscribers[target_id]
