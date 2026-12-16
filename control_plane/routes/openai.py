import time
import json
import uuid
import asyncio
from fastapi import APIRouter, HTTPException, Request, Depends
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel
from typing import Optional, List, Dict, Any, Union
from ..database import Database, stamp_sync_request
from ..gpu_manager import GPUInventoryManager
from ..state import state, TaskRecord
from ..auth import verify_api_key, require_role, enforce_org_ownership

router = APIRouter(prefix="/v1", tags=["openai-gateway"])

class ChatMessage(BaseModel):
    role: str
    content: str

class ChatCompletionRequest(BaseModel):
    model: str
    messages: List[ChatMessage]
    temperature: Optional[float] = 0.7
    top_p: Optional[float] = 1.0
    n: Optional[int] = 1
    stream: Optional[bool] = False
    max_tokens: Optional[int] = 512
    stop: Optional[Union[str, List[str]]] = None
    lora_adapter: Optional[str] = None

class LLMRegisterRequest(BaseModel):
    model_id: str
    app_name: str
    function_name: str
    engine: str = "vllm"
    context_length: int = 8192
    payload_b64: str = ""
    image: str = "python:3.10-slim"
    image_recipe: Optional[Dict[str, Any]] = None
    gpu: Union[bool, str] = False
    keep_warm: int = 0
    timeout: int = 300

@router.get("/models")
async def list_models(auth: dict = Depends(require_role("read_only"))):
    """Returns OpenAI-compatible list of registered models for the caller's organization."""
    org_id = auth.get("org_id", "default-org")
    registered = Database.list_registered_llms(org_id=org_id)
    data = []
    for m in registered:
        data.append({
            "id": m["model_id"],
            "object": "model",
            "created": int(m.get("created_at", time.time())),
            "owned_by": m.get("org_id") or org_id,
            "permission": [],
            "root": m["model_id"],
            "parent": None,
        })

    return {
        "object": "list",
        "data": data,
    }

@router.get("/models/{model_id:path}")
async def get_model(model_id: str, auth: dict = Depends(require_role("read_only"))):
    m = Database.get_registered_llm(model_id)
    if not m:
        raise HTTPException(
            status_code=404,
            detail=f"Model '{model_id}' not found. Register an @app.llm function first.",
        )
    enforce_org_ownership(m.get("org_id"), auth, "Model")
    return {
        "id": m["model_id"],
        "object": "model",
        "created": int(m["created_at"]),
        "owned_by": m.get("org_id") or "default-org",
    }

@router.post("/llm/register")
async def register_llm(req: LLMRegisterRequest, auth: dict = Depends(verify_api_key)):
    existing = Database.get_registered_llm(req.model_id)
    if existing:
        enforce_org_ownership(existing.get("org_id"), auth, "Model")
    org_id = auth.get("org_id", "default-org")
    Database.save_registered_llm(
        model_id=req.model_id,
        app_name=req.app_name,
        function_name=req.function_name,
        engine=req.engine,
        context_length=req.context_length,
        payload_b64=req.payload_b64,
        image=req.image,
        image_recipe=req.image_recipe,
        gpu=req.gpu,
        keep_warm=req.keep_warm,
        timeout=req.timeout,
        org_id=org_id,
        invocation_meta={"engine": req.engine, "context_length": req.context_length},
    )
    return {
        "status": "REGISTERED",
        "org_id": org_id,
        "model_id": req.model_id,
        "engine": req.engine,
    }

def _extract_text_from_result(val: Any) -> str:
    if val is None or val == "__OM_GEN_COMPLETE__":
        return ""
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        if "text" in val:
            return str(val["text"])
        if "content" in val:
            return str(val["content"])
        if "choices" in val and isinstance(val["choices"], list) and val["choices"]:
            first = val["choices"][0]
            if isinstance(first, dict):
                return str(first.get("message", {}).get("content") or first.get("text") or "")
    return str(val)

def _parse_task_result_json(result_json_raw: Optional[str]) -> Any:
    if not result_json_raw:
        return None
    try:
        parsed = json.loads(result_json_raw)
        if isinstance(parsed, dict) and "value" in parsed:
            return parsed["value"]
        return parsed
    except Exception:
        return result_json_raw


