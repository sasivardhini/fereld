import uuid
import time
import base64
import asyncio
import cloudpickle
import inspect
from fastapi import APIRouter, HTTPException, Request, Response, WebSocket, WebSocketDisconnect, Depends
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any
from ..state import state, TaskRecord, WebEndpointRecord
from ..database import Database
from ..auth import verify_token, verify_api_key, require_role

router = APIRouter()

class WebEndpointRegisterRequest(BaseModel):
    app_name: str
    function_name: str
    method: str = "POST"
    image: str
    image_recipe: Optional[Dict[str, Any]] = None
    volumes: Dict[str, Any] = Field(default_factory=dict)
    gpu: bool = False
    timeout: int = 300
    keep_warm: int = 0
    auth: bool = False
    is_asgi: bool = False
    stream: bool = False
    payload_b64: str

@router.post("/v1/web/register")
async def register_web_endpoint(req: WebEndpointRegisterRequest, auth: dict = Depends(verify_api_key)):
    key = f"{req.app_name}/{req.function_name}"
    record = WebEndpointRecord(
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
        payload_b64=req.payload_b64
    )
    state.web_endpoints[key] = record
    Database.save_endpoint(record.dict())
    return {
        "status": "REGISTERED",
        "endpoint_url": f"/web/{req.app_name}/{req.function_name}",
        "is_asgi": req.is_asgi,
        "stream": req.stream
    }

@router.get("/v1/web/list")
async def list_web_endpoints(auth: dict = Depends(require_role("read_only"))):
    return {
        "endpoints": [ep.dict() for ep in state.web_endpoints.values()]
    }

@router.api_route("/web/{app_name}/{function_name}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
@router.api_route("/web/{app_name}/{function_name}/{subpath:path}", methods=["GET", "POST", "PUT", "DELETE", "PATCH", "HEAD", "OPTIONS"])
async def handle_web_endpoint_call(app_name: str, function_name: str, request: Request, subpath: str = ""):
    key = f"{app_name}/{function_name}"
    if key not in state.web_endpoints:
        raise HTTPException(
            status_code=404,
            detail=f"Web endpoint {key} not found. Deploy it using @app.web_endpoint() or @app.asgi_app() first!"
        )

    endpoint = state.web_endpoints[key]
    if endpoint.auth:
        verify_token(request.headers.get("Authorization"), required_role="member")

    endpoint.total_invocations += 1
    Database.increment_endpoint_invocations(app_name, function_name)

    # 1. Prepare runtime execution payload
    if endpoint.is_asgi:
        raw_body = await request.body()
        headers_list = [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in request.headers.items()]
        path_val = "/" + subpath.lstrip("/")
        asgi_req_data = {
            "method": request.method,
            "path": path_val,
            "query_string": request.url.query.encode("utf-8"),
            "headers": headers_list,
            "body": raw_body,
            "root_path": f"/web/{app_name}/{function_name}"
        }

        try:
            template_bytes = base64.b64decode(endpoint.payload_b64)
            template_data = cloudpickle.loads(template_bytes)
            target_fn = template_data["func"]

            runtime_payload = cloudpickle.dumps({
                "func": target_fn,
                "args": (),
                "kwargs": {},
                "name": endpoint.function_name,
                "is_asgi": True,
                "asgi_request": asgi_req_data
            })
            runtime_payload_b64 = base64.b64encode(runtime_payload).decode("utf-8")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to prepare ASGI payload: {str(e)}")
    else:
        # Check HTTP method if not wildcard
        if endpoint.method != "*" and request.method != endpoint.method:
            raise HTTPException(status_code=405, detail=f"Method {request.method} not allowed for endpoint {key}")

        # Extract incoming HTTP arguments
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

        try:
            template_bytes = base64.b64decode(endpoint.payload_b64)
            template_data = cloudpickle.loads(template_bytes)
            target_fn = template_data["func"]

            import inspect
            sig = inspect.signature(target_fn)
            param_names = list(sig.parameters.keys())
            # If function expects a single dictionary parameter e.g. def fn(data: dict)
            if len(param_names) == 1 and param_names[0] not in kwargs and not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                args = (kwargs,)
                pass_kwargs = {}
            else:
                args = ()
                pass_kwargs = kwargs

            runtime_payload = cloudpickle.dumps({
                "func": target_fn,
                "args": args,
                "kwargs": pass_kwargs,
                "name": endpoint.function_name
            })
            runtime_payload_b64 = base64.b64encode(runtime_payload).decode("utf-8")
        except Exception as e:
            raise HTTPException(status_code=500, detail=f"Failed to prepare web function payload: {str(e)}")

    # 2. Find available worker node
    worker = state.find_available_worker(require_gpu=endpoint.gpu)
    if not worker:
        raise HTTPException(status_code=503, detail="No active worker nodes available to handle request.")

    task_id = str(uuid.uuid4())
    task = TaskRecord(
        task_id=task_id,
        app_name=endpoint.app_name,
        function_name=endpoint.function_name,
        image=endpoint.image,
        image_recipe=endpoint.image_recipe,
        volumes=endpoint.volumes,
        gpu=endpoint.gpu,
        timeout=endpoint.timeout,
        keep_warm=endpoint.keep_warm,
        payload_b64=runtime_payload_b64,
        status="RUNNING",
        worker_id=worker.worker_id,
        started_at=time.time()
    )
    state.tasks[task_id] = task
    worker.active_tasks += 1

    # Setup wait event
    wait_event = asyncio.Event()
    state.task_wait_events[task_id] = wait_event

    # 3. Dispatch to worker
    ws = state.worker_sockets.get(worker.worker_id)
    if not ws:
        worker.active_tasks = max(0, worker.active_tasks - 1)
        state.task_wait_events.pop(task_id, None)
        raise HTTPException(status_code=503, detail="Worker socket disconnected.")

    try:
        await ws.send_json({
            "type": "RUN_TASK",
            "task_id": task_id,
            "app_name": endpoint.app_name,
            "function_name": endpoint.function_name,
            "image": endpoint.image,
            "image_recipe": endpoint.image_recipe,
            "volumes": endpoint.volumes,
            "gpu": endpoint.gpu,
            "timeout": endpoint.timeout,
            "keep_warm": endpoint.keep_warm,
            "payload_b64": runtime_payload_b64
        })
    except Exception as e:
        worker.active_tasks = max(0, worker.active_tasks - 1)
        state.task_wait_events.pop(task_id, None)
        raise HTTPException(status_code=503, detail=f"Failed to dispatch to worker: {e}")

    # 4. If streaming endpoint, yield Server-Sent Events (SSE) directly
    if endpoint.stream or "text/event-stream" in request.headers.get("accept", ""):
        import json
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

        return StreamingResponse(sse_generator(), media_type="text/event-stream")

    # 4b. Wait for standard execution to finish
    try:
        await asyncio.wait_for(wait_event.wait(), timeout=endpoint.timeout)
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="Web function execution timed out.")
    finally:
        state.task_wait_events.pop(task_id, None)

    task_result = state.tasks[task_id]
    if task_result.status == "FAILED":
        raise HTTPException(status_code=500, detail=task_result.error or "Remote execution failed.")

    # 5. Return deserialized result
    if task_result.result_b64:
        result_bytes = base64.b64decode(task_result.result_b64)
        output = cloudpickle.loads(result_bytes)

        if endpoint.is_asgi and isinstance(output, dict) and "status_code" in output and "body" in output:
            resp_headers = {}
            for k, v in output.get("headers", []):
                k_lower = str(k).lower()
                if k_lower not in ("transfer-encoding", "connection"):
                    resp_headers[str(k)] = str(v)
            return Response(
                content=output["body"],
                status_code=output["status_code"],
                headers=resp_headers
            )

        if isinstance(output, (dict, list, str, int, float, bool)):
            return output
        return {"result": repr(output)}

    return {"status": "COMPLETED"}

