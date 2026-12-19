import os
import asyncio
import base64
import json
import time
import queue
import sys
import threading
import uuid
import cloudpickle
import urllib.request
import urllib.error
from typing import Any, Callable, Iterable, List, Optional, Union, Dict, Generator, TYPE_CHECKING
from .config import config
from .image import Image
from ._ws import connect_authenticated
from .volume import Volume

if TYPE_CHECKING:
    from .app import App
from .secret import Secret
from .mount import Mount
from .retries import Retries

class FunctionCall:
    """
    Handle to an asynchronously executing Fereld remote function call.
    Provides methods to poll status or wait for the returned result.
    """
    def __init__(self, task_id: str, app_name: str = "app", function_name: str = "fn"):
        self.task_id = task_id
        self.app_name = app_name
        self.function_name = function_name

    @classmethod
    def from_id(cls, task_id: str) -> "FunctionCall":
        return cls(task_id=task_id)

    def status(self) -> str:
        """Queries the control plane for current task status (QUEUED, RUNNING, COMPLETED, FAILED)."""
        url = f"{config.control_plane_url}/v1/tasks/{self.task_id}"
        req = urllib.request.Request(
            url,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "User-Agent": "Fereld-SDK"
            }
        )
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                data = json.loads(res.read().decode())
                return data.get("status", "UNKNOWN")
        except Exception:
            return "UNKNOWN"

    def is_done(self) -> bool:
        """Returns True if the function call has completed or failed."""
        return self.status() in ("COMPLETED", "FAILED")

    def get(self, timeout: Optional[float] = None) -> Any:
        """
        Blocks until the remote function completes and returns the result.
        Streams remote execution logs to stdout while waiting.
        """
        return asyncio.run(self.get_async(timeout=timeout))

    async def get_async(self, timeout: Optional[float] = None) -> Any:
        """
        Asynchronously waits for the remote function to complete.
        Handles WebSocket drops across worker failover or control plane restarts by falling
        back to status polling until completion or timeout.
        """
        if timeout is None:
            timeout = float(os.environ.get("FERELD_TASK_TIMEOUT", "300"))
        ws_url = f"{config.ws_url}/v1/tasks/{self.task_id}/stream"
        result_payload = None
        error_msg = None
        debug_context = None
        finished = False
        deadline = time.time() + float(timeout) if timeout else None

        def _poll_task_once():
            url = f"{config.control_plane_url}/v1/tasks/{self.task_id}"
            req = urllib.request.Request(
                url,
                headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-SDK"},
            )
            with urllib.request.urlopen(req, timeout=5) as res:
                return json.loads(res.read().decode("utf-8"))

        async def _stream():
            nonlocal result_payload, error_msg, debug_context, finished
            while not finished:
                if deadline is not None and time.time() >= deadline:
                    raise asyncio.TimeoutError()
                try:
                    async with connect_authenticated(ws_url, config.api_key) as ws:
                        while True:
                            msg_raw = await ws.recv()
                            msg = json.loads(msg_raw)
                            event_type = msg.get("type")

                            if event_type == "log":
                                text = msg.get("data", "")
                                sys.stdout.write(text)
                                sys.stdout.flush()

                            elif event_type == "done":
                                result_b64 = msg.get("result_b64")
                                if result_b64:
                                    result_bytes = base64.b64decode(result_b64)
                                    result_payload = cloudpickle.loads(result_bytes)
                                finished = True
                                return

                            elif event_type == "error":
                                error_msg = msg.get("error", "Unknown remote error occurred")
                                debug_context = msg.get("debug_context")
                                finished = True
                                return
                except asyncio.TimeoutError:
                    raise
                except Exception:
                    # Fall back briefly to REST polling while CP restarts or WS reconnects
                    try:
                        snap = await asyncio.to_thread(_poll_task_once)
                        st = snap.get("status")
                        if st == "COMPLETED":
                            rb64 = snap.get("result_b64")
                            if rb64:
                                result_payload = cloudpickle.loads(base64.b64decode(rb64))
                            finished = True
                            return
                        elif st in ("FAILED", "CANCELED"):
                            error_msg = snap.get("error") or f"Task {st}"
                            debug_context = snap.get("debug_context")
                            finished = True
                            return
                    except Exception:
                        pass
                    await asyncio.sleep(1.0)

        try:
            if timeout:
                await asyncio.wait_for(_stream(), timeout=timeout)
            else:
                await _stream()
        except asyncio.TimeoutError:
            raise TimeoutError(
                f"[Fereld] FunctionCall {self.task_id[:8]} timed out after {timeout}s. "
                f"Inspect logs with `fereld logs {self.task_id[:8]}` or cluster status with `fereld status`."
            )

        if error_msg:
            if os.environ.get("FERELD_DEBUG") == "1":
                if not debug_context:
                    try:
                        dbg_req = urllib.request.Request(
                            f"{config.control_plane_url}/v1/tasks/{self.task_id}/debug",
                            headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-SDK"},
                        )
                        with urllib.request.urlopen(dbg_req, timeout=5) as r:
                            debug_context = json.loads(r.read().decode("utf-8")).get("debug_context")
                    except Exception:
                        debug_context = None

                print(f"\n\033[1;31m[Fereld Post-Mortem Debugger]\033[0m Remote task failed: {error_msg}")
                print(f"\033[36m[Debug Session Attached]\033[0m Inspecting remote execution context for task {self.task_id[:8]}...")
                if debug_context:
                    frames = debug_context.get("frames") or []
                    print(f"   • Exception: {debug_context.get('exception_type', 'Error')}: {debug_context.get('exception_message', error_msg)}")
                    print(f"   • Captured Stack Frames ({len(frames)}):")
                    for idx, fr in enumerate(frames):
                        print(f"     [{idx}] {fr.get('filename')}:{fr.get('lineno')} in {fr.get('function')}()")
                        locs = fr.get("locals") or {}
                        if locs:
                            loc_summary = ", ".join(f"{k}={v}" for k, v in list(locs.items())[:8])
                            print(f"         locals: {{{loc_summary}}}")
                    if os.environ.get("FERELD_DEBUG_INTERACTIVE") == "1" and sys.stdin.isatty():
                        print("   • Interactive Eval Mode (`c` or `q` to exit debugger):")
                        while True:
                            try:
                                expr = input("   om-pdb> ").strip()
                            except EOFError:
                                break
                            if not expr or expr in ("c", "continue", "q", "quit", "exit"):
                                break
                            try:
                                eval_req = urllib.request.Request(
                                    f"{config.control_plane_url}/v1/tasks/{self.task_id}/debug/eval",
                                    data=json.dumps({"expression": expr, "frame_index": -1}).encode("utf-8"),
                                    headers={
                                        "Authorization": f"Bearer {config.api_key}",
                                        "Content-Type": "application/json",
                                        "User-Agent": "Fereld-SDK",
                                    },
                                    method="POST",
                                )
                                with urllib.request.urlopen(eval_req, timeout=10) as er:
                                    eval_res = json.loads(er.read().decode("utf-8"))
                                    print(f"   => {eval_res.get('result')}")
                            except Exception as ee:
                                print(f"   ! eval error: {ee}")
                        try:
                            rel_req = urllib.request.Request(
                                f"{config.control_plane_url}/v1/tasks/{self.task_id}/debug/release",
                                data=b"{}",
                                headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-SDK"},
                                method="POST",
                            )
                            urllib.request.urlopen(rel_req, timeout=3).read()
                        except Exception:
                            pass
                else:
                    print("   • No traceback frames were emitted by worker before exit.")
            raise RuntimeError(f"\033[31m[Fereld Remote Error]\033[0m {error_msg}")

        return result_payload


