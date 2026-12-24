import json
import logging
import uuid
from typing import Optional
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from ..state import state
from ..auth import verify_ws_token, websocket_credentials

router = APIRouter()
log = logging.getLogger("fereld.shell")

@router.websocket("/ws/shell")
async def shell_websocket(
    websocket: WebSocket,
    token: Optional[str] = Query(None),
    image: str = Query("python:3.10-slim"),
    gpu: str = Query("false")
):
    token, accept_proto = websocket_credentials(websocket, token)
    if not verify_ws_token(token, required_role="member"):
        await websocket.close(code=4001, reason="Unauthorized")
        return

    await websocket.accept(subprotocol=accept_proto)

    use_gpu = gpu.lower() in ("true", "1", "yes", "apple", "4090", "a100")
    req_gpu = gpu if gpu not in ("true", "1", "false", "0") else (True if use_gpu else False)

    worker = state.find_available_worker(require_gpu=req_gpu)
    if not worker or worker.worker_id not in state.worker_sockets:
        await websocket.send_text("\033[31m[Fereld] No available worker found for interactive shell.\033[0m\r\n")
        await websocket.close(code=4004)
        return

    session_id = f"shell-{uuid.uuid4().hex[:8]}"
    worker_ws = state.worker_sockets[worker.worker_id]

    await websocket.send_text(f"\033[36m[Fereld Shell]\033[0m Spawning session on worker \033[33m{worker.worker_id}\033[0m ({worker.hostname})...\r\n")

    # Register active client subscriber before spawning
    state.client_subscribers[session_id] = [websocket]

    # Order worker to start interactive shell
    await worker_ws.send_json({
        "type": "START_SHELL",
        "session_id": session_id,
        "image": image,
        "gpu": req_gpu
    })

    # Bridge bidirectional I/O between Client WebSocket and Worker WebSocket
    async def client_to_worker():
        try:
            while True:
                msg = await websocket.receive_text()
                if msg.startswith('{"type": "resize"'):
                    try:
                        p = json.loads(msg)
                        await worker_ws.send_json({
                            "type": "SHELL_RESIZE",
                            "session_id": session_id,
                            "rows": p.get("rows", 24),
                            "cols": p.get("cols", 80)
                        })
                        continue
                    except Exception:
                        pass

                await worker_ws.send_json({
                    "type": "SHELL_INPUT",
                    "session_id": session_id,
                    "data": msg
                })
        except WebSocketDisconnect:
            pass

    try:
        await client_to_worker()
    except Exception:
        log.warning("Shell session %s ended unexpectedly", session_id, exc_info=True)
    finally:
        # However the session ended, the worker must remove its container.
        try:
            await worker_ws.send_json({"type": "STOP_SHELL", "session_id": session_id})
        except Exception:
            log.warning("Could not tell the worker to stop shell session %s", session_id, exc_info=True)
        if session_id in state.client_subscribers:
            del state.client_subscribers[session_id]
