import asyncio
import time
from typing import Dict, List, Optional, Any
from fastapi import WebSocket
from pydantic import BaseModel, Field
from .database import Database, init_db

class WorkerInfo(BaseModel):
    worker_id: str
    hostname: str
    gpus: List[Dict[str, Any]] = Field(default_factory=list)
    cpu_count: int = 1
    ram_gb: float = 1.0
    connected_at: float = Field(default_factory=time.time)
    active_tasks: int = 0
    total_tasks_completed: int = 0

class WebEndpointRecord(BaseModel):
    app_name: str
    function_name: str
    method: str = "POST"
    image: str
    image_recipe: Optional[Dict[str, Any]] = None
    volumes: Dict[str, Any] = Field(default_factory=dict)
    gpu: bool = False
    timeout: int = 300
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
    gpu: bool
    timeout: int
    payload_b64: str
    status: str = "QUEUED"  # QUEUED, RUNNING, COMPLETED, FAILED
    worker_id: Optional[str] = None
    created_at: float = Field(default_factory=time.time)
    started_at: Optional[float] = None
    completed_at: Optional[float] = None
    logs: List[str] = Field(default_factory=list)
    result_b64: Optional[str] = None
    error: Optional[str] = None

class SystemState:
    def __init__(self):
        init_db()
        # worker_id -> WorkerInfo
        self.workers: Dict[str, WorkerInfo] = {}
        # worker_id -> WebSocket
        self.worker_sockets: Dict[str, WebSocket] = {}
        # task_id -> TaskRecord
        self.tasks: Dict[str, TaskRecord] = {}
        # endpoint_key -> WebEndpointRecord
        self.web_endpoints: Dict[str, WebEndpointRecord] = {}
        # task_id -> list of client WebSockets listening to logs
        self.client_subscribers: Dict[str, List[WebSocket]] = {}
        # task_id -> asyncio.Event (for synchronous HTTP web endpoint waiting)
        self.task_wait_events: Dict[str, asyncio.Event] = {}
        self.lock = asyncio.Lock()
        self._load_from_db()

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
            print(f"🟢 [Worker Registered] {info.worker_id} ({info.hostname}) - GPUs: {len(info.gpus)}")

    async def unregister_worker(self, worker_id: str):
        async with self.lock:
            if worker_id in self.workers:
                del self.workers[worker_id]
            if worker_id in self.worker_sockets:
                del self.worker_sockets[worker_id]
            print(f"🔴 [Worker Disconnected] {worker_id}")

    def find_available_worker(self, require_gpu: bool = False) -> Optional[WorkerInfo]:
        """Finds the most suitable active worker node."""
        candidates = []
        for w in self.workers.values():
            if require_gpu:
                if len(w.gpus) > 0:
                    candidates.append(w)
            else:
                candidates.append(w)

        if not candidates:
            return None

        # Pick worker with least active tasks
        candidates.sort(key=lambda x: x.active_tasks)
        return candidates[0]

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
                Database.save_task(task.dict())

        # Trigger event for web endpoint waiter if any
        if task_id in self.task_wait_events:
            self.task_wait_events[task_id].set()

        subscribers = self.client_subscribers.get(task_id, [])
        for ws in subscribers:
            try:
                await ws.send_json({"type": "done", "result_b64": result_b64})
            except Exception:
                pass

    async def notify_task_failed(self, task_id: str, error: str):
        async with self.lock:
            if task_id in self.tasks:
                task = self.tasks[task_id]
                task.status = "FAILED"
                task.completed_at = time.time()
                task.error = error
                if task.worker_id and task.worker_id in self.workers:
                    self.workers[task.worker_id].active_tasks = max(0, self.workers[task.worker_id].active_tasks - 1)
                Database.save_task(task.dict())

        # Trigger event for web endpoint waiter
        if task_id in self.task_wait_events:
            self.task_wait_events[task_id].set()

        subscribers = self.client_subscribers.get(task_id, [])
        for ws in subscribers:
            try:
                await ws.send_json({"type": "error", "error": error})
            except Exception:
                pass

state = SystemState()
