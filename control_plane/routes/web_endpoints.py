import logging
import uuid
import time
import json
import base64
import asyncio
from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any, List, Union
from ..state import DEFAULT_ORG, state, TaskRecord, WebEndpointRecord
from ..database import Database, stamp_sync_request
from ..durable_scheduler import DurableScheduler
from ..gpu_manager import GPUInventoryManager
from ..volume_access import authorize_volume_mounts
from ..auth import (
    require_api_access,
    verify_api_key,
    require_role,
    verify_ws_token,
    websocket_credentials,
    enforce_org_ownership,
)

log = logging.getLogger("fereld.web_endpoints")

router = APIRouter()

class WebEndpointRegisterRequest(BaseModel):
    app_name: str
    function_name: str
    method: str = "POST"
    image: str
    image_recipe: Optional[Dict[str, Any]] = None
    volumes: Dict[str, Any] = Field(default_factory=dict)
    gpu: Union[bool, str] = False
    timeout: int = 300
    keep_warm: int = 0
    auth: bool = False
    is_asgi: bool = False
    stream: bool = False
    secrets: List[Dict[str, Any]] = Field(default_factory=list)
    payload_b64: str


def _resolve_secret_env(secrets: List[Dict[str, Any]], org_id: str) -> Dict[str, str]:
    """Resolve named (org-scoped) and inline secrets into container env, as the task path does."""
    env: Dict[str, str] = {}
    for s in secrets or []:
        if not isinstance(s, dict):
            continue
        if s.get("name"):
            env.update(Database.get_secret(s["name"], org_id=org_id) or {})
        if isinstance(s.get("env_vars"), dict):
            env.update(s["env_vars"])
    return env

def _root_path(app_name: str, endpoint: WebEndpointRecord) -> str:
    """The part of the requested path that comes before the app's own paths."""
    org = f"{app_name}/" if app_name.startswith("@") else ""
    return f"/web/{org}{endpoint.app_name}/{endpoint.function_name}"


async def _fail_unfinished_web_task(task_id: str, worker_id: str, error: str) -> bool:
    """Marks a still-running web task FAILED, frees its worker slot and GPUs, and cancels it on
    the worker. Returns False when the task already finished (its result wins)."""
    task = state.tasks.get(task_id)
    if not task or task.status != "RUNNING":
        return False
    if not await state.notify_task_failed(task_id, error, worker_id=worker_id,
                                          attempt_id=task.attempt_id, fencing_token=task.fencing_token):
        return False
    await state.send_to_worker(worker_id, {"type": "CANCEL_TASK", "task_id": task_id})
    return True

@router.post("/v1/web/register")
async def register_web_endpoint(req: WebEndpointRegisterRequest, auth: dict = Depends(verify_api_key)):
    if req.app_name.startswith("@"):
        raise HTTPException(status_code=400, detail="App names cannot start with '@'")
    org_id = auth.get("org_id") or DEFAULT_ORG
    authorize_volume_mounts(req.volumes, org_id, claim=True)
    record = WebEndpointRecord(
        org_id=org_id,
        app_name=req.app_name,
        function_name=req.function_name,
        method=req.method.upper(),
        image=req.image,
        image_recipe=req.image_recipe,
        volumes=req.volumes,
        gpu=req.gpu,
        timeout=req.timeout,
        keep_warm=req.keep_warm,
        auth=req.auth,
        is_asgi=req.is_asgi,
        stream=req.stream,
        secrets=req.secrets,
        invocation_meta={"mode": "asgi" if req.is_asgi else "web", "method": req.method.upper()},
        payload_b64=req.payload_b64
    )
    existing = state.web_endpoints.get(record.key)
    if existing:
        # Deploying again keeps the endpoint's place among others with the same name.
        record.registered_at = existing.registered_at
    state.web_endpoints[record.key] = record
    Database.save_endpoint(record.dict())
    return {
        "status": "REGISTERED",
        "org_id": org_id,
        "endpoint_url": record.path,
        "is_asgi": req.is_asgi,
        "stream": req.stream
    }

