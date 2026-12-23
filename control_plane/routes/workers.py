import asyncio
import logging
import json
import time
from typing import Optional
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from ..state import state, WorkerInfo
from ..auth import verify_cluster_token, websocket_credentials
from ..durable_scheduler import DurableScheduler
from ..security import AuditLog, WorkerIdentityManager

log = logging.getLogger("fereld.workers")

router = APIRouter()

@router.websocket("/ws/worker")
async def worker_websocket(websocket: WebSocket, token: Optional[str] = Query(None)):
    token, accept_proto = websocket_credentials(websocket, token)
    enrolled_identity = WorkerIdentityManager.verify_worker_credential(None, token)
    if not verify_cluster_token(token) and not enrolled_identity:
        await websocket.close(code=4001, reason="Unauthorized cluster token")
        return

    await websocket.accept(subprotocol=accept_proto)
    worker_id = None

    try:
        # First message must be registration handshake
        handshake_raw = await websocket.receive_text()
        handshake = json.loads(handshake_raw)

        if handshake.get("type") != "REGISTER":
            await websocket.close(code=4002, reason="Invalid handshake")
            return

        worker_id = handshake.get("worker_id")
        if not worker_id or not isinstance(worker_id, str):
            await websocket.close(code=4002, reason="Missing worker_id")
            return
        if enrolled_identity and enrolled_identity["worker_id"] != worker_id:
            await websocket.close(code=4003, reason="Worker credential mismatch")
            return
        worker_info = WorkerInfo(
            worker_id=worker_id,
            hostname=handshake.get("hostname", "unknown"),
            gpus=handshake.get("gpus", []),
            cpu_count=handshake.get("cpu_count", 1),
            ram_gb=handshake.get("ram_gb", 1.0),
            max_containers=handshake.get("max_containers", 4),
            region=handshake.get("region", "local"),
            sandbox_runtimes=handshake.get("sandbox_runtimes", ["docker"])
        )
        attempts = handshake.get("attempts", {})
        if not isinstance(attempts, dict) or any(type(fence) is not int for fence in attempts.values()):
            await websocket.close(code=4002, reason="Invalid attempt inventory")
            return
        if not await state.register_worker(worker_info, websocket, attempts):
            AuditLog.record(actor_id=worker_id, actor_role="worker", action="WORKER_REGISTER", resource_type="worker", resource_id=worker_id, status="DENIED")
            await websocket.close(code=4003, reason="Worker identity revoked")
            return

        # Confirm registration to the agent
        await websocket.send_json({
            "type": "REGISTERED",
            "worker_id": worker_id,
            "region": worker_info.region,
            "status": "ready"
        })

        # Main message processing loop from worker
        while True:
            try:
                data_raw = await asyncio.wait_for(websocket.receive_text(), timeout=5)
            except asyncio.TimeoutError:
                data_raw = None
            if WorkerIdentityManager.is_worker_revoked(worker_id):
                await websocket.close(code=4003, reason="Worker identity revoked")
                return
            if data_raw is None:
                continue
            data = json.loads(data_raw)
            msg_type = data.get("type")
            task_id = data.get("task_id")
            if state.worker_sockets.get(worker_id) is not websocket:
                return
            terminal = msg_type in ("TASK_COMPLETE", "TASK_FAILED")
            if terminal or msg_type in ("TASK_HEARTBEAT", "RENEW_LEASE"):
                if not task_id or not isinstance(data.get("attempt_id"), str) or not data["attempt_id"] or type(data.get("fencing_token")) is not int:
                    await websocket.close(code=4002, reason="Missing task attempt or fence")
                    return
            if msg_type in ("LOG", "YIELD", "ASGI_WS_EVENT"):
                task = state.tasks.get(task_id)
                if not task or task.status != "RUNNING" or task.worker_id != worker_id:
                    continue

            if msg_type == "HEARTBEAT":
                sent_ts = data.get("timestamp")
                ping_ms = round((time.time() - sent_ts) * 1000, 1) if sent_ts else 1.0
                state.update_heartbeat(worker_id, ping_ms=ping_ms)
                continue

            elif msg_type in ("TASK_HEARTBEAT", "RENEW_LEASE"):
                ok = DurableScheduler.renew_task_lease(
                    task_id=task_id,
                    worker_id=worker_id,
                    attempt_id=data.get("attempt_id"),
                    fencing_token=data.get("fencing_token"),
                )
                if not ok:
                    await websocket.send_json({
                        "type": "LEASE_REJECTED",
                        "task_id": task_id,
                        "attempt_id": data.get("attempt_id"),
                        "fencing_token": data.get("fencing_token"),
                    })
                continue

            elif msg_type == "SHELL_OUTPUT":
                session_id = data.get("session_id")
                out_chunk = data.get("data", "")
                subscribers = state.client_subscribers.get(session_id, [])
                for sub in subscribers:
                    try:
                        await sub.send_text(out_chunk)
                    except Exception:
                        pass

            elif msg_type == "LOG":
                t = state.tasks.get(task_id)
                if t and ((t.lease_owner and t.lease_owner != worker_id) or (data.get("fencing_token") is not None and int(data.get("fencing_token")) != int(t.fencing_token or 0))):
                    continue
                log_chunk = data.get("data", "")
                await state.broadcast_log(task_id, log_chunk)

            elif msg_type == "YIELD":
                t = state.tasks.get(task_id)
                if t and ((t.lease_owner and t.lease_owner != worker_id) or (data.get("fencing_token") is not None and int(data.get("fencing_token")) != int(t.fencing_token or 0))):
                    continue
                yield_b64 = data.get("data_b64", "")
                await state.broadcast_yield(task_id, yield_b64, data_json=data.get("data_json"))

            elif msg_type == "TASK_COMPLETE":
                result_b64 = data.get("result_b64", "")
                await state.notify_task_complete(
                    task_id,
                    result_b64,
                    result_json=data.get("result_json"),
                    worker_id=worker_id,
                    attempt_id=data.get("attempt_id"),
                    fencing_token=data.get("fencing_token"),
                )

            elif msg_type == "TASK_FAILED":
                error_text = data.get("error", "Execution failed")
                debug_ctx = data.get("debug_context")
                await state.notify_task_failed(
                    task_id,
                    error_text,
                    debug_context=debug_ctx,
                    worker_id=worker_id,
                    attempt_id=data.get("attempt_id"),
                    fencing_token=data.get("fencing_token"),
                )

            elif msg_type == "ASGI_WS_EVENT":
                q = state.asgi_ws_out_queues.get(task_id)
                if q:
                    q.put_nowait(data.get("event") or {})

            elif msg_type == "SANDBOX_RESPONSE":
                req_id = data.get("request_id")
                if req_id:
                    state.set_sandbox_response(req_id, data)

            elif msg_type == "DEBUG_RESPONSE":
                req_id = data.get("request_id")
                if req_id:
                    state.set_debug_response(req_id, data)

            if terminal:
                # Both committed and stale attempts are final. A database error leaves
                # the report unacknowledged so the agent can resend after reconnect.
                await websocket.send_json({"type": "TASK_ACK", "attempt_id": data["attempt_id"]})

    except WebSocketDisconnect:
        pass
    except Exception as exc:
        log.warning("Worker socket error: %s", exc)
    finally:
        if worker_id and state.worker_sockets.get(worker_id) is websocket:
            await state.unregister_worker(worker_id, socket=websocket)
