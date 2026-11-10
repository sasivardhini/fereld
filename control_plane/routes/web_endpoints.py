import uuid
import time
import base64
import asyncio
import cloudpickle
from fastapi import APIRouter, HTTPException, Request, Response
from pydantic import BaseModel, Field
from typing import Optional, Dict, Any
from ..state import state, TaskRecord, WebEndpointRecord
from ..database import Database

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
    auth: bool = False
    payload_b64: str

@router.post("/v1/web/register")
async def register_web_endpoint(req: WebEndpointRegisterRequest):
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
        auth=req.auth,
        payload_b64=req.payload_b64
    )
    state.web_endpoints[key] = record
    Database.save_endpoint(record.dict())
    return {
        "status": "REGISTERED",
        "endpoint_url": f"/web/{req.app_name}/{req.function_name}"
    }

@router.get("/v1/web/list")
async def list_web_endpoints():
    return {
        "endpoints": [ep.dict() for ep in state.web_endpoints.values()]
    }

@router.api_route("/web/{app_name}/{function_name}", methods=["GET", "POST", "PUT", "DELETE"])
async def handle_web_endpoint_call(app_name: str, function_name: str, request: Request):
    key = f"{app_name}/{function_name}"
    if key not in state.web_endpoints:
        raise HTTPException(
            status_code=404,
            detail=f"Web endpoint {key} not found. Deploy it using @app.web_endpoint() first!"
        )

    endpoint = state.web_endpoints[key]
    if endpoint.auth:
        auth_hdr = request.headers.get("Authorization", "")
        token = auth_hdr.split(" ")[1] if auth_hdr.startswith("Bearer ") else auth_hdr
        if token != "dev-secret-key" and token != "cluster-secret-token":
            raise HTTPException(
                status_code=401,
                detail=f"Unauthorized: Web endpoint '{key}' requires valid Bearer authentication token."
            )

    endpoint.total_invocations += 1
    Database.increment_endpoint_invocations(app_name, function_name)

    # Extract incoming HTTP arguments
    kwargs = {}
    if request.method in ["POST", "PUT"]:
        try:
            kwargs = await request.json()
        except Exception:
            body = await request.body()
            if body:
                kwargs = {"body": body.decode("utf-8", errors="replace")}
    else:
        kwargs = dict(request.query_params)

    # 1. Unpickle stored function template and re-pickle with runtime request kwargs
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
        raise HTTPException(status_code=503, detail="Worker socket disconnected.")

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
        "payload_b64": runtime_payload_b64
    })

    # 4. Wait for execution to finish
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
        if isinstance(output, (dict, list, str, int, float, bool)):
            return output
        return {"result": repr(output)}

    return {"status": "COMPLETED"}