@router.get("/v1/web/list")
async def list_web_endpoints(auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    return {
        "endpoints": [
            ep.dict(exclude={"secrets"}) for ep in state.web_endpoints.values()
            if (ep.org_id or "default-org") == org_id
        ]
    }

async def handle_web_endpoint_call(app_name: str, function_name: str, request: Request, subpath: str = ""):
    endpoint, app_subpath = state.find_web_endpoint(app_name, function_name, subpath)
    if not endpoint:
        name = f"{function_name}/{subpath.partition('/')[0]}" if app_name.startswith("@") else f"{app_name}/{function_name}"
        raise HTTPException(
            status_code=404,
            detail=f"Web endpoint {name} not found. Deploy it using @app.web_endpoint() or @app.asgi_app() first!"
        )
    root_path = _root_path(app_name, endpoint)
    if endpoint.auth:
        auth = require_api_access(request.headers.get("Authorization"), "member")
        enforce_org_ownership(endpoint.org_id, auth, "Web endpoint")

    authorize_volume_mounts(endpoint.volumes, endpoint.org_id)

    endpoint.total_invocations += 1
    Database.increment_endpoint_invocations(endpoint.key)

    # 1. Build structured JSON invocation (template payload stays opaque on control plane)
    if endpoint.is_asgi:
        raw_body = await request.body()
        headers_list = [[k.lower(), v] for k, v in request.headers.items()]
        path_val = "/" + app_subpath.lstrip("/")
        invocation = {
            "mode": "asgi_http",
            "function_name": endpoint.function_name,
            "asgi_request": {
                "method": request.method,
                "path": path_val,
                "query_string_b64": base64.b64encode(request.url.query.encode("utf-8")).decode("ascii"),
                "headers": headers_list,
                "body_b64": base64.b64encode(raw_body).decode("ascii"),
                "root_path": root_path,
            },
        }
    else:
        if endpoint.method != "*" and request.method != endpoint.method:
            raise HTTPException(status_code=405, detail=f"Method {request.method} not allowed for endpoint {endpoint.app_name}/{endpoint.function_name}")

        kwargs = {}
        if request.method in ["POST", "PUT", "PATCH"]:
            try:
                kwargs = await request.json()
            except Exception:
                body = await request.body()
                if body:
                    kwargs = {"body": body.decode("utf-8", errors="replace")}
        else:
            kwargs = dict(request.query_params)

        invocation = {
            "mode": "web",
            "function_name": endpoint.function_name,
            "kwargs": kwargs,
        }

    secret_env = _resolve_secret_env(endpoint.secrets, endpoint.org_id)

    # 2. Find available worker node
    task_id = str(uuid.uuid4())
    worker, gpu_uuids = state.find_worker_and_reserve_gpus(endpoint.gpu, task_id)
    if not worker:
        raise HTTPException(status_code=503, detail="No active worker nodes available to handle request.")

    task = TaskRecord(
        task_id=task_id,
        org_id=endpoint.org_id,
        app_name=endpoint.app_name,
        function_name=endpoint.function_name,
        image=endpoint.image,
        image_recipe=endpoint.image_recipe,
        volumes=endpoint.volumes,
        gpu=endpoint.gpu,
        timeout=endpoint.timeout,
        keep_warm=endpoint.keep_warm,
        env=secret_env,
        secrets=endpoint.secrets,
        payload_b64=endpoint.payload_b64,
        invocation=invocation,
        attempt_count=1,
        status="RUNNING",
        worker_id=worker.worker_id,
        started_at=time.time()
    )
    stamp_sync_request(task)
    dispatch = state.start_direct_task(task, worker)

    wait_event = asyncio.Event()
    state.task_wait_events[task_id] = wait_event

    ws = state.worker_sockets.get(worker.worker_id)
    if not ws:
        state.task_wait_events.pop(task_id, None)
        await _fail_unfinished_web_task(task_id, worker.worker_id, "Worker dispatch failed")
        raise HTTPException(status_code=503, detail="Worker socket disconnected.")

    try:
        await ws.send_json({
            **dispatch,
            "org_id": endpoint.org_id,
            "app_name": endpoint.app_name,
            "function_name": endpoint.function_name,
            "image": endpoint.image,
            "image_recipe": endpoint.image_recipe,
            "volumes": endpoint.volumes,
            "gpu": endpoint.gpu,
            "allocated_gpu_uuids": gpu_uuids,
            "timeout": endpoint.timeout,
            "keep_warm": endpoint.keep_warm,
            "env": secret_env,
            "payload_b64": endpoint.payload_b64,
            "invocation": invocation,
        })
    except Exception as e:
        state.task_wait_events.pop(task_id, None)
        await _fail_unfinished_web_task(task_id, worker.worker_id, "Worker dispatch failed")
        raise HTTPException(status_code=503, detail=f"Failed to dispatch to worker: {e}")

    # 4. If streaming endpoint, yield Server-Sent Events (SSE) directly
    if endpoint.stream or "text/event-stream" in request.headers.get("accept", ""):
        q = asyncio.Queue()
        state.task_yield_queues[task_id] = q

        async def sse_generator():
            try:
                while True:
                    try:
                        item = await asyncio.wait_for(q.get(), timeout=endpoint.timeout)
                    except asyncio.TimeoutError:
                        break
                    if item is None:
                        yield "data: [DONE]\n\n"
                        break
                    if isinstance(item, (dict, list)):
                        yield f"data: {json.dumps(item)}\n\n"
                    else:
                        yield f"data: {json.dumps({'text': str(item)})}\n\n"
            finally:
                state.task_yield_queues.pop(task_id, None)
                state.task_wait_events.pop(task_id, None)
                # Timed out or the client went away: free the worker slot and GPU.
                await _fail_unfinished_web_task(
                    task_id, worker.worker_id, "Web stream ended (timeout or client disconnect) before the function finished."
                )

        return StreamingResponse(sse_generator(), media_type="text/event-stream")

    # 4b. Wait for standard execution to finish
    try:
        await asyncio.wait_for(wait_event.wait(), timeout=endpoint.timeout)
    except asyncio.TimeoutError:
        if await _fail_unfinished_web_task(task_id, worker.worker_id, "Web function execution timed out."):
            raise HTTPException(status_code=504, detail="Web function execution timed out.")
    finally:
        state.task_wait_events.pop(task_id, None)

    task_result = state.tasks[task_id]
    if task_result.status == "FAILED":
        raise HTTPException(status_code=500, detail=task_result.error or "Remote execution failed.")

    # 5. Return structured JSON result from worker container
    if task_result.result_json:
        parsed = json.loads(task_result.result_json)
        output = parsed.get("value") if isinstance(parsed, dict) and "value" in parsed else parsed

        if endpoint.is_asgi and isinstance(output, dict) and "status_code" in output:
            body_bytes = (
                base64.b64decode(output["body_b64"])
                if "body_b64" in output
                else str(output.get("body", "")).encode("utf-8")
            )
            resp_headers = {}
            for k, v in output.get("headers", []):
                k_lower = str(k).lower()
                if k_lower not in ("transfer-encoding", "connection", "content-length"):
                    resp_headers[str(k)] = str(v)
            return Response(
                content=body_bytes,
                status_code=output["status_code"],
                headers=resp_headers,
            )

        return output

    return {"status": "COMPLETED"}


# FastAPI assigns one operation ID per route. Register each HTTP method
# separately so generated clients can address every operation unambiguously.
for path in ("/web/{app_name}/{function_name}/{subpath:path}", "/web/{app_name}/{function_name}"):
    for method in ("GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"):
        router.add_api_route(path, handle_web_endpoint_call, methods=[method])


@router.websocket("/web/{app_name}/{function_name}")
@router.websocket("/web/{app_name}/{function_name}/{subpath:path}")
async def handle_asgi_websocket(
    websocket: WebSocket,
    app_name: str,
    function_name: str,
    subpath: str = ""
):
    endpoint, subpath = state.find_web_endpoint(app_name, function_name, subpath)
    if not endpoint:
        await websocket.close(code=4004, reason="Endpoint not found")
        return
    root_path = _root_path(app_name, endpoint)
    if not endpoint.is_asgi:
        await websocket.close(code=4000, reason="Endpoint is not an ASGI app")
        return

    if endpoint.auth:
        ws_token, _ = websocket_credentials(websocket, websocket.query_params.get("token"))
        auth = verify_ws_token(ws_token, required_role="member")
        if auth is None:
            await websocket.close(code=4001, reason="Unauthorized")
            return
        try:
            enforce_org_ownership(endpoint.org_id, auth, "Web endpoint")
        except HTTPException:
            await websocket.close(code=4003, reason="Forbidden")
            return

    try:
        authorize_volume_mounts(endpoint.volumes, endpoint.org_id)
    except HTTPException:
        await websocket.close(code=4003, reason="Volume access denied")
        return

    secret_env = _resolve_secret_env(endpoint.secrets, endpoint.org_id)
    task_id = str(uuid.uuid4())
    worker, gpu_uuids = state.find_worker_and_reserve_gpus(endpoint.gpu, task_id)
    worker_ws = state.worker_sockets.get(worker.worker_id) if worker else None
    if not worker or not worker_ws:
        GPUInventoryManager.release_gpu(task_id)
        await websocket.close(code=1013, reason="No active worker available for ASGI WebSocket")
        return

    endpoint.total_invocations += 1
    Database.increment_endpoint_invocations(endpoint.key)

    path_val = "/" + subpath.lstrip("/") if subpath else "/"
    headers_list = [[k.lower(), v] for k, v in websocket.headers.items()]
    invocation = {
        "mode": "asgi_ws",
        "function_name": endpoint.function_name,
        "ws_scope": {
            "path": path_val,
            "query_string_b64": base64.b64encode(websocket.url.query.encode("utf-8")).decode("ascii"),
            "headers": headers_list,
            "client": [websocket.client.host, websocket.client.port] if websocket.client else ["127.0.0.1", 12345],
            "server": [websocket.url.hostname or "127.0.0.1", websocket.url.port or 8080],
            "root_path": root_path,
        },
    }

    out_queue: asyncio.Queue = asyncio.Queue()
    state.asgi_ws_out_queues[task_id] = out_queue

    task = TaskRecord(
        task_id=task_id,
        org_id=endpoint.org_id,
        app_name=endpoint.app_name,
        function_name=endpoint.function_name,
        image=endpoint.image,
        image_recipe=endpoint.image_recipe,
        volumes=endpoint.volumes,
        gpu=endpoint.gpu,
        timeout=endpoint.timeout,
        keep_warm=endpoint.keep_warm,
        env=secret_env,
        secrets=endpoint.secrets,
        payload_b64=endpoint.payload_b64,
        invocation=invocation,
        attempt_count=1,
        status="RUNNING",
        worker_id=worker.worker_id,
        started_at=time.time(),
    )
    stamp_sync_request(task)
    dispatch = state.start_direct_task(task, worker)

    try:
        await worker_ws.send_json({
            **dispatch,
            "org_id": endpoint.org_id,
            "app_name": endpoint.app_name,
            "function_name": endpoint.function_name,
            "image": endpoint.image,
            "image_recipe": endpoint.image_recipe,
            "volumes": endpoint.volumes,
            "gpu": endpoint.gpu,
            "allocated_gpu_uuids": gpu_uuids,
            "timeout": endpoint.timeout,
            "keep_warm": endpoint.keep_warm,
            "env": secret_env,
            "payload_b64": endpoint.payload_b64,
            "invocation": invocation,
        })
    except Exception:
        state.asgi_ws_out_queues.pop(task_id, None)
        await _fail_unfinished_web_task(task_id, worker.worker_id, "Worker dispatch failed")
        await websocket.close(code=1013, reason="Failed to dispatch WebSocket to worker")
        return

    accepted_event = asyncio.Event()
    closed_flag = False

    async def _pump_worker_to_client():
        nonlocal closed_flag
        while True:
            ev = await out_queue.get()
            if not isinstance(ev, dict):
                continue
            if ev.get("event") == "close":
                closed_flag = True
                accepted_event.set()
                try:
                    await websocket.close(code=int(ev.get("code", 1011)), reason=str(ev.get("reason", ""))[:120])
                except Exception:
                    pass
                return
            etype = ev.get("type")
            if etype == "websocket.accept":
                await websocket.accept(subprotocol=ev.get("subprotocol"))
                accepted_event.set()
            elif etype == "websocket.send":
                if ev.get("text") is not None:
                    await websocket.send_text(ev["text"])
                elif ev.get("bytes_b64") is not None:
                    await websocket.send_bytes(base64.b64decode(ev["bytes_b64"]))
            elif etype == "websocket.close":
                closed_flag = True
                accepted_event.set()
                try:
                    await websocket.close(code=int(ev.get("code", 1000)))
                except Exception:
                    pass
                return

    async def _pump_client_to_worker():
        await accepted_event.wait()
        if closed_flag:
            return
        while True:
            try:
                msg = await websocket.receive()
            except WebSocketDisconnect as e:
                await worker_ws.send_json({
                    "type": "ASGI_WS_FRAME",
                    "task_id": task_id,
                    "frame": {"type": "websocket.disconnect", "code": e.code},
                })
                return
            frame: Dict[str, Any] = {"type": msg.get("type", "websocket.receive")}
            if msg.get("text") is not None:
                frame["text"] = msg["text"]
            if msg.get("bytes") is not None:
                frame["bytes_b64"] = base64.b64encode(msg["bytes"]).decode("ascii")
            if msg.get("code") is not None:
                frame["code"] = msg["code"]
            await worker_ws.send_json({"type": "ASGI_WS_FRAME", "task_id": task_id, "frame": frame})
            if frame["type"] == "websocket.disconnect":
                return

    try:
        worker_task = asyncio.create_task(_pump_worker_to_client())
        client_task = asyncio.create_task(_pump_client_to_worker())
        done, pending = await asyncio.wait(
            {worker_task, client_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
    except (WebSocketDisconnect, Exception):
        pass
    finally:
        state.asgi_ws_out_queues.pop(task_id, None)
        GPUInventoryManager.release_gpu(task_id)
        try:
            await worker_ws.send_json({"type": "CANCEL_TASK", "task_id": task_id})
        except Exception:
            log.warning("Could not send CANCEL_TASK for task %s to worker %s", task_id[:8], worker.worker_id, exc_info=True)
        if task.status == "RUNNING":
            async with state.lock:
                if task.status == "RUNNING":
                    outcome = DurableScheduler.cancel_task_durable(task_id, org_id=task.org_id)
                    if outcome["cancelled"]:
                        task.status = "CANCELED"
                        task.completed_at = outcome["completed_at"]
                        w = state.workers.get(worker.worker_id)
                        if w:
                            w.active_tasks = max(0, w.active_tasks - 1)

