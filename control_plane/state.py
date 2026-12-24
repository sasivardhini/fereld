import logging
import asyncio
import json
import time
import uuid
from typing import Dict, List, Optional, Any, Tuple, Union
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

    def public_view(self) -> dict:
        """What an organization may see of a worker it shares with others: its capacity, not its host or devices."""
        return {**self.model_dump(), "hostname": "", "gpus": [{"name": g.get("name")} for g in self.gpus]}

DEFAULT_ORG = "default-org"


def endpoint_key(org_id: str, app_name: str, function_name: str) -> str:
    return f"{org_id}/{app_name}/{function_name}"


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

    @property
    def key(self) -> str:
        return endpoint_key(self.org_id, self.app_name, self.function_name)

    @property
    def path(self) -> str:
        """The URL path that always reaches this endpoint, whatever other organizations register."""
        org = "" if self.org_id == DEFAULT_ORG else f"@{self.org_id}/"
        return f"/web/{org}{self.app_name}/{self.function_name}"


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
                rec = WebEndpointRecord(**ep)
                self.web_endpoints[rec.key] = rec
        except Exception as e:
            log.warning("Could not load state from the database: %s", e)

    def find_web_endpoint(self, app_name: str, function_name: str, subpath: str = "") -> Tuple[Optional[WebEndpointRecord], str]:
        """Resolves the parts of a /web/ path to an endpoint and the path left for its app.

        /web/@org/app/function names the organization. /web/app/function belongs to the default
        organization. Links other organizations shared before paths named them keep working: the
        endpoint registered first answers, so a later one with the same name cannot take them over.
        """
        if app_name.startswith("@"):
            name, _, rest = subpath.partition("/")
            return self.web_endpoints.get(endpoint_key(app_name[1:], function_name, name)), rest
        endpoint = self.web_endpoints.get(endpoint_key(DEFAULT_ORG, app_name, function_name))
        if not endpoint:
            same_name = [ep for ep in self.web_endpoints.values()
                         if ep.app_name == app_name and ep.function_name == function_name]
            endpoint = min(same_name, key=lambda ep: (ep.registered_at, ep.org_id), default=None)
        return endpoint, subpath

    def start_direct_task(self, task: TaskRecord, worker: WorkerInfo) -> dict:
        """Persist an attempt before dispatching a synchronous or scheduled invocation."""
        task.worker_id = task.lease_owner = worker.worker_id
        task.attempt_id = f"att_{uuid.uuid4().hex}"
        task.fencing_token = 1
        task.heartbeat_at = time.time()
        if task.lease_expires_at is None:
            task.lease_expires_at = task.heartbeat_at + DEFAULT_LEASE_TTL_SECONDS
        try:
            Database.save_task(task.model_dump())
        except Exception:
            GPUInventoryManager.release_gpu(task.task_id)
            raise
        self.tasks[task.task_id] = task
        worker.active_tasks += 1
        return {"type": "RUN_TASK", "task_id": task.task_id, "attempt_id": task.attempt_id,
                "fencing_token": task.fencing_token}

    async def register_worker(self, info: WorkerInfo, ws: WebSocket, live_attempts: Optional[dict] = None) -> bool:
        async with self.lock:
            # A revocation can commit while the handshake is waiting for this lock.
            if WorkerIdentityManager.is_worker_revoked(info.worker_id):
                return False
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
            reclaimed = DurableScheduler.reclaim_expired_leases(worker_id=info.worker_id, live_attempts=live_attempts or {})
            failures = self._apply_lease_reclaim_locked(reclaimed)
            info.active_tasks = reclaimed["kept"]
            self.workers[info.worker_id] = info
            self.worker_sockets[info.worker_id] = ws
            gpu_desc = ", ".join(g.get("name", "GPU") for g in info.gpus) if info.gpus else "None"
            log.info("Worker %s registered (%s), GPUs: [%s]", info.worker_id, info.hostname, gpu_desc)
        for task in failures:
            await self._emit_terminal_failure(task, task.error)
        if self.pending_queue:
            asyncio.create_task(self.dispatch_next_pending())

        return True

    def _apply_lease_reclaim_locked(self, reclaimed: dict) -> list[TaskRecord]:
        """Publish only the attempts whose durable transition committed."""
        failed = []
        for row in reclaimed["requeued"] + reclaimed["failed"]:
            tid = row["task_id"]
            task = self.tasks.get(tid)
            if task and task.fencing_token > row["fencing_token"]:
                continue
            if task is None:
                task = self.tasks[tid] = TaskRecord(**row)
            else:
                worker = self.workers.get(task.worker_id)
                if worker and task.status == "RUNNING":
                    worker.active_tasks = max(0, worker.active_tasks - 1)
                for field in ("status", "worker_id", "lease_owner", "lease_expires_at", "attempt_id",
                              "attempt_count", "worker_recovery_count", "fencing_token", "started_at",
                              "completed_at", "dead_lettered", "error"):
                    setattr(task, field, row[field])
            if task.status == "QUEUED":
                if tid not in self.pending_queue:
                    self.pending_queue.append(tid)
            else:
                if tid in self.pending_queue:
                    self.pending_queue.remove(tid)
                failed.append(task)
        return failed

    async def reclaim_expired_attempts(self, now: float):
        async with self.lock:
            failed = self._apply_lease_reclaim_locked(DurableScheduler.reclaim_expired_leases(now=now))
        for task in failed:
            await self._emit_terminal_failure(task, task.error)

    def _disconnect_locked(self, worker_id: str):
        reclaimed = DurableScheduler.reclaim_expired_leases(worker_id=worker_id, live_attempts={}, disconnect=True)
        self.workers.pop(worker_id, None)
        self.worker_sockets.pop(worker_id, None)
        return self._apply_lease_reclaim_locked(reclaimed)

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

    async def unregister_worker(self, worker_id: str, reason: str = "WebSocket disconnected", *, socket=None):
        async with self.lock:
            if socket is not None and self.worker_sockets.get(worker_id) is not socket:
                return
            failed = self._disconnect_locked(worker_id)
            log.info("Worker %s disconnected (%s)", worker_id, reason)
        for task in failed:
            await self._emit_terminal_failure(task, task.error)
        if self.pending_queue:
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

    async def check_evict_dead_workers(self, timeout_seconds: float = 90.0) -> List[str]:
        now = time.time()
        evicted = []
        failed = []
        sockets = []
        async with self.lock:
            for wid, worker in list(self.workers.items()):
                if now - worker.last_heartbeat > timeout_seconds:
                    evicted.append(wid)
                    if wid in self.worker_sockets:
                        sockets.append(self.worker_sockets[wid])
                    failed.extend(self._disconnect_locked(wid))
        for socket in sockets:
            try:
                await socket.close()
            except (OSError, RuntimeError):
                log.warning("Evicted worker socket was already closed")
        for task in failed:
            await self._emit_terminal_failure(task, task.error)
        if evicted and self.pending_queue:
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
                await self.unregister_worker(worker.worker_id, reason=f"dispatch send failed: {e}", socket=ws)

    async def apply_remote_cancellation(self, task_id: str, worker_id: str):
        """Release the local slot once, using the remote transaction's actual outcome."""
        from .db_backend import db_transaction

        async with self.lock:
            task = self.tasks.get(task_id)
            if not task or task.worker_id != worker_id or task.status != "RUNNING":
                return
            with db_transaction() as (_, cur):
                cur.execute("SELECT status, completed_at, error FROM tasks WHERE task_id = ? "
                            "AND fencing_token = ? AND status IN ('CANCELED', 'FAILED')", (task_id, task.fencing_token))
                row = cur.fetchone()
            if not row:
                return
            task.status, task.completed_at, task.error = row["status"], row["completed_at"], row["error"]
            worker = self.workers.get(worker_id)
            if worker:
                worker.active_tasks = max(0, worker.active_tasks - 1)
        await self._emit_terminal_failure(task, task.error or task.status)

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
            if not worker_id or not attempt_id or fencing_token is None:
                return False
            return DurableScheduler.fail_task_attempt(
                task_id=task_id, worker_id=worker_id, error=error, debug_context=debug_context,
                attempt_id=attempt_id, fencing_token=fencing_token,
            )["accepted"]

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
