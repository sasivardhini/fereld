import asyncio
import json
import time
from typing import Dict, List, Optional, Any, Union
from fastapi import WebSocket
from pydantic import BaseModel, Field
from .database import Database, init_db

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
            db_tasks = {t["task_id"]: t for t in Database.get_all_tasks(limit=250)}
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
            print(f"Warning loading from DB: {e}")

    async def register_worker(self, info: WorkerInfo, ws: WebSocket):
        async with self.lock:
            self.workers[info.worker_id] = info
            self.worker_sockets[info.worker_id] = ws
            gpu_desc = ", ".join(g.get("name", "GPU") for g in info.gpus) if info.gpus else "None"
            print(f"🟢 [Worker Registered] {info.worker_id} ({info.hostname}) - GPUs: [{gpu_desc}]")
        if self.pending_queue:
            asyncio.create_task(self.dispatch_next_pending())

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

            has_payload = bool(task.payload_b64)
            can_recover = (
                has_payload
                and (not task.invocation or task.invocation.get("mode") != "asgi_ws")
                and task.worker_recovery_count < task.max_worker_recoveries
            )
            if can_recover:
                task.worker_recovery_count += 1
                task.attempt_count += 1
                task.status = "QUEUED"
                task.worker_id = None
                task.started_at = None
                rec_msg = (
                    f"\n⚠️  [Recovery] Worker '{worker_id}' lost ({reason}). "
                    f"Re-queuing task {task.task_id[:8]} (attempt {task.attempt_count}, "
                    f"recovery {task.worker_recovery_count}/{task.max_worker_recoveries})...\n"
                )
                task.logs.append(rec_msg)
                Database.save_task(task.dict())
                if task.task_id not in self.pending_queue:
                    self.pending_queue.append(task.task_id)
                should_dispatch = True
                print(f"🔄 [Task Re-routed] Task {task.task_id[:8]} re-queued after worker '{worker_id}' loss ({reason}).")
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
                print(f"❌ [Task Failed on Worker Loss] {task.task_id[:8]}: {err_msg}")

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
            print(f"🔴 [Worker Disconnected] {worker_id}")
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

            if require_gpu:
                if isinstance(require_gpu, str) and require_gpu.lower() not in ("true", "1", "yes"):
                    target_model = require_gpu.lower()
                    has_match = any(target_model in (g.get("name") or "").lower() for g in w.gpus)
                    if has_match:
                        candidates.append(w)
                else:
                    if len(w.gpus) > 0:
                        candidates.append(w)
            else:
                candidates.append(w)

        if not candidates:
            return None

        # Filter workers that still have available concurrency capacity
        available = [w for w in candidates if w.active_tasks < w.max_containers]
        if available:
            available.sort(key=lambda x: (x.active_tasks, x.ping_ms))
            return available[0]

        return None

    def update_heartbeat(self, worker_id: str, ping_ms: float = 1.0):
        if worker_id in self.workers:
            self.workers[worker_id].last_heartbeat = time.time()
            self.workers[worker_id].ping_ms = ping_ms

    async def check_evict_dead_workers(self, timeout_seconds: float = 90.0) -> List[str]:
        now = time.time()
        evicted = []
        should_dispatch = False
        fail_notifications = []
        async with self.lock:
            for wid, w in list(self.workers.items()):
                if now - w.last_heartbeat > timeout_seconds:
                    print(f"💀 [Worker Heartbeat Timeout] Evicting dead worker {wid} (last seen {int(now - w.last_heartbeat)}s ago)")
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
        """Attempts to dispatch buffered queued tasks when worker capacity frees up."""
        if not self.pending_queue:
            return

        dispatched_payloads = []
        async with self.lock:
            for task_id in list(self.pending_queue):
                task = self.tasks.get(task_id)
                if not task or task.status != "QUEUED":
                    if task_id in self.pending_queue:
                        self.pending_queue.remove(task_id)
                    continue

                # Check per-function concurrency limit
                if task.concurrency_limit:
                    running_cnt = self.get_active_function_count(task.app_name, task.function_name, task.org_id)
                    if running_cnt >= task.concurrency_limit:
                        continue  # Wait for an instance of this specific function to complete

                worker = self.find_available_worker(require_gpu=task.gpu, require_region=task.region)
                if worker and worker.worker_id in self.worker_sockets:
                    self.pending_queue.remove(task_id)
                    task.status = "RUNNING"
                    task.worker_id = worker.worker_id
                    task.started_at = time.time()
                    worker.active_tasks += 1
                    Database.save_task(task.dict())

                    ws = self.worker_sockets[worker.worker_id]
                    msg = {
                        "type": "RUN_TASK",
                        "task_id": task.task_id,
                        "org_id": task.org_id,
                        "app_name": task.app_name,
                        "function_name": task.function_name,
                        "image": task.image,
                        "image_recipe": task.image_recipe,
                        "volumes": task.volumes,
                        "gpu": task.gpu,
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
                    print(f"⚡ [Queue Auto-Dispatch] Dispatched buffered task {task_id[:8]} to worker {worker.worker_id}")

        for task, worker, ws, msg in dispatched_payloads:
            try:
                await ws.send_json(msg)
            except Exception as e:
                await self.unregister_worker(worker.worker_id, reason=f"dispatch send failed: {e}")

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

    async def notify_task_complete(self, task_id: str, result_b64: str, result_json: Optional[str] = None, source_worker: Optional[str] = None):
        async with self.lock:
            task = self.tasks.get(task_id)
            if not task or task.status != "RUNNING" or (source_worker is not None and task.worker_id != source_worker):
                return
            if task_id in self.tasks:
                task.status = "COMPLETED"
                task.completed_at = time.time()
                task.result_b64 = result_b64
                if result_json is not None:
                    task.result_json = result_json
                if task.worker_id and task.worker_id in self.workers:
                    self.workers[task.worker_id].active_tasks = max(0, self.workers[task.worker_id].active_tasks - 1)
                    self.workers[task.worker_id].total_tasks_completed += 1
                Database.save_task(task.model_dump())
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

    async def notify_task_failed(self, task_id: str, error: str, debug_context: Optional[Dict[str, Any]] = None, source_worker: Optional[str] = None):
        task = self.tasks.get(task_id)
        if not task:
            return

        async with self.lock:
            if task.status != "RUNNING" or (source_worker is not None and task.worker_id != source_worker):
                return
            if task.worker_id and task.worker_id in self.workers:
                self.workers[task.worker_id].active_tasks = max(0, self.workers[task.worker_id].active_tasks - 1)

            if debug_context:
                task.debug_context = debug_context

            # Check if task has retries remaining
            if task.retries_remaining > 0:
                task.retries_remaining -= 1
                task.retry_count += 1
                task.attempt_count += 1
                delay = task.retry_backoff ** (task.retry_count - 1)
                retry_log = f"\n⚠️  [Task Failed: {error}] Retrying task {task_id[:8]} (Attempt {task.retry_count}/{task.retries}) in {delay:.1f}s...\n"
                print(f"🔄 [Task Retry Scheduled] {task_id[:8]} attempt {task.retry_count}/{task.retries} after {delay:.1f}s")
                task.status = "QUEUED"
                task.worker_id = None
                task.started_at = None
                Database.save_task(task.dict())

                asyncio.create_task(self.broadcast_log(task_id, retry_log))

                async def _delayed_requeue(tid: str, wait_s: float):
                    await asyncio.sleep(wait_s)
                    if tid not in self.pending_queue:
                        self.pending_queue.append(tid)
                    await self.dispatch_next_pending()

                asyncio.create_task(_delayed_requeue(task_id, delay))
                asyncio.create_task(self.dispatch_next_pending())
                return

            # No retries remaining: mark FAILED
            task.status = "FAILED"
            task.completed_at = time.time()
            task.error = error
            Database.save_task(task.dict())
            Database.record_compute_telemetry(task.dict())

        await self._emit_terminal_failure(task, error)
        asyncio.create_task(self.dispatch_next_pending())

state = SystemState()
