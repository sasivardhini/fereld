import logging
import asyncio
import json
import time
from typing import Dict, List, Optional, Any, Union
from fastapi import HTTPException, WebSocket
from pydantic import BaseModel, Field
from .database import Database, init_db
from .security import WorkerIdentityManager
from .volume_access import authorize_volume_mounts
from .durable_scheduler import DurableScheduler, DEFAULT_LEASE_TTL_SECONDS, _gpu_matches, _parse_gpu_requirement
from .gpu_manager import GPUInventoryManager
from .ha_coordinator import HACoordinator

log = logging.getLogger("fereld.state")

class WorkerInfo(BaseModel):
    worker_id: str
    hostname: str
    gpus: List[Dict[str, Any]] = Field(default_factory=list)
    cpu_count: int = 1
    ram_gb: float = 1.0
    max_containers: int = 4
    active_tasks: int = 0
    total_tasks_completed: int = 0
    region: str = "local"
    sandbox_runtimes: List[str] = Field(default_factory=lambda: ["docker"])
    ping_ms: float = 1.0
    connected_at: float = Field(default_factory=time.time)
    last_heartbeat: float = Field(default_factory=time.time)

class WebEndpointRecord(BaseModel):
    org_id: str = "default-org"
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
    invocation_meta: Dict[str, Any] = Field(default_factory=dict)
    payload_b64: str
    registered_at: float = Field(default_factory=time.time)
    total_invocations: int = 0

class TaskRecord(BaseModel):
    task_id: str
    org_id: str = "default-org"
    idempotency_key: Optional[str] = None
    app_name: str
    function_name: str
    image: str
    image_recipe: Optional[Dict[str, Any]] = None
    volumes: Dict[str, Any] = Field(default_factory=dict)
    gpu: Union[bool, str] = False
    cpu: Optional[float] = None
    memory: Optional[str] = None
    retries: int = 0
    retries_remaining: int = 0
    retry_backoff: float = 2.0
    retry_count: int = 0
    max_worker_recoveries: int = 2
    worker_recovery_count: int = 0
    attempt_count: int = 1
    concurrency_limit: Optional[int] = None
    timeout: int = 300
    keep_warm: int = 0
    mounts: List[Dict[str, Any]] = Field(default_factory=list)
    ports: List[int] = Field(default_factory=list)
    env: Dict[str, str] = Field(default_factory=dict)
    secrets: List[Dict[str, Any]] = Field(default_factory=list)
    region: Optional[str] = None
    sandbox: str = "docker"  # 'docker' or 'microvm'
    payload_b64: Optional[str] = ""
    invocation: Optional[Dict[str, Any]] = None
    status: str = "QUEUED"  # QUEUED, RUNNING, COMPLETED, FAILED, CANCELED
    worker_id: Optional[str] = None
    created_at: float = Field(default_factory=time.time)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    logs: List[str] = Field(default_factory=list)
    result_b64: Optional[str] = None
    result_json: Optional[str] = None
    error: Optional[str] = None
    debug_context: Optional[Dict[str, Any]] = None
    attempt_id: Optional[str] = None
    fencing_token: int = 0
    lease_owner: Optional[str] = None
    lease_expires_at: Optional[float] = None
    heartbeat_at: Optional[float] = None
    next_retry_at: Optional[float] = None
    priority: int = 0
    deadline_at: Optional[float] = None
    dead_lettered: bool = False
    dead_letter_reason: Optional[str] = None


def public_task_view(task: "TaskRecord") -> Dict[str, Any]:
    """A task as API clients see it: env values and inline secret values (resolved secrets, the task
    store token) are only sent to the worker that runs the task, never returned over the API."""
    data = task.model_dump()
    data["env"] = {k: "[REDACTED]" for k in (data.get("env") or {})}
    data["secrets"] = [
        {**s, "env_vars": {k: "[REDACTED]" for k in s["env_vars"]}} if isinstance(s, dict) and isinstance(s.get("env_vars"), dict) else s
        for s in (data.get("secrets") or [])
    ]
    return data