async def _dispatch_llm_task(
    req: ChatCompletionRequest,
    llm_rec: dict,
    lora_rec: Optional[dict],
    org_id: str,
):
    payload_b64 = llm_rec.get("payload_b64") or ""
    if not payload_b64:
        raise HTTPException(
            status_code=503,
            detail=f"Model '{req.model}' has no executable worker payload configured.",
        )

    require_gpu = llm_rec.get("gpu", False)
    task_id = str(uuid.uuid4())
    worker, gpu_uuids = state.find_worker_and_reserve_gpus(require_gpu, task_id)
    if not worker:
        has_matching = any(
            (not require_gpu)
            or (
                isinstance(require_gpu, str)
                and require_gpu.lower() not in ("true", "1", "yes")
                and any(require_gpu.lower() in (g.get("name") or "").lower() for g in w.gpus)
            )
            or (
                (require_gpu is True or str(require_gpu).lower() in ("true", "1", "yes"))
                and len(w.gpus) > 0
            )
            for w in state.workers.values()
        )
        if not has_matching:
            detail = (
                f"No worker nodes with GPU '{require_gpu}' connected for model '{req.model}'."
                if require_gpu
                else f"No active worker nodes connected to serve model '{req.model}'."
            )
        else:
            detail = f"All matching worker nodes for model '{req.model}' are currently at capacity."
        raise HTTPException(status_code=503, detail=detail)

    ws = state.worker_sockets.get(worker.worker_id)
    if not ws:
        GPUInventoryManager.release_gpu(task_id)
        raise HTTPException(status_code=503, detail=f"Selected worker '{worker.worker_id}' is disconnected.")

    last_msg = req.messages[-1].content if req.messages else "Hello"
    messages_list = [m.model_dump() for m in req.messages]
    lora_path = lora_rec.get("adapter_path", "") if lora_rec else ""
    try:
        lora_cfg = json.loads(lora_rec.get("config_json", "{}")) if lora_rec else {}
    except Exception:
        lora_cfg = {}

    candidate_kwargs = {
        "prompt": last_msg,
        "messages": messages_list,
        "temperature": req.temperature,
        "top_p": req.top_p,
        "max_tokens": req.max_tokens,
        "stream": bool(req.stream),
        "model": req.model,
        "lora_adapter": req.lora_adapter,
        "lora_path": lora_path,
        "lora_config": lora_cfg,
    }
    invocation = {
        "mode": "llm",
        "function_name": llm_rec["function_name"],
        "candidate_kwargs": candidate_kwargs,
    }

    task_env = {}
    if req.lora_adapter:
        task_env["FERELD_LORA_ADAPTER"] = str(req.lora_adapter)
        task_env["FERELD_LORA_PATH"] = str(lora_path)
    task = TaskRecord(
        task_id=task_id,
        org_id=org_id,
        app_name=llm_rec["app_name"],
        function_name=llm_rec["function_name"],
        image=llm_rec.get("image") or "python:3.10-slim",
        image_recipe=llm_rec.get("image_recipe"),
        volumes={},
        gpu=require_gpu,
        timeout=int(llm_rec.get("timeout") or 300),
        keep_warm=int(llm_rec.get("keep_warm") or 0),
        env=task_env,
        payload_b64=payload_b64,
        invocation=invocation,
        attempt_count=1,
        status="RUNNING",
        worker_id=worker.worker_id,
        started_at=time.time(),
    )
    task.lease_owner = task.lease_owner or worker.worker_id
    stamp_sync_request(task)
    state.tasks[task_id] = task
    Database.save_task(task.model_dump())
    worker.active_tasks += 1

    wait_event = asyncio.Event()
    yield_queue = asyncio.Queue()
    state.task_wait_events[task_id] = wait_event
    state.task_yield_queues[task_id] = yield_queue

    try:
        await ws.send_json({
            "type": "RUN_TASK",
            "task_id": task_id,
            "org_id": org_id,
            "app_name": task.app_name,
            "function_name": task.function_name,
            "image": task.image,
            "image_recipe": task.image_recipe,
            "volumes": task.volumes,
            "gpu": task.gpu,
            "allocated_gpu_uuids": gpu_uuids,
            "timeout": task.timeout,
            "keep_warm": task.keep_warm,
            "env": task.env,
            "payload_b64": payload_b64,
            "invocation": invocation,
        })
    except Exception as e:
        worker.active_tasks = max(0, worker.active_tasks - 1)
        state.task_wait_events.pop(task_id, None)
        state.task_yield_queues.pop(task_id, None)
        task.status = "FAILED"
        task.error = f"Worker dispatch failed: {e}"
        task.completed_at = time.time()
        Database.save_task(task.model_dump())
        GPUInventoryManager.release_gpu(task_id)
        raise HTTPException(status_code=503, detail=f"Failed to dispatch inference task: {e}")

    return task_id, task, wait_event, yield_queue

