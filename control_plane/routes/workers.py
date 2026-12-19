import asyncio
import logging
import json
import os
import time
from contextlib import suppress
from typing import Optional
from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Query
from ..state import state, WorkerInfo
from ..auth import verify_cluster_token, websocket_credentials
from ..durable_scheduler import DurableScheduler
from ..security import AuditLog, WorkerIdentityManager

log = logging.getLogger("fereld.workers")

router = APIRouter()

# A revocation committed by another replica is noticed within this many seconds.
REVOCATION_POLL_SECONDS = float(os.getenv("FERELD_WORKER_REVOCATION_POLL_SECONDS", "2"))
_revocation_task: Optional[asyncio.Task] = None


async def close_revoked_workers() -> list:
    """Disconnects locally connected workers whose identity was revoked on any replica."""
    revoked = await asyncio.to_thread(WorkerIdentityManager.revoked_among, list(state.worker_sockets.keys()))
    for worker_id in revoked:
        socket = state.worker_sockets.get(worker_id)
        if socket is None:
            continue
        await state.unregister_worker(worker_id, reason="Worker identity revoked")
        with suppress(RuntimeError, OSError):
            await socket.close(code=4003, reason="Worker identity revoked")
    return revoked


async def _revocation_loop(interval: float) -> None:
    while True:
        await asyncio.sleep(interval)
        try:
            await close_revoked_workers()
        except Exception:
            log.warning("Worker revocation sweep failed", exc_info=True)


def start_revocation_sweep(interval: float = REVOCATION_POLL_SECONDS) -> None:
    global _revocation_task
    if _revocation_task is None or _revocation_task.done():
        _revocation_task = asyncio.create_task(_revocation_loop(interval))


async def stop_revocation_sweep() -> None:
    global _revocation_task
    task, _revocation_task = _revocation_task, None
    if task and not task.done():
        task.cancel()
        with suppress(asyncio.CancelledError, Exception):
            await task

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
        if isinstance(handshake.get("active_task_ids"), list):
            # Tasks still leased to this worker id that the connecting process does not hold were
            # lost with a previous process: recover them now instead of renewing their leases.
            reclaimed = DurableScheduler.release_unreported_worker_tasks(worker_id, handshake["active_task_ids"])
            await state.apply_lease_reclaim(reclaimed)
            worker_info.active_tasks = reclaimed["kept"]
        if not await state.register_worker(worker_info, websocket):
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
            data_raw = await websocket.receive_text()
            data = json.loads(data_raw)
            msg_type = data.get("type")
            task_id = data.get("task_id")
            if state.worker_sockets.get(worker_id) is not websocket:
                return
            if msg_type in ("LOG", "YIELD", "TASK_COMPLETE", "TASK_FAILED", "ASGI_WS_EVENT"):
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

    except WebSocketDisconnect:
        if worker_id and state.worker_sockets.get(worker_id) is websocket:
            await state.unregister_worker(worker_id, reason="WebSocket disconnected")
    except Exception as e:
        if worker_id and state.worker_sockets.get(worker_id) is websocket:
            await state.unregister_worker(worker_id, reason=f"worker stream error: {e}")
        log.warning("Worker socket error: %s", e)
        if worker_id and state.worker_sockets.get(worker_id) is websocket:
            await state.unregister_worker(worker_id)

