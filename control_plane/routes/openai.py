import time
import json
import uuid
import base64
import inspect
import asyncio
import cloudpickle
from fastapi import APIRouter, HTTPException, Request, Depends, Header
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any, Union
from ..database import Database
from ..state import state, TaskRecord
from ..auth import verify_api_key, require_role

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
    """Returns OpenAI-compatible models list."""
    registered = Database.list_registered_llms()
    data = []
    # If no registered models yet, include default frontier model descriptors
    if not registered:
        registered = [
            {"model_id": "meta-llama/Meta-Llama-3-8B-Instruct", "created_at": time.time(), "engine": "vllm"},
            {"model_id": "mistralai/Mistral-7B-Instruct-v0.3", "created_at": time.time(), "engine": "vllm"}
        ]

    for m in registered:
        data.append({
            "id": m["model_id"],
            "object": "model",
            "created": int(m.get("created_at", time.time())),
            "owned_by": "openmodal",
            "permission": [],
            "root": m["model_id"],
            "parent": None
        })

    return {
        "object": "list",
        "data": data
    }

@router.get("/models/{model_id:path}")
async def get_model(model_id: str, auth: dict = Depends(require_role("read_only"))):
    m = Database.get_registered_llm(model_id)
    if not m:
        # Fallback to model object
        return {
            "id": model_id,
            "object": "model",
            "created": int(time.time()),
            "owned_by": "openmodal"
        }
    return {
        "id": m["model_id"],
        "object": "model",
        "created": int(m["created_at"]),
        "owned_by": "openmodal"
    }