class SystemState:
    def __init__(self):
        init_db()
        self.workers: Dict[str, WorkerInfo] = {}
        self.worker_sockets: Dict[str, WebSocket] = {}
        self.tasks: Dict[str, TaskRecord] = {}
        self.web_endpoints: Dict[str, WebEndpointRecord] = {}
        self.client_subscribers: Dict[str, List[WebSocket]] = {}
        self.task_wait_events: Dict[str, asyncio.Event] = {}
        self.task_yield_queues: Dict[str, asyncio.Queue] = {}
        self.asgi_ws_out_queues: Dict[str, asyncio.Queue] = {}
        self.sandbox_wait_events: Dict[str, asyncio.Event] = {}
        self.sandbox_responses: Dict[str, Any] = {}
        self.debug_wait_events: Dict[str, asyncio.Event] = {}
        self.debug_responses: Dict[str, Any] = {}
        self.pending_queue: List[str] = []
        self.lock = asyncio.Lock()
        self._load_from_db()

    def set_debug_response(self, req_id: str, data: Any):
        self.debug_responses[req_id] = data
        if req_id in self.debug_wait_events:
            self.debug_wait_events[req_id].set()

    async def await_debug_response(self, req_id: str, timeout: float = 15.0) -> Optional[Any]:
        ev = asyncio.Event()
        self.debug_wait_events[req_id] = ev
        try:
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return self.debug_responses.pop(req_id, None)
        except asyncio.TimeoutError:
            return None
        finally:
            self.debug_wait_events.pop(req_id, None)

    def set_sandbox_response(self, req_id: str, data: Any):
        self.sandbox_responses[req_id] = data
        if req_id in self.sandbox_wait_events:
            self.sandbox_wait_events[req_id].set()

    async def await_sandbox_response(self, req_id: str, timeout: float = 30.0) -> Optional[Any]:
        ev = asyncio.Event()
        self.sandbox_wait_events[req_id] = ev
        try:
            if req_id not in self.sandbox_responses:
                await asyncio.wait_for(ev.wait(), timeout=timeout)
            return self.sandbox_responses.pop(req_id, None)
        except asyncio.TimeoutError:
            return None
        finally:
            self.sandbox_wait_events.pop(req_id, None)

    def _load_from_db(self):
        """Restore past tasks, recoverable QUEUED tasks, and registered endpoints from SQLite."""
        try:
            self.tasks.clear()
            self.pending_queue.clear()
            self.web_endpoints.clear()

            # Restore every active task, independent of recent history limits.
            db_tasks = {t["task_id"]: t for t in Database.get_all_tasks(limit=250, include_queued=True)}
            if hasattr(Database, "get_active_tasks"):
                db_tasks.update({t["task_id"]: t for t in Database.get_active_tasks()})
            queued_to_restore = []
            for t in db_tasks.values():
                rec = TaskRecord(**t)
                self.tasks[rec.task_id] = rec
                if rec.status == "QUEUED" and rec.payload_b64:
                    queued_to_restore.append(rec)

            queued_to_restore.sort(key=lambda r: r.created_at)
            for rec in queued_to_restore:
                if rec.task_id not in self.pending_queue:
                    self.pending_queue.append(rec.task_id)

            db_endpoints = Database.load_endpoints()
            for ep in db_endpoints:
                key = f"{ep['app_name']}/{ep['function_name']}"
                self.web_endpoints[key] = WebEndpointRecord(**ep)
        except Exception as e:
            log.warning("Could not load state from the database: %s", e)

    async def register_worker(self, info: WorkerInfo, ws: WebSocket) -> bool:
        async with self.lock:
            # A revocation can commit while the handshake is waiting for this lock.
            if WorkerIdentityManager.is_worker_revoked(info.worker_id):
                return False
            self.workers[info.worker_id] = info
            self.worker_sockets[info.worker_id] = ws
            DurableScheduler.upsert_worker_state(
                worker_id=info.worker_id,
                hostname=info.hostname,
                region=info.region,
                gpus=info.gpus,
                cpu_count=info.cpu_count,
                ram_gb=info.ram_gb,
                max_containers=info.max_containers,
                ping_ms=info.ping_ms,
            )
            HACoordinator.set_worker_owner_node(info.worker_id)
            gpu_desc = ", ".join(g.get("name", "GPU") for g in info.gpus) if info.gpus else "None"
            log.info("Worker %s registered (%s), GPUs: [%s]", info.worker_id, info.hostname, gpu_desc)
        if self.pending_queue:
            asyncio.create_task(self.dispatch_next_pending())

        return True

    def _recover_or_fail_worker_tasks_locked(self, worker_id: str, reason: str) -> tuple[bool, list[dict]]:
        """
        Re-queues or explicitly fails RUNNING tasks owned by a lost worker while holding self.lock.
        Returns (should_dispatch_pending, fail_notifications_to_emit).
        """
        should_dispatch = False
        fail_notifications = []

        for task in self.tasks.values():
            if task.status != "RUNNING" or task.worker_id != worker_id:
                continue

            if task.task_id in self.asgi_ws_out_queues:
                try:
                    self.asgi_ws_out_queues[task.task_id].put_nowait({
                        "event": "close",
                        "code": 1011,
                        "reason": f"Worker disconnected ({reason})",
                    })
                except Exception:
                    pass

            GPUInventoryManager.release_gpu(task.task_id)

            has_payload = bool(task.payload_b64)
            can_recover = (
                has_payload
                and (not task.invocation or task.invocation.get("mode") != "asgi_ws")
                and task.worker_recovery_count < task.max_worker_recoveries
            )
            DurableScheduler.close_running_attempt(task.attempt_id, "WORKER_LOST", f"Worker '{worker_id}' lost ({reason})")
            if can_recover:
                # attempt_count is incremented by the next claim, not here.
                task.worker_recovery_count += 1
                task.status = "QUEUED"
                task.worker_id = None
                task.started_at = None
                rec_msg = (
                    f"\n[Recovery] Worker '{worker_id}' lost ({reason}). "
                    f"Re-queuing task {task.task_id[:8]} (attempt {task.attempt_count + 1}, "
                    f"recovery {task.worker_recovery_count}/{task.max_worker_recoveries})...\n"
                )
                task.logs.append(rec_msg)
                Database.save_task(task.dict())
                if task.task_id not in self.pending_queue:
                    self.pending_queue.append(task.task_id)
                should_dispatch = True
                log.warning("Task %s requeued after losing worker %s (%s)", task.task_id[:8], worker_id, reason)
            else:
                err_msg = (
                    f"Worker '{worker_id}' lost ({reason}); "
                    f"bounded recovery attempts ({task.max_worker_recoveries}) exhausted"
                    if has_payload
                    else f"Worker '{worker_id}' lost ({reason}) and task cannot be recovered without payload"
                )
                task.status = "FAILED"
                task.worker_id = None
                task.completed_at = time.time()
                task.error = err_msg
                Database.save_task(task.dict())
                Database.record_compute_telemetry(task.dict())
                fail_notifications.append({"task": task, "error": err_msg})
                log.warning("Task %s failed: %s", task.task_id[:8], err_msg)

        return should_dispatch, fail_notifications

    async def _emit_terminal_failure(self, task: TaskRecord, error: str):
        if task.task_id in self.task_wait_events:
            self.task_wait_events[task.task_id].set()
        if task.task_id in self.task_yield_queues:
            self.task_yield_queues[task.task_id].put_nowait(None)
        if task.task_id in self.asgi_ws_out_queues:
            self.asgi_ws_out_queues[task.task_id].put_nowait({"event": "close", "code": 1011, "reason": error})

        subscribers = self.client_subscribers.get(task.task_id, [])
        for ws in list(subscribers):
            try:
                err_msg = {"type": "error", "error": error}
                if task.debug_context:
                    err_msg["debug_context"] = task.debug_context
                await ws.send_json(err_msg)
            except Exception:
                pass

    async def unregister_worker(self, worker_id: str, reason: str = "WebSocket disconnected"):
        should_dispatch = False
        fail_notifications = []
        async with self.lock:
            if worker_id in self.workers:
                del self.workers[worker_id]
            if worker_id in self.worker_sockets:
                del self.worker_sockets[worker_id]
            DurableScheduler.mark_worker_offline(worker_id)
            log.info("Worker %s disconnected", worker_id)
            should_dispatch, fail_notifications = self._recover_or_fail_worker_tasks_locked(worker_id, reason)

        for item in fail_notifications:
            await self._emit_terminal_failure(item["task"], item["error"])
        if should_dispatch:
            await self.dispatch_next_pending()

    def find_available_worker(self, require_gpu: Union[bool, str, None] = False, require_region: Optional[str] = None) -> Optional[WorkerInfo]:
        """
        Finds the most suitable active worker node based on GPU and geographic region requirements:
        - require_gpu: Model name match or boolean
        - require_region: e.g. 'us-east', 'eu-west', 'local'
        """
        candidates = []
        for w in self.workers.values():
            # Filter by region if requested
            if require_region:
                if w.region.lower() != require_region.lower():
                    continue

            if _gpu_matches(w.gpus, require_gpu):
                candidates.append(w)

        if not candidates:
            return None

        # Filter workers that still have available concurrency capacity
        available = [w for w in candidates if w.active_tasks < w.max_containers]
        if available:
            available.sort(key=lambda x: (x.active_tasks, x.ping_ms))
            return available[0]

        return None

    def find_worker_and_reserve_gpus(
        self,
        require_gpu: Union[bool, str, None],
        task_id: str,
        require_region: Optional[str] = None,
    ) -> tuple[Optional[WorkerInfo], List[str]]:
        """
        Picks a worker for a task sent outside the durable queue and reserves its GPU
        devices, so the worker receives the UUIDs it requires. Skips workers whose
        matching devices are all reserved. Returns (worker, device_uuids).
        """
        if _parse_gpu_requirement(require_gpu)[0] <= 0:
            return self.find_available_worker(require_gpu=require_gpu, require_region=require_region), []
        candidates = [
            w for w in self.workers.values()
            if (not require_region or w.region.lower() == require_region.lower())
            and _gpu_matches(w.gpus, require_gpu)
            and w.active_tasks < w.max_containers
        ]
        candidates.sort(key=lambda x: (x.active_tasks, x.ping_ms))
        for w in candidates:
            uuids = GPUInventoryManager.reserve_worker_gpus(w.worker_id, task_id, require_gpu)
            if uuids is not None:
                return w, uuids
        return None, []

    def update_heartbeat(self, worker_id: str, ping_ms: float = 1.0):
        if worker_id in self.workers:
            self.workers[worker_id].last_heartbeat = time.time()
            self.workers[worker_id].ping_ms = ping_ms
        DurableScheduler.update_worker_heartbeat(worker_id, ping_ms=ping_ms)
        DurableScheduler.renew_worker_leases(worker_id)

    async def check_evict_dead_workers(self, timeout_seconds: float = 90.0) -> List[str]:
        now = time.time()
        evicted = []
        should_dispatch = False
        fail_notifications = []
        async with self.lock:
            for wid, w in list(self.workers.items()):
                if now - w.last_heartbeat > timeout_seconds:
                    log.warning("Evicting worker %s: no heartbeat for %ds", wid, int(now - w.last_heartbeat))
                    evicted.append(wid)
                    if wid in self.worker_sockets:
                        try:
                            await self.worker_sockets[wid].close()
                        except Exception:
                            pass
                        del self.worker_sockets[wid]
                    del self.workers[wid]
                    d, fails = self._recover_or_fail_worker_tasks_locked(wid, "heartbeat timeout")
                    should_dispatch = should_dispatch or d
                    fail_notifications.extend(fails)

        for item in fail_notifications:
            await self._emit_terminal_failure(item["task"], item["error"])
        if should_dispatch:
            asyncio.create_task(self.dispatch_next_pending())

        return evicted

    def get_active_function_count(self, app_name: str, function_name: str, org_id: str = "default-org") -> int:
        """Returns the number of currently running tasks for a specific app and function."""
        return sum(
            1 for t in self.tasks.values()
            if t.status == "RUNNING" and t.app_name == app_name and t.function_name == function_name and t.org_id == org_id
        )

    async def dispatch_next_pending(self):
        """Attempts to atomically claim and dispatch queued tasks when worker capacity is available."""
        dispatched_payloads = []
        async with self.lock:
            # Ensure any in-memory-only queued tasks (e.g. unit test fixtures) are persisted for durable claim
            for q_tid in list(self.pending_queue):
                q_task = self.tasks.get(q_tid)
                if q_task and q_task.status == "QUEUED":
                    DurableScheduler.enqueue_task(q_task.model_dump())

            # Sort workers by lowest active_tasks and lowest ping for balanced placement
            workers_sorted = sorted(
                [w for w in self.workers.values() if w.worker_id in self.worker_sockets and w.active_tasks < w.max_containers],
                key=lambda x: (x.active_tasks, x.ping_ms),
            )
            for worker in workers_sorted:
                while worker.active_tasks < worker.max_containers:
                    claimed = DurableScheduler.claim_next_task_for_worker(
                        worker_id=worker.worker_id,
                        worker_gpus=worker.gpus,
                        worker_region=worker.region,
                        max_containers=worker.max_containers,
                        cpu_count=worker.cpu_count,
                        ram_gb=worker.ram_gb,
                        lease_ttl=DEFAULT_LEASE_TTL_SECONDS,
                    )
                    if not claimed:
                        break
                    tid = claimed["task_id"]
                    if tid in self.pending_queue:
                        self.pending_queue.remove(tid)

                    task = self.tasks.get(tid)
                    if task:
                        task.status = "RUNNING"
                        task.worker_id = worker.worker_id
                        task.lease_owner = worker.worker_id
                        task.attempt_id = claimed.get("attempt_id")
                        task.fencing_token = claimed.get("fencing_token", 1)
                        task.attempt_count = claimed.get("attempt_count", 1)
                        task.lease_expires_at = claimed.get("lease_expires_at")
                        task.heartbeat_at = claimed.get("heartbeat_at")
                        task.started_at = claimed.get("started_at")
                    else:
                        task = TaskRecord(**claimed)
                        self.tasks[tid] = task

                    worker.active_tasks += 1
                    ws = self.worker_sockets[worker.worker_id]
                    msg = {
                        "type": "RUN_TASK",
                        "task_id": task.task_id,
                        "attempt_id": task.attempt_id,
                        "fencing_token": task.fencing_token,
                        "lease_ttl": DEFAULT_LEASE_TTL_SECONDS,
                        "org_id": task.org_id,
                        "app_name": task.app_name,
                        "function_name": task.function_name,
                        "image": task.image,
                        "image_recipe": task.image_recipe,
                        "volumes": task.volumes,
                        "gpu": task.gpu,
                        "allocated_gpu_uuids": claimed.get("allocated_gpu_uuids", []),
                        "cpu": task.cpu,
                        "memory": task.memory,
                        "timeout": task.timeout,
                        "keep_warm": task.keep_warm,
                        "mounts": task.mounts,
                        "ports": task.ports,
                        "env": task.env,
                        "region": task.region,
                        "sandbox": task.sandbox,
                        "payload_b64": task.payload_b64,
                    }
                    if task.invocation is not None:
                        msg["invocation"] = task.invocation
                    dispatched_payloads.append((task, worker, ws, msg))
                    log.info("Dispatched queued task %s to worker %s (fence %s)", tid[:8], worker.worker_id, task.fencing_token)

        for task, worker, ws, msg in dispatched_payloads:
            try:
                authorize_volume_mounts(task.volumes, task.org_id)
            except HTTPException as exc:
                await self.notify_task_failed(
                    task.task_id, str(exc.detail), worker_id=worker.worker_id,
                    attempt_id=task.attempt_id, fencing_token=task.fencing_token,
                )
                continue
            try:
                await ws.send_json(msg)
            except Exception as e:
                await self.unregister_worker(worker.worker_id, reason=f"dispatch send failed: {e}")

    async def apply_lease_reclaim(self, reclaimed: dict) -> None:
        """Mirrors durable lease reclaims (requeued / dead-lettered tasks) into in-memory state."""
        failed = []
        async with self.lock:
            for rt in reclaimed.get("requeued", []):
                t = self.tasks.get(rt["task_id"])
                if t:
                    t.status, t.worker_id, t.lease_owner, t.attempt_id = "QUEUED", None, None, None
                    t.worker_recovery_count = rt.get("worker_recovery_count", t.worker_recovery_count)
                if rt["task_id"] not in self.pending_queue:
                    self.pending_queue.append(rt["task_id"])
            for ft in reclaimed.get("failed", []):
                t = self.tasks.get(ft["task_id"])
                if t:
                    t.status, t.error = "FAILED", ft.get("error")
                    failed.append(t)
        for t in failed:
            await self._emit_terminal_failure(t, t.error or "Lease expired")

    async def note_remote_cancel(self, task_id: Optional[str], worker_id: str) -> None:
        """Mirrors a cancel committed by another replica into this replica's in-memory view."""
        async with self.lock:
            task = self.tasks.get(task_id) if task_id else None
            if task and task.status in ("QUEUED", "RUNNING"):
                was_running = task.status == "RUNNING"
                task.status = "CANCELED"
                task.completed_at = time.time()
                task.error = "Canceled by user"
                if task_id in self.pending_queue:
                    self.pending_queue.remove(task_id)
                if was_running and worker_id in self.workers:
                    self.workers[worker_id].active_tasks = max(0, self.workers[worker_id].active_tasks - 1)
        if task_id and task_id in self.task_wait_events:
            self.task_wait_events[task_id].set()

    async def send_to_worker(self, worker_id: str, payload: dict) -> bool:
        """Sends a command to a worker locally or routes it across control-plane replicas."""
        ws = self.worker_sockets.get(worker_id)
        if ws:
            try:
                await ws.send_json(payload)
                return True
            except Exception:
                log.warning("Could not send %s to worker %s", payload.get("type"), worker_id, exc_info=True)
                return False
        owner_node = HACoordinator.get_worker_owner_node(worker_id)
        if owner_node and owner_node != HACoordinator.get_node_id():
            HACoordinator.enqueue_replica_message(owner_node, worker_id, payload)
            return True
        return False

    async def broadcast_log(self, task_id: str, log_chunk: str):
        if task_id in self.tasks:
            self.tasks[task_id].logs.append(log_chunk)

        subscribers = self.client_subscribers.get(task_id, [])
        dead_subs = []
        for ws in subscribers:
            try:
                await ws.send_json({"type": "log", "data": log_chunk})
            except Exception:
                dead_subs.append(ws)

        for ws in dead_subs:
            subscribers.remove(ws)

    async def broadcast_yield(self, task_id: str, data_b64: str, data_json: Optional[str] = None):
        """Broadcasts yielded generator token directly to subscribers without unpickling on the control plane."""
        if task_id in self.task_yield_queues:
            parsed_val: Any = None
            if data_json is not None:
                try:
                    parsed_val = json.loads(data_json)
                except Exception:
                    parsed_val = data_json
            else:
                parsed_val = data_b64
            self.task_yield_queues[task_id].put_nowait(parsed_val)

        subscribers = self.client_subscribers.get(task_id, [])
        dead_subs = []
        for ws in subscribers:
            try:
                await ws.send_json({"type": "yield", "data_b64": data_b64})
            except Exception:
                dead_subs.append(ws)

        for ws in dead_subs:
            subscribers.remove(ws)

    async def notify_task_complete(
        self,
        task_id: str,
        result_b64: str,
        result_json: Optional[str] = None,
        worker_id: Optional[str] = None,
        attempt_id: Optional[str] = None,
        fencing_token: Optional[int] = None,
        source_worker: Optional[str] = None,
    ) -> bool:
        async with self.lock:
            task = self.tasks.get(task_id)
            effective_worker = worker_id or source_worker or (task.lease_owner if task else None) or (task.worker_id if task else None)
            if effective_worker:
                res = DurableScheduler.complete_task_attempt(
                    task_id=task_id,
                    worker_id=effective_worker,
                    result_b64=result_b64,
                    result_json=result_json,
                    attempt_id=attempt_id,
                    fencing_token=fencing_token,
                )
                if not res["accepted"]:
                    if res["reason"] == "task_not_found" and task and task.status == "RUNNING" and task.worker_id == effective_worker:
                        pass
                    else:
                        log.warning("Rejected completion of task %s from worker %s (fence %s): %s", task_id[:8], effective_worker, fencing_token, res["reason"])
                        return False

            if task:
                task.status = "COMPLETED"
                task.completed_at = time.time()
                task.result_b64 = result_b64
                if result_json is not None:
                    task.result_json = result_json
                if task.worker_id and task.worker_id in self.workers:
                    self.workers[task.worker_id].active_tasks = max(0, self.workers[task.worker_id].active_tasks - 1)
                    self.workers[task.worker_id].total_tasks_completed += 1
                Database.record_compute_telemetry(task.model_dump())

        # Trigger event for web endpoint waiter if any
        if task_id in self.task_wait_events:
            self.task_wait_events[task_id].set()

        if task_id in self.task_yield_queues:
            self.task_yield_queues[task_id].put_nowait(None)

        subscribers = self.client_subscribers.get(task_id, [])
        for ws in list(subscribers):
            try:
                await ws.send_json({"type": "done", "result_b64": result_b64})
            except Exception:
                pass

        asyncio.create_task(self.dispatch_next_pending())
        return True

    async def notify_task_failed(
        self,
        task_id: str,
        error: str,
        debug_context: Optional[Dict[str, Any]] = None,
        worker_id: Optional[str] = None,
        attempt_id: Optional[str] = None,
        fencing_token: Optional[int] = None,
        source_worker: Optional[str] = None,
    ) -> bool:
        task = self.tasks.get(task_id)
        if not task:
            return False

        async with self.lock:
            effective_worker = worker_id or source_worker or task.lease_owner or task.worker_id
            if effective_worker:
                res = DurableScheduler.fail_task_attempt(
                    task_id=task_id,
                    worker_id=effective_worker,
                    error=error,
                    debug_context=debug_context,
                    attempt_id=attempt_id,
                    fencing_token=fencing_token,
                )
                if not res["accepted"]:
                    if res["reason"] == "task_not_found" and task and task.status == "RUNNING" and task.worker_id == effective_worker:
                        res = {"accepted": True, "action": "failed", "task": {}}
                    else:
                        log.warning("Rejected failure report for task %s from worker %s (fence %s): %s", task_id[:8], effective_worker, fencing_token, res["reason"])
                        return False

                if task.worker_id and task.worker_id in self.workers:
                    self.workers[task.worker_id].active_tasks = max(0, self.workers[task.worker_id].active_tasks - 1)
                if debug_context:
                    task.debug_context = debug_context

                updated = res.get("task") or {}
                if res["action"] == "requeued":
                    delay = float(res.get("delay_seconds") or 1.0)
                    task.status = "QUEUED"
                    task.worker_id = None
                    task.lease_owner = None
                    task.attempt_id = None
                    task.started_at = None
                    task.retries_remaining = updated.get("retries_remaining", max(0, task.retries_remaining - 1))
                    task.retry_count = updated.get("retry_count", task.retry_count + 1)
                    task.next_retry_at = updated.get("next_retry_at")
                    retry_log = f"\n[Task Failed: {error}] Retrying task {task_id[:8]} (Attempt {task.retry_count}/{task.retries}) in {delay:.1f}s...\n"
                    log.info("Retrying task %s (attempt %s/%s) in %.1fs", task_id[:8], task.retry_count, task.retries, delay)
                    asyncio.create_task(self.broadcast_log(task_id, retry_log))

                    async def _delayed_requeue(tid: str, wait_s: float):
                        await asyncio.sleep(wait_s)
                        if tid not in self.pending_queue:
                            self.pending_queue.append(tid)
                        await self.dispatch_next_pending()

                    asyncio.create_task(_delayed_requeue(task_id, delay))
                    asyncio.create_task(self.dispatch_next_pending())
                    return True

                task.status = "FAILED"
                task.completed_at = updated.get("completed_at") or time.time()
                task.error = error
                task.dead_lettered = True
                task.dead_letter_reason = error
                Database.record_compute_telemetry(task.model_dump())
            else:
                if debug_context:
                    task.debug_context = debug_context
                task.status = "FAILED"
                task.completed_at = time.time()
                task.error = error
                Database.save_task(task.model_dump())
                Database.record_compute_telemetry(task.model_dump())

        await self._emit_terminal_failure(task, error)
        asyncio.create_task(self.dispatch_next_pending())
        return True

state = SystemState()