@router.websocket("/web/{app_name}/{function_name}/ws")
@router.websocket("/web/{app_name}/{function_name}/{subpath:path}")
async def handle_asgi_websocket(
    websocket: WebSocket,
    app_name: str,
    function_name: str,
    subpath: str = ""
):
    key = f"{app_name}/{function_name}"
    if key not in state.web_endpoints:
        await websocket.close(code=4004, reason=f"Endpoint {key} not found")
        return

    endpoint = state.web_endpoints[key]
    if not endpoint.is_asgi:
        await websocket.close(code=4000, reason="Endpoint is not an ASGI app")
        return

    endpoint.total_invocations += 1
    Database.increment_endpoint_invocations(app_name, function_name)

    try:
        template_bytes = base64.b64decode(endpoint.payload_b64)
        template_data = cloudpickle.loads(template_bytes)
        target_fn = template_data["func"]

        asgi_app = target_fn
        if inspect.isfunction(target_fn) or inspect.ismethod(target_fn):
            try:
                sig = inspect.signature(target_fn)
                if len(sig.parameters) == 0:
                    asgi_app = target_fn()
                    if inspect.iscoroutine(asgi_app):
                        asgi_app = await asgi_app
            except Exception:
                pass

        headers_list = [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in websocket.headers.items()]
        path_val = "/" + subpath.lstrip("/")

        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "scheme": "ws",
            "path": path_val,
            "raw_path": path_val.encode("latin1"),
            "query_string": websocket.url.query.encode("utf-8"),
            "headers": headers_list,
            "client": (websocket.client.host, websocket.client.port) if websocket.client else ("127.0.0.1", 12345),
            "server": (websocket.url.hostname or "127.0.0.1", websocket.url.port or 8080),
            "subprotocols": []
        }

        has_connected = False

        async def receive():
            nonlocal has_connected
            if not has_connected:
                has_connected = True
                return {"type": "websocket.connect"}
            try:
                msg = await websocket.receive()
                return msg
            except WebSocketDisconnect as e:
                return {"type": "websocket.disconnect", "code": e.code}

        async def send(message):
            mtype = message["type"]
            if mtype == "websocket.accept":
                await websocket.accept(subprotocol=message.get("subprotocol"))
            elif mtype == "websocket.send":
                if "text" in message:
                    await websocket.send_text(message["text"])
                elif "bytes" in message:
                    await websocket.send_bytes(message["bytes"])
            elif mtype == "websocket.close":
                await websocket.close(code=message.get("code", 1000))

        res = asgi_app(scope, receive, send)
        if inspect.iscoroutine(res):
            await res

    except WebSocketDisconnect:
        pass
    except Exception as e:
        try:
            await websocket.close(code=1011, reason=str(e))
        except Exception:
            pass