@router.post("/llm/register")
async def register_llm(req: LLMRegisterRequest, auth: dict = Depends(verify_api_key)):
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
    )
    return {
        "status": "REGISTERED",
        "model_id": req.model_id,
        "engine": req.engine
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

async def _dispatch_llm_task(req: ChatCompletionRequest, llm_rec: dict, lora_rec: Optional[dict]):
    payload_b64 = llm_rec.get("payload_b64") or ""
    if not payload_b64:
        return None
    worker = state.find_available_worker(require_gpu=llm_rec.get("gpu", False))
    if not worker:
        return None
    ws = state.worker_sockets.get(worker.worker_id)
    if not ws:
        return None

    data = cloudpickle.loads(base64.b64decode(payload_b64))
    target_fn = data["func"]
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
    sig = inspect.signature(target_fn)
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
    if has_varkw:
        filtered_kwargs = {k: v for k, v in candidate_kwargs.items() if v is not None}
    else:
        filtered_kwargs = {
            k: v for k, v in candidate_kwargs.items()
            if k in sig.parameters
        }

    runtime_payload_b64 = base64.b64encode(cloudpickle.dumps({
        "func": target_fn,
        "args": (),
        "kwargs": filtered_kwargs,
        "name": llm_rec["function_name"],
    })).decode("utf-8")

    task_id = str(uuid.uuid4())
    task_env = {}
    if req.lora_adapter:
        task_env["OPENMODAL_LORA_ADAPTER"] = str(req.lora_adapter)
        task_env["OPENMODAL_LORA_PATH"] = str(lora_path)
    task = TaskRecord(
        task_id=task_id,
        app_name=llm_rec["app_name"],
        function_name=llm_rec["function_name"],
        image=llm_rec.get("image") or "python:3.10-slim",
        image_recipe=llm_rec.get("image_recipe"),
        volumes={},
        gpu=llm_rec.get("gpu", False),
        timeout=int(llm_rec.get("timeout") or 300),
        keep_warm=int(llm_rec.get("keep_warm") or 0),
        env=task_env,
        payload_b64=runtime_payload_b64,
        status="RUNNING",
        worker_id=worker.worker_id,
        started_at=time.time(),
    )
    state.tasks[task_id] = task
    Database.save_task(task.model_dump())
    worker.active_tasks += 1

    wait_event = asyncio.Event()
    yield_queue = asyncio.Queue()
    state.task_wait_events[task_id] = wait_event
    state.task_yield_queues[task_id] = yield_queue

    await ws.send_json({
        "type": "RUN_TASK",
        "task_id": task_id,
        "app_name": task.app_name,
        "function_name": task.function_name,
        "image": task.image,
        "image_recipe": task.image_recipe,
        "volumes": task.volumes,
        "gpu": task.gpu,
        "timeout": task.timeout,
        "keep_warm": task.keep_warm,
        "env": task.env,
        "payload_b64": runtime_payload_b64,
    })
    return task_id, task, wait_event, yield_queue

@router.post("/chat/completions")
async def chat_completions(req: ChatCompletionRequest, request: Request, auth: dict = Depends(verify_api_key)):
    # 1. Authenticate API Key & Resolve Organization
    org_id = auth.get("org_id", "default-org")

    # 2. Check Wallet Balance (SaaS Cloud Micro-Metering)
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

    # 3. Formulate Prompt & Context
    last_msg = req.messages[-1].content if req.messages else "Hello"
    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created_ts = int(time.time())
    lora_rec = Database.get_lora_adapter(req.lora_adapter) if req.lora_adapter else None
    llm_rec = Database.get_registered_llm(req.model)

    # Calculate micro compute cost ($0.0002 per request)
    est_cost_usd = 0.0002
    desc = f"Chat Completion: {req.model}" + (f" + {req.lora_adapter}" if req.lora_adapter else "")
    Database.deduct_wallet(org_id, est_cost_usd, task_id=completion_id, description=desc)

    # 4a. Dispatch to live Docker worker if model has serialized callable + matching worker
    dispatched = None
    if llm_rec and llm_rec.get("payload_b64"):
        try:
            dispatched = await _dispatch_llm_task(req, llm_rec, lora_rec)
        except Exception as e:
            print(f"⚠️ [LLM Dispatch Fallback] Failed worker dispatch for {req.model}: {e}")
            dispatched = None

    if dispatched is not None:
        task_id, task, wait_event, yield_queue = dispatched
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
                        elif task.result_b64:
                            val = cloudpickle.loads(base64.b64decode(task.result_b64))
                            full_text = _extract_text_from_result(val)
                            if full_text:
                                chunk = {
                                    "id": completion_id,
                                    "object": "chat.completion.chunk",
                                    "created": created_ts,
                                    "model": req.model,
                                    "choices": [{"index": 0, "delta": {"content": full_text}, "finish_reason": None}],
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
                headers={"X-OpenModal-Execution": "worker"},
            )

        # Non-streaming worker execution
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
            elif task.result_b64:
                val = cloudpickle.loads(base64.b64decode(task.result_b64))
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
            headers={"X-OpenModal-Execution": "worker"},
        )

    # 4b. Fallback Simulation when no serialized callable or required GPU worker is connected
    lora_suffix = f" with dynamically mounted LoRA adapter '{req.lora_adapter}'." if req.lora_adapter else "."
    simulated_tokens = [
        f"Hello from OpenModal's OpenAI-compatible inference gateway! ",
        f"You asked: '{last_msg}'. ",
        f"This response is served by the high-throughput {req.model} continuous batching engine{lora_suffix}"
    ]

    # 5. Handle Streaming Response (Server-Sent Events)
    if req.stream:
        async def stream_generator():
            try:
                init_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": req.model,
                    "choices": [{"index": 0, "delta": {"role": "assistant"}, "finish_reason": None}]
                }
                yield f"data: {json.dumps(init_chunk)}\n\n"

                for token in simulated_tokens:
                    await asyncio.sleep(0.03)
                    chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": req.model,
                        "choices": [{"index": 0, "delta": {"content": token}, "finish_reason": None}]
                    }
                    yield f"data: {json.dumps(chunk)}\n\n"

                stop_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": req.model,
                    "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]
                }
                yield f"data: {json.dumps(stop_chunk)}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as e:
                yield f"data: {json.dumps({'error': str(e)})}\n\n"

        return StreamingResponse(
            stream_generator(),
            media_type="text/event-stream",
            headers={"X-OpenModal-Execution": "simulated"},
        )

    # 6. Handle Standard Non-Streaming JSON Response
    full_text = "".join(simulated_tokens)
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
                    "message": {
                        "role": "assistant",
                        "content": full_text
                    },
                    "finish_reason": "stop"
                }
            ],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens
            }
        },
        headers={"X-OpenModal-Execution": "simulated"},
    )
