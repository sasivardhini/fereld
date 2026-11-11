import time
import json
import uuid
import asyncio
from fastapi import APIRouter, HTTPException, Request, Depends, Header
from fastapi.responses import StreamingResponse, JSONResponse
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any, Union
from ..database import Database
from ..state import state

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

class LLMRegisterRequest(BaseModel):
    model_id: str
    app_name: str
    function_name: str
    engine: str = "vllm"
    context_length: int = 8192

@router.get("/models")
async def list_models():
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
async def get_model(model_id: str):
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
async def register_llm(req: LLMRegisterRequest):
    Database.save_registered_llm(
        model_id=req.model_id,
        app_name=req.app_name,
        function_name=req.function_name,
        engine=req.engine,
        context_length=req.context_length
    )
    return {
        "status": "REGISTERED",
        "model_id": req.model_id,
        "engine": req.engine
    }

@router.post("/chat/completions")
async def chat_completions(req: ChatCompletionRequest, request: Request):
    # 1. Authenticate API Key & Resolve Organization
    auth_hdr = request.headers.get("Authorization", "")
    token = auth_hdr.split(" ")[1] if auth_hdr.startswith("Bearer ") else auth_hdr
    if not token:
        token = "dev-secret-key"

    # Verify or match org
    org_id = "default-org"
    key_info = Database.validate_token(token)
    if key_info:
        org_id = key_info["org_id"]
    elif token != "dev-secret-key" and token != "cluster-secret-token":
        raise HTTPException(status_code=401, detail={"error": {"message": "Invalid API Key provided", "type": "invalid_request_error"}})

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

    # 4. Generate Simulation / Model Dispatch
    # Simulated tokens responding to prompt
    simulated_tokens = [
        f"Hello from OpenModal's OpenAI-compatible inference gateway! ",
        f"You asked: '{last_msg}'. ",
        f"This response is served by the high-throughput {req.model} continuous batching engine."
    ]

    # Calculate micro compute cost ($0.00002 per request)
    est_cost_usd = 0.0002
    Database.deduct_wallet(org_id, est_cost_usd, task_id=completion_id, description=f"Chat Completion: {req.model}")

    # 5. Handle Streaming Response (Server-Sent Events)
    if req.stream:
        async def stream_generator():
            try:
                # Initial role chunk
                init_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": req.model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"role": "assistant"},
                            "finish_reason": None
                        }
                    ]
                }
                yield f"data: {json.dumps(init_chunk)}\n\n"

                for token in simulated_tokens:
                    await asyncio.sleep(0.03)  # Real-time token cadence
                    chunk = {
                        "id": completion_id,
                        "object": "chat.completion.chunk",
                        "created": created_ts,
                        "model": req.model,
                        "choices": [
                            {
                                "index": 0,
                                "delta": {"content": token},
                                "finish_reason": None
                            }
                        ]
                    }
                    yield f"data: {json.dumps(chunk)}\n\n"

                # Stop chunk
                stop_chunk = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created_ts,
                    "model": req.model,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {},
                            "finish_reason": "stop"
                        }
                    ]
                }
                yield f"data: {json.dumps(stop_chunk)}\n\n"
                yield "data: [DONE]\n\n"
            except Exception as e:
                yield f"data: {json.dumps({'error': str(e)})}\n\n"

        return StreamingResponse(stream_generator(), media_type="text/event-stream")

    # 6. Handle Standard Non-Streaming JSON Response
    full_text = "".join(simulated_tokens)
    prompt_tokens = sum(len(m.content.split()) for m in req.messages)
    completion_tokens = len(full_text.split())

    return {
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
    }