class _BatchQueue:
    def __init__(self, remote_fn: "RemoteFunction", max_batch_size: int = 16, wait_ms: int = 50):
        self.remote_fn = remote_fn
        self.max_batch_size = max_batch_size
        self.wait_ms = wait_ms
        self._lock = threading.Lock()
        self._queue = []
        self._timer: Optional[threading.Timer] = None

    def submit(self, arg: Any) -> Any:
        event = threading.Event()
        item = {"arg": arg, "event": event, "result": None, "error": None}
        with self._lock:
            self._queue.append(item)
            if len(self._queue) >= self.max_batch_size:
                if self._timer:
                    self._timer.cancel()
                    self._timer = None
                batch = list(self._queue)
                self._queue.clear()
                threading.Thread(target=self._dispatch_batch, args=(batch,), daemon=True).start()
            elif len(self._queue) == 1:
                self._timer = threading.Timer(self.wait_ms / 1000.0, self._flush)
                self._timer.daemon = True
                self._timer.start()

        event.wait()
        if item["error"] is not None:
            raise item["error"]
        return item["result"]

    def _flush(self):
        with self._lock:
            self._timer = None
            if not self._queue:
                return
            batch = list(self._queue)
            self._queue.clear()
        threading.Thread(target=self._dispatch_batch, args=(batch,), daemon=True).start()

    def _dispatch_batch(self, batch: list):
        args = [item["arg"] for item in batch]
        try:
            batch_result = self.remote_fn._execute_remote_unbatched(args)
            if isinstance(batch_result, (list, tuple)) and len(batch_result) == len(batch):
                for item, res in zip(batch, batch_result):
                    item["result"] = res
                    item["event"].set()
            else:
                for item in batch:
                    item["result"] = batch_result
                    item["event"].set()
        except Exception as e:
            for item in batch:
                item["error"] = e
                item["event"].set()