@router.post("/chat/completions")
async def chat_completions(req: ChatCompletionRequest, request: Request, auth: dict = Depends(verify_api_key)):
    org_id = auth.get("org_id", "default-org")

    llm_rec = Database.get_registered_llm(req.model)
    if not llm_rec:
        raise HTTPException(
            status_code=404,
            detail={
                "error": {
                    "message": f"Model '{req.model}' not found. Register an @app.llm model before calling /v1/chat/completions.",
                    "type": "model_not_found",
                    "code": "model_not_found",
                }
            },
        )
    enforce_org_ownership(llm_rec.get("org_id"), auth, "Model")

    lora_rec = None
    if req.lora_adapter:
        lora_rec = Database.get_lora_adapter(req.lora_adapter)
        if not lora_rec:
            raise HTTPException(
                status_code=404,
                detail={
                    "error": {
                        "message": f"LoRA adapter '{req.lora_adapter}' not found.",
                        "type": "lora_not_found",
                        "code": "lora_not_found",
                    }
                },
            )
        enforce_org_ownership(lora_rec.get("org_id"), auth, "LoRA adapter")

    wallet = Database.get_wallet(org_id)
    if wallet["balance_usd"] <= 0.0:
        raise HTTPException(
            status_code=402,
            detail={
                "error": {
                    "message": f"Insufficient wallet balance (${wallet['balance_usd']:.2f}). Please top up at /v1/billing/topup.",
                    "type": "insufficient_quota",
                    "code": "insufficient_quota"
                }
            }
        )

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created_ts = int(time.time())

    task_id, task, wait_event, yield_queue = await _dispatch_llm_task(req, llm_rec, lora_rec, org_id=org_id)

    est_cost_usd = 0.0002
    desc = f"Chat Completion: {req.model}" + (f" + {req.lora_adapter}" if req.lora_adapter else "")
    Database.deduct_wallet(org_id, est_cost_usd, task_id=completion_id, description=desc)

    exec_timeout = float(llm_rec.get("timeout") or 300)

    if req.stream:
        async def worker_stream_generator():
            streamed_any = False
            try:
                init_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": req.model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}],
                }
                yield f"data: {json.dumps(init_chunk)}\n\n"

                while True:
                    item = await asyncio.wait_for(yield_queue.get(), timeout=exec_timeout)
                    if item is None:
                        break
                    text_piece = _extract_text_from_result(item)
                    if text_piece:
                        streamed_any = True
                        chunk = {
                            "id": completion_id,
                            "object": "chat.completion.chunk",
                            "created": created_ts,
                            "model": req.model,
                            "choices": [{"index": 0, "delta": {"content": text_piece}, "finish_reason": None}],
                        }
                        yield f"data: {json.dumps(chunk)}\n\n"

                await asyncio.wait_for(wait_event.wait(), timeout=5.0)
                if not streamed_any:
                    if task.status == "FAILED":
                        yield f"data: {json.dumps({'error': task.error or 'Worker inference failed'})}\n\n"
                    elif task.result_json:
                        val = _parse_task_result_json(task.result_json)
                        full_text = _extract_text_from_result(val)
                        if full_text:
                            words = full_text.split(" ")
                            for i, w in enumerate(words):
                                sep = " " if i > 0 else ""
                                chunk = {
                                    "id": completion_id,
                                    "object": "chat.completion.chunk",
                                    "created": created_ts,
                                    "model": req.model,
                                    "choices": [{"index": 0, "delta": {"content": sep + w}, "finish_reason": None}],
                                }
                                yield f"data: {json.dumps(chunk)}\n\n"

                stop_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": req.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                }
                yield f"data: {json.dumps(stop_chunk)}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as e:
                yield f"data: {json.dumps({'error': str(e)})}\n\n"
            finally:
                state.task_yield_queues.pop(task_id, None)
                state.task_wait_events.pop(task_id, None)

        return StreamingResponse(
            worker_stream_generator(),
            media_type="text/event-stream",
            headers={"X-Fereld-Execution": "worker"},
        )

    try:
        chunks = []
        while True:
            item = await asyncio.wait_for(yield_queue.get(), timeout=exec_timeout)
            if item is None:
                break
            piece = _extract_text_from_result(item)
            if piece:
                chunks.append(piece)
        await asyncio.wait_for(wait_event.wait(), timeout=10.0)
        if task.status == "FAILED":
            raise HTTPException(status_code=500, detail=task.error or "Model worker task failed")
        if chunks:
            full_text = "".join(chunks)
        elif task.result_json:
            val = _parse_task_result_json(task.result_json)
            full_text = _extract_text_from_result(val)
        else:
            full_text = ""
    except asyncio.TimeoutError:
        raise HTTPException(status_code=504, detail="LLM inference task timed out")
    finally:
        state.task_yield_queues.pop(task_id, None)
        state.task_wait_events.pop(task_id, None)

    prompt_tokens = sum(len(m.content.split()) for m in req.messages)
    completion_tokens = len(full_text.split())
    return JSONResponse(
        content={
            "id": completion_id,
            "object": "chat.completion",
            "created": created_ts,
            "model": req.model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": full_text},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
        headers={"X-Fereld-Execution": "worker"},
    )
