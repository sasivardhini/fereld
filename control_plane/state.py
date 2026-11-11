import asyncio
import time
import base64
import cloudpickle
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
    ping_ms: float = 1.0
    connected_at: float = Field(default_factory=time.time)
    last_heartbeat: float = Field(default_factory=time.time)

class WebEndpointRecord(BaseModel):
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
    payload_b64: str
    registered_at: float = Field(default_factory=time.time)
    total_invocations: int = 0

class TaskRecord(BaseModel):
    task_id: str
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
    concurrency_limit: Optional[int] = None
    timeout: int = 300
    keep_warm: int = 0
    mounts: List[Dict[str, Any]] = Field(default_factory=list)
    env: Dict[str, str] = Field(default_factory=dict)
    region: Optional[str] = None
    sandbox: str = "docker"  # 'docker' or 'microvm'
    payload_b64: Optional[str] = ""
    status: str = "QUEUED"  # QUEUED, RUNNING, COMPLETED, FAILED
    worker_id: Optional[str] = None
    created_at: float = Field(default_factory=time.time)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    logs: List[str] = Field(default_factory=list)
    result_b64: Optional[str] = None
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
            await asyncio.wait_for(ev.wait(), timeout=timeout)
            return self.sandbox_responses.pop(req_id, None)
        except asyncio.TimeoutError:
            return None
        finally:
            self.sandbox_wait_events.pop(req_id, None)

    def _load_from_db(self):
        """Restore past tasks and registered endpoints from SQLite."""
        try:
            db_tasks = Database.get_all_tasks(limit=100)
            for t in db_tasks:
                self.tasks[t["task_id"]] = TaskRecord(**t)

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

    async def unregister_worker(self, worker_id: str):
        async with self.lock:
            if worker_id in self.workers:
                del self.workers[worker_id]
            if worker_id in self.worker_sockets:
                del self.worker_sockets[worker_id]
            print(f"🔴 [Worker Disconnected] {worker_id}")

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

    async def check_evict_dead_workers(self, timeout_seconds: float = 35.0) -> List[str]:
        now = time.time()
        evicted = []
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

        # Reschedule any tasks that were running on the evicted workers
        if evicted:
            for task in self.tasks.values():
                if task.status == "RUNNING" and task.worker_id in evicted:
                    task.status = "QUEUED"
                    task.worker_id = None
                    Database.save_task(task.dict())
                    print(f"🔄 [Task Re-routed] Task {task.task_id[:8]} re-queued due to worker eviction.")
                    self.pending_queue.append(task.task_id)

            asyncio.create_task(self.dispatch_next_pending())

        return evicted

    def get_active_function_count(self, app_name: str, function_name: str) -> int:
        """Returns the number of currently running tasks for a specific app and function."""
        return sum(
            1 for t in self.tasks.values()
            if t.status == "RUNNING" and t.app_name == app_name and t.function_name == function_name
        )

    async def dispatch_next_pending(self):
        """Attempts to dispatch buffered queued tasks when worker capacity frees up."""
        if not self.pending_queue:
            return

        async with self.lock:
            for task_id in list(self.pending_queue):
                task = self.tasks.get(task_id)
                if not task or task.status != "QUEUED":
                    self.pending_queue.remove(task_id)
                    continue

                # Check per-function concurrency limit
                if task.concurrency_limit:
                    running_cnt = self.get_active_function_count(task.app_name, task.function_name)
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
                    asyncio.create_task(ws.send_json({
                        "type": "RUN_TASK",
                        "task_id": task.task_id,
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
                        "env": task.env,
                        "region": task.region,
                        "sandbox": task.sandbox,
                        "payload_b64": task.payload_b64
                    }))
                    print(f"⚡ [Queue Auto-Dispatch] Dispatched buffered task {task_id[:8]} to worker {worker.worker_id}")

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

    async def broadcast_yield(self, task_id: str, data_b64: str):
        """Broadcasts yielded generator token directly to subscribers."""
        if task_id in self.task_yield_queues:
            try:
                import cloudpickle
                chunk_bytes = base64.b64decode(data_b64)
                chunk_val = cloudpickle.loads(chunk_bytes)
                self.task_yield_queues[task_id].put_nowait(chunk_val)
            except Exception:
                self.task_yield_queues[task_id].put_nowait(data_b64)

        subscribers = self.client_subscribers.get(task_id, [])
        dead_subs = []
        for ws in subscribers:
            try:
                await ws.send_json({"type": "yield", "data_b64": data_b64})
            except Exception:
                dead_subs.append(ws)

        for ws in dead_subs:
            subscribers.remove(ws)

    async def notify_task_complete(self, task_id: str, result_b64: str):
        async with self.lock:
            if task_id in self.tasks:
                task = self.tasks[task_id]
                task.status = "COMPLETED"
                task.completed_at = time.time()
                task.result_b64 = result_b64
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
        for ws in subscribers:
            try:
                await ws.send_json({"type": "done", "result_b64": result_b64})
            except Exception:
                pass

        asyncio.create_task(self.dispatch_next_pending())

    async def notify_task_failed(self, task_id: str, error: str, debug_context: Optional[Dict[str, Any]] = None):
        task = self.tasks.get(task_id)
        if not task:
            return

        async with self.lock:
            if task.worker_id and task.worker_id in self.workers:
                self.workers[task.worker_id].active_tasks = max(0, self.workers[task.worker_id].active_tasks - 1)

            if debug_context:
                task.debug_context = debug_context

            # Check if task has retries remaining
            if task.retries_remaining > 0:
                task.retries_remaining -= 1
                task.retry_count += 1
                delay = task.retry_backoff ** (task.retry_count - 1)
                retry_log = f"\n⚠️  [Task Failed: {error}] Retrying task {task_id[:8]} (Attempt {task.retry_count}/{task.retries}) in {delay:.1f}s...\n"
                print(f"🔄 [Task Retry Scheduled] {task_id[:8]} attempt {task.retry_count}/{task.retries} after {delay:.1f}s")
                task.status = "QUEUED"
                task.worker_id = None
                Database.save_task(task.dict())

                asyncio.create_task(self.broadcast_log(task_id, retry_log))

                async def _delayed_requeue(tid: str, wait_s: float):
                    await asyncio.sleep(wait_s)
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

        # Trigger event for web endpoint waiter
        if task_id in self.task_wait_events:
            self.task_wait_events[task_id].set()

        if task_id in self.task_yield_queues:
            self.task_yield_queues[task_id].put_nowait(None)

        subscribers = self.client_subscribers.get(task_id, [])
        for ws in subscribers:
            try:
                err_msg = {"type": "error", "error": error}
                if task.debug_context:
                    err_msg["debug_context"] = task.debug_context
                await ws.send_json(err_msg)
            except Exception:
                pass

        asyncio.create_task(self.dispatch_next_pending())

state = SystemState()