class ControlPlaneUnavailable(RuntimeError):
    """The control plane could not accept the call (unreachable, or no worker connected yet).
    Nothing was submitted, so the call can be retried without running anything twice."""


class RemoteFunction:
    def __init__(
        self,
        app: "App",
        fn: Callable,
        image: Union[str, Image] = "python:3.10-slim",
        gpu: Union[bool, str] = False,
        cpu: Optional[float] = None,
        memory: Optional[Union[int, str]] = None,
        retries: Union[int, Retries] = 0,
        retry_backoff: float = 2.0,
        concurrency_limit: Optional[int] = None,
        timeout: int = 300,
        keep_warm: int = 0,
        secrets: Optional[List[Secret]] = None,
        volumes: Optional[Dict[str, Volume]] = None,
        mounts: Optional[List[Mount]] = None,
        is_web_endpoint: bool = False,
        is_asgi: bool = False,
        ports: Optional[List[int]] = None,
        batched: bool = False,
        max_batch_size: int = 16,
        wait_ms: int = 50,
        workers: int = 1,
        distributed: bool = False,
        world_size: int = 1,
        region: Optional[str] = None,
        sandbox: str = "docker",
        snapshot: bool = False,
        name: Optional[str] = None
    ):
        self.app = app
        self.fn = fn
        self.image = image
        self.gpu = gpu
        self.cpu = cpu
        self.memory = memory
        self.concurrency_limit = concurrency_limit
        if isinstance(retries, Retries):
            self.retries = retries.max_retries
            self.retry_backoff = retries.backoff_coefficient
        else:
            self.retries = int(retries)
            self.retry_backoff = float(retry_backoff)
        self.timeout = timeout
        self.keep_warm = keep_warm
        self.secrets = secrets or []
        self.volumes = volumes or {}
        self.mounts = mounts or []
        self.is_web_endpoint = is_web_endpoint
        self.is_asgi = is_asgi
        self.ports = list(ports) if ports else []
        self.batched = batched
        self.max_batch_size = max_batch_size
        self.wait_ms = wait_ms
        self.workers = workers
        self.distributed = distributed or (workers > 1)
        self.world_size = world_size if world_size > 1 else workers
        self.region = region
        self.sandbox = sandbox
        self.snapshot = snapshot
        self.name = name or fn.__name__

        if self.batched:
            self._batcher = _BatchQueue(self, max_batch_size=self.max_batch_size, wait_ms=self.wait_ms)
        else:
            self._batcher = None

    def local(self, *args, **kwargs) -> Any:
        """Executes the wrapped function synchronously in the local Python process."""
        return self.fn(*args, **kwargs)

    def __call__(self, *args, **kwargs) -> Any:
        return self.local(*args, **kwargs)

    def remote(self, *args, **kwargs) -> Any:
        """
        Executes this function remotely on a Fereld worker node.
        Streams logs directly to stdout/stderr and returns the computed result.
        """
        if self.batched:
            item = args[0] if len(args) == 1 else args
            return self._batcher.submit(item)
        if self.distributed:
            return asyncio.run(self._execute_distributed_async(*args, **kwargs))
        return asyncio.run(self._execute_remote_async(*args, **kwargs))

    def _execute_remote_unbatched(self, *args, **kwargs) -> Any:
        call = self.spawn(*args, **kwargs)
        return call.get()

    async def _execute_distributed_async(self, *args, **kwargs) -> Any:
        world_size = self.world_size
        master_addr = "127.0.0.1"
        master_port = 29500

        print(f"\033[35m[Fereld Distributed]\033[0m Launching {world_size} coordinated workers (Master: {master_addr}:{master_port})...")

        async def _run_rank(r: int):
            rank_secret = Secret.from_dict({
                "RANK": str(r),
                "LOCAL_RANK": str(r),
                "WORLD_SIZE": str(world_size),
                "MASTER_ADDR": master_addr,
                "MASTER_PORT": str(master_port)
            })
            rank_kwargs = dict(kwargs)
            rank_kwargs["_extra_secrets"] = [rank_secret]
            call = self.spawn(*args, **rank_kwargs)
            return await call.get_async()

        tasks = [_run_rank(r) for r in range(world_size)]
        return await asyncio.gather(*tasks)

    def spawn(self, *args, **kwargs) -> FunctionCall:
        """
        Submits the function execution asynchronously in the background and immediately
        returns a FunctionCall handle without blocking.
        """
        task_id = self._submit_task(*args, **kwargs)
        return FunctionCall(task_id=task_id, app_name=self.app.name, function_name=self.name)

    def step(self, *args, **kwargs) -> Any:
        """Creates a StepNode for inclusion in an @app.workflow DAG."""
        from .workflow import StepNode
        return StepNode(func=self, args=args, kwargs=kwargs, name=self.name, retries=self.retries)

    def remote_gen(self, *args, **kwargs) -> Generator[Any, None, None]:
        """
        Executes a generator function remotely, streaming yielded values (LLM tokens, batches)
        in real time over WebSockets directly to the caller.
        """
        q = queue.Queue()

        def _worker_thread():
            try:
                asyncio.run(self._execute_remote_gen_async(q, *args, **kwargs))
            except Exception as e:
                q.put(("ERROR", e))

        t = threading.Thread(target=_worker_thread, daemon=True)
        t.start()

        while True:
            kind, val = q.get()
            if kind == "YIELD":
                yield val
            elif kind == "DONE":
                break
            elif kind == "ERROR":
                raise val

    def _submit_task(self, *args, **kwargs) -> str:
        extra_secrets = kwargs.pop("_extra_secrets", None) or []
        payload_bytes = cloudpickle.dumps({
            "func": self.fn,
            "args": args,
            "kwargs": kwargs,
            "name": self.name,
            "snapshot": self.snapshot
        })
        payload_b64 = base64.b64encode(payload_bytes).decode("utf-8")

        image_name = self.image if isinstance(self.image, str) else self.image.tag
        image_recipe = self.image.to_dict() if isinstance(self.image, Image) else None
        volumes_dict = {mount_path: vol.to_dict() for mount_path, vol in self.volumes.items()}
        all_secrets = list(self.secrets) + list(extra_secrets)
        debug_env = {}
        if os.environ.get("FERELD_DEBUG") == "1":
            debug_env["FERELD_DEBUG"] = "1"
        if os.environ.get("FERELD_DEBUG_HOLD_SECONDS"):
            debug_env["FERELD_DEBUG_HOLD_SECONDS"] = os.environ["FERELD_DEBUG_HOLD_SECONDS"]
        secrets_payload = [s.to_dict() for s in all_secrets]
        if debug_env:
            secrets_payload.append({"env_vars": debug_env})

        if not config.api_key:
            raise RuntimeError(
                "[Fereld] Missing API key. Set FERELD_API_KEY, run `fereld login`, "
                "or start the local control plane for loopback quickstart."
            )

        idempotency_key = f"sdk-{uuid.uuid4().hex}"
        submit_url = f"{config.control_plane_url}/v1/tasks"
        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "Fereld-SDK",
            "Idempotency-Key": idempotency_key,
        }
        body = {
            "app_name": self.app.name,
            "function_name": self.name,
            "image": image_name,
            "image_recipe": image_recipe,
            "volumes": volumes_dict,
            "gpu": self.gpu,
            "cpu": self.cpu,
            "memory": str(self.memory) if self.memory is not None else None,
            "retries": self.retries,
            "retry_backoff": self.retry_backoff,
            "concurrency_limit": self.concurrency_limit,
            "timeout": self.timeout,
            "keep_warm": self.keep_warm,
            "ports": self.ports,
            "secrets": secrets_payload,
            "mounts": [m.to_dict() for m in self.mounts],
            "region": self.region,
            "sandbox": self.sandbox,
            "payload_b64": payload_b64,
            "idempotency_key": idempotency_key,
        }

        payload_bytes_json = json.dumps(body).encode("utf-8")
        last_conn_err = None
        for attempt in range(3):
            try:
                req = urllib.request.Request(
                    submit_url,
                    data=payload_bytes_json,
                    headers=headers,
                    method="POST"
                )
                with urllib.request.urlopen(req, timeout=10) as res:
                    res_data = json.loads(res.read().decode())
                    task_id = res_data["task_id"]
                    worker_id = res_data.get("worker_id", "queued")
                    gpu_tag = f" [GPU: {self.gpu}]" if self.gpu else ""
                    warm_tag = f" [Keep-Warm: {self.keep_warm}s]" if self.keep_warm > 0 else ""
                    cpu_tag = f" [CPU: {self.cpu}]" if self.cpu else ""
                    mem_tag = f" [Mem: {self.memory}]" if self.memory else ""
                    retry_tag = f" [Retries: {self.retries}]" if self.retries > 0 else ""
                    conc_tag = f" [Concurrency: {self.concurrency_limit}]" if self.concurrency_limit else ""
                    sandbox_tag = f" [Sandbox: {self.sandbox}]" if self.sandbox != "docker" else ""
                    region_tag = f" [Region: {self.region}]" if self.region else ""
                    print(f"\033[36m[Fereld]\033[0m Task \033[1m{task_id[:8]}\033[0m{gpu_tag}{cpu_tag}{mem_tag}{retry_tag}{conc_tag}{region_tag}{sandbox_tag}{warm_tag} dispatched to worker (\033[33m{worker_id}\033[0m)...")
                    return task_id
            except urllib.error.HTTPError as e:
                err_msg = e.read().decode(errors="replace")
                if e.code in (502, 504) and attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                if e.code == 401:
                    raise RuntimeError(
                        f"[Fereld] Authentication failed (401) against {config.control_plane_url}. "
                        "Run `fereld login` or set FERELD_API_KEY."
                    )
                if e.code == 503:
                    raise ControlPlaneUnavailable(
                        f"[Fereld] No matching worker capacity available (503): {err_msg}\n"
                        "Check connected nodes with `fereld status` or join a worker with `fereld worker join`."
                    )
                raise RuntimeError(f"[Fereld] Task submission failed ({e.code}): {err_msg}")
            except urllib.error.URLError as e:
                last_conn_err = e
                if attempt < 2:
                    time.sleep(0.5 * (attempt + 1))
                    continue
        raise ControlPlaneUnavailable(
            f"[Fereld] Could not connect to Control Plane at {config.control_plane_url} ({last_conn_err}).\n"
            "Make sure the Fereld control plane is running and reachable."
        )

    async def _execute_remote_async(self, *args, **kwargs) -> Any:
        call = self.spawn(*args, **kwargs)
        return await call.get_async()

    async def _execute_remote_gen_async(self, q: queue.Queue, *args, **kwargs):
        task_id = self._submit_task(*args, **kwargs)
        ws_url = f"{config.ws_url}/v1/tasks/{task_id}/stream"

        async with connect_authenticated(ws_url, config.api_key) as ws:
            while True:
                msg_raw = await ws.recv()
                msg = json.loads(msg_raw)
                event_type = msg.get("type")

                if event_type == "yield":
                    data_b64 = msg.get("data_b64", "")
                    if data_b64:
                        item = cloudpickle.loads(base64.b64decode(data_b64))
                        q.put(("YIELD", item))

                elif event_type == "log":
                    text = msg.get("data", "")
                    sys.stdout.write(text)
                    sys.stdout.flush()

                elif event_type == "done":
                    q.put(("DONE", None))
                    break

                elif event_type == "error":
                    err = msg.get("error", "Unknown remote error")
                    q.put(("ERROR", RuntimeError(f"\033[31m[Fereld Generator Error]\033[0m {err}")))
                    break

    def map(self, inputs: Iterable[Any]) -> List[Any]:
        """
        Executes this function remotely for each item in inputs in parallel,
        rendering a real-time ASCII progress bar in the terminal.
        """
        input_list = list(inputs)
        total = len(input_list)
        if total == 0:
            return []

        if self.batched:
            chunks = [input_list[i:i + self.max_batch_size] for i in range(0, total, self.max_batch_size)]
            completed = 0
            start_time = time.time()
            all_results = []
            for chunk in chunks:
                chunk_res = self._execute_remote_unbatched(chunk)
                if isinstance(chunk_res, (list, tuple)):
                    all_results.extend(chunk_res)
                else:
                    all_results.append(chunk_res)
                completed += len(chunk)
                bar_width = 30
                filled = int(bar_width * (completed / total)) if total > 0 else bar_width
                bar = ("=" * filled + (">" if filled < bar_width else "")).ljust(bar_width, " ")
                elapsed = round(time.time() - start_time, 1)
                pct = int((completed / total) * 100) if total > 0 else 100
                sys.stdout.write(f"\r\033[36m[Fereld Batch Map]\033[0m [\033[32m{bar}\033[0m] {completed}/{total} items ({elapsed}s) \033[1m{pct}%\033[0m")
                sys.stdout.flush()
            sys.stdout.write("\n")
            sys.stdout.flush()
            return all_results

        completed = 0
        start_time = time.time()

        def _render_progress():
            bar_width = 30
            filled = int(bar_width * (completed / total)) if total > 0 else bar_width
            bar = "=" * filled + (">" if filled < bar_width else "")
            bar = bar.ljust(bar_width, " ")
            elapsed = round(time.time() - start_time, 1)
            pct = int((completed / total) * 100) if total > 0 else 100
            sys.stdout.write(f"\r\033[36m[Fereld Map]\033[0m [\033[32m{bar}\033[0m] {completed}/{total} tasks ({elapsed}s) \033[1m{pct}%\033[0m")
            sys.stdout.flush()

        async def _wrap_task(item, idx):
            nonlocal completed
            res = await self._execute_remote_async(item)
            completed += 1
            _render_progress()
            return (idx, res)

        async def _run_all():
            _render_progress()
            tasks = [_wrap_task(item, i) for i, item in enumerate(input_list)]
            results = await asyncio.gather(*tasks)
            sys.stdout.write("\n")
            sys.stdout.flush()
            results.sort(key=lambda x: x[0])
            return [r[1] for r in results]

        return asyncio.run(_run_all())

    def starmap(self, inputs: Iterable[Iterable[Any]]) -> List[Any]:
        """
        Executes this function remotely for each tuple of arguments in inputs in parallel,
        rendering a real-time ASCII progress bar in the terminal.
        """
        input_list = list(inputs)
        total = len(input_list)
        if total == 0:
            return []

        completed = 0
        start_time = time.time()

        def _render_progress():
            bar_width = 30
            filled = int(bar_width * (completed / total)) if total > 0 else bar_width
            bar = "=" * filled + (">" if filled < bar_width else "")
            bar = bar.ljust(bar_width, " ")
            elapsed = round(time.time() - start_time, 1)
            pct = int((completed / total) * 100) if total > 0 else 100
            sys.stdout.write(f"\r\033[36m[Fereld Starmap]\033[0m [\033[32m{bar}\033[0m] {completed}/{total} tasks ({elapsed}s) \033[1m{pct}%\033[0m")
            sys.stdout.flush()

        async def _wrap_task(item, idx):
            nonlocal completed
            res = await self._execute_remote_async(*item)
            completed += 1
            _render_progress()
            return (idx, res)

        async def _run_all():
            _render_progress()
            tasks = [_wrap_task(item, i) for i, item in enumerate(input_list)]
            results = await asyncio.gather(*tasks)
            sys.stdout.write("\n")
            sys.stdout.flush()
            results.sort(key=lambda x: x[0])
            return [r[1] for r in results]

        return asyncio.run(_run_all())

def gather(*calls: FunctionCall, timeout: Optional[float] = None) -> List[Any]:
    """
    Blocks until all given FunctionCall handles complete and returns their computed results in order.
    """
    if not calls:
        return []

    async def _gather_all():
        tasks = [c.get_async(timeout=timeout) for c in calls]
        return await asyncio.gather(*tasks)

    return asyncio.run(_gather_all())
