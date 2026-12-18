import argparse
import asyncio
import base64
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tarfile
import time
import uuid
from weakref import WeakValueDictionary
from pathlib import Path, PurePosixPath
from typing import Dict, Any, Optional
from urllib.parse import urlparse
import docker
import websockets


try:
    from .s3_sync import sync_volume_down, sync_volume_up
except ImportError:
    from s3_sync import sync_volume_down, sync_volume_up

def _task_warm_key(task: dict) -> Optional[str]:
    invocation = task.get("invocation")
    # A task lease releases its GPU reservation at completion; never retain warm GPU containers.
    if task.get("gpu"):
        return None
    if not task.get("keep_warm") or task.get("mounts") or (invocation and invocation.get("mode") == "asgi_ws"):
        return None
    fields = ("app_name", "function_name", "image", "image_recipe", "volumes", "gpu", "allocated_gpu_uuids", "cpu", "memory", "ports", "sandbox")
    settings = {field: task.get(field) for field in fields}
    settings["org_id"] = task["org_id"]
    settings["env"] = {key: value for key, value in (task.get("env") or {}).items() if key != "FERELD_STORE_TOKEN"}
    return hashlib.sha256(json.dumps(settings, sort_keys=True).encode("utf-8")).hexdigest()


def _mount_member(member: tarfile.TarInfo, destination: str) -> tarfile.TarInfo:
    name = PurePosixPath(member.name)
    if name.is_absolute() or ".." in name.parts or not (member.isfile() or member.isdir()):
        raise tarfile.FilterError("Local mounts require regular files and directories under the workspace")
    return tarfile.data_filter(member, destination)


RUNNER_SCRIPT = """# Fereld Container Runner
import sys
import os
import json
import inspect
import base64
import asyncio
import threading
sys.path.insert(0, "/workspace")

import cloudpickle
import traceback


def _to_json_safe(obj):
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, bytes):
        return obj.decode("utf-8", errors="replace")
    if isinstance(obj, (list, tuple, set)):
        return [_to_json_safe(x) for x in obj]
    if isinstance(obj, dict):
        return {str(k): _to_json_safe(v) for k, v in obj.items()}
    return repr(obj)


def _write_result(result_obj, json_value):
    with open("/workspace/result.pkl", "wb") as f:
        cloudpickle.dump(result_obj, f)
    with open("/workspace/result.json", "w") as jf:
        json.dump({"ok": True, "value": json_value}, jf)


def _resolve_asgi_app(asgi_app):
    app_callable = asgi_app
    if inspect.isfunction(asgi_app) or inspect.ismethod(asgi_app):
        try:
            sig = inspect.signature(asgi_app)
        except (TypeError, ValueError):
            sig = None
        if sig is not None and len(sig.parameters) == 0:
            # A setup/factory failure must fail the task with its own traceback.
            app_callable = asgi_app()
    return app_callable


async def run_asgi_request(asgi_app, req_info):
    raw_query = (
        base64.b64decode(req_info["query_string_b64"])
        if "query_string_b64" in req_info
        else req_info.get("query_string", b"")
    )
    if isinstance(raw_query, str):
        raw_query = raw_query.encode("utf-8")

    raw_body = (
        base64.b64decode(req_info["body_b64"])
        if "body_b64" in req_info
        else req_info.get("body", b"")
    )
    if isinstance(raw_body, str):
        raw_body = raw_body.encode("utf-8")

    raw_headers = []
    for k, v in req_info.get("headers", []):
        kb = k if isinstance(k, bytes) else str(k).lower().encode("latin1")
        vb = v if isinstance(v, bytes) else str(v).encode("latin1")
        raw_headers.append((kb, vb))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": req_info.get("method", "GET"),
        "scheme": "http",
        "path": req_info.get("path", "/"),
        "raw_path": req_info.get("path", "/").encode("latin1"),
        "query_string": raw_query,
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("127.0.0.1", 80),
        "root_path": req_info.get("root_path", ""),
    }

    body_sent = False

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        return {"type": "http.request", "body": b"", "more_body": False}

    response_status = 200
    response_headers = []
    response_body = bytearray()

    async def send(message):
        nonlocal response_status, response_headers, response_body
        mtype = message["type"]
        if mtype == "http.response.start":
            response_status = message["status"]
            response_headers = [
                (k.decode("latin1") if isinstance(k, bytes) else str(k),
                 v.decode("latin1") if isinstance(v, bytes) else str(v))
                for k, v in message.get("headers", [])
            ]
        elif mtype == "http.response.body":
            response_body.extend(message.get("body", b""))

    app_callable = _resolve_asgi_app(asgi_app)
    if inspect.iscoroutine(app_callable):
        app_callable = await app_callable

    res = app_callable(scope, receive, send)
    if inspect.iscoroutine(res):
        await res

    return {
        "status_code": response_status,
        "headers": response_headers,
        "body": bytes(response_body)
    }


async def run_asgi_websocket(asgi_app, ws_scope):
    loop = asyncio.get_running_loop()
    incoming_q = asyncio.Queue()

    def _stdin_reader():
        try:
            while True:
                line = sys.stdin.readline()
                if not line:
                    loop.call_soon_threadsafe(
                        incoming_q.put_nowait, {"type": "websocket.disconnect", "code": 1000}
                    )
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                    if "bytes_b64" in frame:
                        frame["bytes"] = base64.b64decode(frame.pop("bytes_b64"))
                    loop.call_soon_threadsafe(incoming_q.put_nowait, frame)
                except Exception:
                    pass
        except Exception:
            loop.call_soon_threadsafe(
                incoming_q.put_nowait, {"type": "websocket.disconnect", "code": 1006}
            )

    t = threading.Thread(target=_stdin_reader, daemon=True)
    t.start()

    raw_query = base64.b64decode(ws_scope.get("query_string_b64", ""))
    raw_headers = [
        (str(k).lower().encode("latin1"), str(v).encode("latin1"))
        for k, v in ws_scope.get("headers", [])
    ]
    path_val = ws_scope.get("path", "/")
    client_val = tuple(ws_scope.get("client", ["127.0.0.1", 12345]))
    server_val = tuple(ws_scope.get("server", ["127.0.0.1", 8080]))
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "scheme": "ws",
        "path": path_val,
        "raw_path": path_val.encode("latin1"),
        "query_string": raw_query,
        "headers": raw_headers,
        "client": client_val,
        "server": server_val,
        "root_path": ws_scope.get("root_path", ""),
        "subprotocols": [],
    }

    has_connected = False

    async def receive():
        nonlocal has_connected
        if not has_connected:
            has_connected = True
            return {"type": "websocket.connect"}
        return await incoming_q.get()

    async def send(message):
        mtype = message.get("type")
        out = {"type": mtype}
        if mtype == "websocket.accept":
            if message.get("subprotocol"):
                out["subprotocol"] = message["subprotocol"]
        elif mtype == "websocket.send":
            if "text" in message and message["text"] is not None:
                out["text"] = message["text"]
            elif "bytes" in message and message["bytes"] is not None:
                out["bytes_b64"] = base64.b64encode(message["bytes"]).decode("ascii")
        elif mtype == "websocket.close":
            out["code"] = message.get("code", 1000)
        print("__OM_ASGI_WS__" + json.dumps(out) + "__OM_END__", flush=True)

    app_callable = _resolve_asgi_app(asgi_app)
    if inspect.iscoroutine(app_callable):
        app_callable = await app_callable

    res = app_callable(scope, receive, send)
    if inspect.iscoroutine(res):
        await res


def main():
    try:
        with open("/workspace/payload.pkl", "rb") as f:
            data = cloudpickle.load(f)

        func = data["func"]
        args = data.get("args", ())
        kwargs = data.get("kwargs", {})
        is_asgi = data.get("is_asgi", False) or getattr(func, "__fereld_asgi__", False)

        inv = None
        if os.path.exists("/workspace/invocation.json"):
            with open("/workspace/invocation.json", "r") as invf:
                inv = json.load(invf)

        if inv:
            mode = inv.get("mode", "")
            if mode == "asgi_ws":
                asyncio.run(run_asgi_websocket(func, inv.get("ws_scope") or {}))
                _write_result({"ws_closed": True}, {"ws_closed": True})
                sys.exit(0)
            elif mode == "asgi_http":
                result = asyncio.run(run_asgi_request(func, inv.get("asgi_request") or {}))
                json_asgi = {
                    "status_code": result["status_code"],
                    "headers": result["headers"],
                    "body_b64": base64.b64encode(result["body"]).decode("ascii"),
                }
                _write_result(result, json_asgi)
                sys.exit(0)
            elif mode == "llm":
                candidate_kwargs = inv.get("candidate_kwargs") or {}
                sig = inspect.signature(func)
                has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                if has_varkw:
                    kwargs = {k: v for k, v in candidate_kwargs.items() if v is not None}
                else:
                    kwargs = {k: v for k, v in candidate_kwargs.items() if k in sig.parameters}
                args = ()
            elif mode == "web":
                web_kwargs = inv.get("kwargs") or {}
                sig = inspect.signature(func)
                param_names = list(sig.parameters.keys())
                if (
                    len(param_names) == 1
                    and param_names[0] not in web_kwargs
                    and not any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
                ):
                    args = (web_kwargs,)
                    kwargs = {}
                else:
                    args = ()
                    kwargs = web_kwargs

        if is_asgi and "asgi_request" in data:
            req_info = data["asgi_request"]
            result = asyncio.run(run_asgi_request(func, req_info))
            json_asgi = {
                "status_code": result["status_code"],
                "headers": result["headers"],
                "body_b64": base64.b64encode(result["body"]).decode("ascii"),
            }
            _write_result(result, json_asgi)
            sys.exit(0)

        # Execute target function
        result = func(*args, **kwargs)

        # Check if function is a generator (LLM Token Streaming / yield)
        is_gen = inspect.isgenerator(result) or (
            hasattr(result, "__iter__") and hasattr(result, "__next__") and not isinstance(result, (list, tuple, dict, set, str, bytes))
        )

        if is_gen:
            for item in result:
                item_bytes = cloudpickle.dumps(item)
                b64 = base64.b64encode(item_bytes).decode("utf-8")
                json_b64 = base64.b64encode(json.dumps(_to_json_safe(item)).encode("utf-8")).decode("ascii")
                print(f"__OM_YIELD__{b64}__OM_YIELD_JSON__{json_b64}__OM_END__", flush=True)

            _write_result("__OM_GEN_COMPLETE__", "__OM_GEN_COMPLETE__")
        else:
            _write_result(result, _to_json_safe(result))

        sys.exit(0)
    except Exception as e:
        import json as _json
        print("\\n[Container Exception Caught]:", file=sys.stderr)
        tb_str = traceback.format_exc()
        traceback.print_exc(file=sys.stderr)
        try:
            tb_obj = sys.exc_info()[2]
            frames = []
            last_picklable_locals = {}
            cur = tb_obj
            while cur is not None:
                f = cur.tb_frame
                loc_reprs = {}
                cur_picklable = {}
                for lk, lv in list(f.f_locals.items())[:30]:
                    if lk.startswith("__") and lk.endswith("__"):
                        continue
                    try:
                        loc_reprs[str(lk)] = repr(lv)[:300]
                    except Exception:
                        loc_reprs[str(lk)] = "<unrepresentable>"
                    try:
                        cloudpickle.dumps(lv)
                        cur_picklable[str(lk)] = lv
                    except Exception:
                        pass
                frames.append({
                    "filename": f.f_code.co_filename,
                    "function": f.f_code.co_name,
                    "lineno": cur.tb_lineno,
                    "locals": loc_reprs,
                })
                last_picklable_locals = cur_picklable
                cur = cur.tb_next

            with open("/workspace/debug_context.json", "w") as df:
                _json.dump({
                    "exception_type": type(e).__name__,
                    "exception_message": str(e),
                    "traceback": tb_str,
                    "frames": frames,
                }, df)

            hold_sec = float(os.environ.get("FERELD_DEBUG_HOLD_SECONDS", "0") or 0)
            if hold_sec > 0:
                try:
                    with open("/workspace/debug_locals.pkl", "wb") as lf:
                        cloudpickle.dump({"locals": last_picklable_locals, "frames": frames}, lf)
                except Exception:
                    pass
        except Exception:
            pass
        sys.exit(1)

if __name__ == "__main__":
    main()
"""

def detect_hardware():
    """Detects available system specs (CPUs, RAM, GPUs)."""
    hostname = socket.gethostname()
    cpu_count = os.cpu_count() or 1
    ram_gb = 8.0

    # Try psutil for exact RAM
    try:
        import psutil
        ram_gb = round(psutil.virtual_memory().total / (1024 ** 3), 1)
    except Exception:
        pass

    gpus = []

    # 1. Explicit override via FERELD_GPUS env var (e.g. "NVIDIA RTX 4090:24576,NVIDIA A100:81920")
    env_gpus = os.getenv("FERELD_GPUS")
    if env_gpus:
        for entry in env_gpus.split(","):
            entry = entry.strip()
            if not entry:
                continue
            if ":" in entry:
                name, mem = entry.split(":", 1)
                gpus.append({"name": name.strip(), "memory_mb": int(mem.strip())})
            else:
                gpus.append({"name": entry, "memory_mb": 16384})

    # 2. Check for NVIDIA GPUs via nvidia-smi (capture real UUIDs when available)
    if not gpus:
        try:
            smi = subprocess.run(
                ["nvidia-smi", "--query-gpu=uuid,name,memory.total", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True
            )
            if smi.returncode == 0:
                for line in smi.stdout.strip().split("\n"):
                    if line.strip():
                        parts = [p.strip() for p in line.split(",")]
                        if len(parts) >= 3:
                            gpus.append({"uuid": parts[0], "name": parts[1], "memory_mb": parts[2]})
                        elif len(parts) == 2:
                            gpus.append({"name": parts[0], "memory_mb": parts[1]})
                        else:
                            gpus.append({"name": parts[0], "memory_mb": "Unknown"})
        except Exception:
            pass

    # 3. Check for Apple Silicon GPU (Metal / MPS)
    if not gpus and sys.platform == "darwin":
        try:
            proc = subprocess.run(["sysctl", "-n", "machdep.cpu.brand_string"], capture_output=True, text=True)
            cpu_brand = proc.stdout.strip()
            if any(k in cpu_brand for k in ["Apple", "M1", "M2", "M3", "M4"]):
                gpus.append({
                    "name": f"{cpu_brand} (Apple Metal/MPS)",
                    "memory_mb": int(ram_gb * 1024)
                })
        except Exception:
            pass

    return {
        "hostname": hostname,
        "cpu_count": cpu_count,
        "ram_gb": ram_gb,
        "gpus": gpus
    }

class FereldWorker:
    def __init__(self, server_url: str, token: str, worker_id: str = None, max_containers: int = 4, region: str = "local"):
        self.server_url = server_url.rstrip("/")
        self.token = token
        self.worker_id = worker_id or f"node-{uuid.uuid4().hex[:8]}"
        # Unique per process start; lets a restarted worker tell its own containers from a predecessor's.
        self.instance_id = uuid.uuid4().hex
        self.max_containers = max_containers
        self.region = region
        try:
            self.docker_client = docker.from_env()
            self.docker_client.ping()
        except Exception as e:
            raise RuntimeError(
                f"Cannot connect to Docker daemon ({e}). Ensure Docker Desktop / dockerd is running and accessible to this user."
            ) from e
        self.specs = detect_hardware()
        # Keep-warm container pool: pool_key -> {container, workdir, keep_warm, last_used, lock}
        self.warm_pool: Dict[str, Dict[str, Any]] = {}
        self._warm_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # Interactive shell sessions
        self.active_shells: Dict[str, Dict[str, Any]] = {}
        # Active task containers: task_id -> container
        self.active_tasks: Dict[str, Any] = {}
        # Attached stdin sockets for live ASGI WebSocket containers
        self.active_ws_inputs: Dict[str, Any] = {}
        # Canceled task IDs to suppress duplicate failure reporting
        self._canceled_tasks = set()
        # Active sandboxes: sandbox_id -> {container, expires_at, timeout}
        self.active_sandboxes: Dict[str, Any] = {}
        # Held failed workspaces for interactive post-mortem debugging: task_id -> {workdir, image, expires_at}
        self.held_debug_sessions: Dict[str, Dict[str, Any]] = {}

    LABEL_MANAGED = "fereld.managed"

    def _container_labels(self, kind: str) -> Dict[str, str]:
        """Labels on every container this worker starts, so leftovers can be found after a crash."""
        return {
            self.LABEL_MANAGED: "true",
            "fereld.kind": kind,
            "fereld.worker_id": str(getattr(self, "worker_id", "")),
            "fereld.worker_instance": str(getattr(self, "instance_id", "")),
            "fereld.worker_host": socket.gethostname(),
            "fereld.worker_pid": str(os.getpid()),
        }

    async def _send_report(self, ws, payload: dict, terminal: bool = False) -> None:
        """Sends a task message on the live control-plane connection. While the control plane is
        unreachable, logs are dropped, but a task's final result is kept and re-sent after the
        worker registers again, so a control-plane restart never loses (or re-runs) an attempt."""
        target = getattr(self, "_current_ws", None) or ws
        try:
            await target.send(json.dumps(payload))
        except Exception:
            if not terminal:
                return
            self.__dict__.setdefault("_pending_reports", []).append(payload)
            print(f"[Worker] Control plane unreachable; holding {payload.get('type')} for {str(payload.get('task_id'))[:8]} until reconnect")

    async def _flush_pending_reports(self, ws) -> None:
        pending, self._pending_reports = list(getattr(self, "_pending_reports", [])), []
        for payload in pending:
            await self._send_report(ws, payload, terminal=True)

    @staticmethod
    def _kill_task_container(container) -> None:
        """SIGKILLs a task container so the task and every child process in it stop at once."""
        if container is None:
            return
        try:
            container.kill()
        except Exception:
            pass

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True
        except (OSError, ValueError):
            return False
        return True

    def _is_orphaned(self, labels: Dict[str, str]) -> bool:
        """A managed container is orphaned when no live worker owns it.

        Owned by an earlier run of this worker id, or by a worker process on this
        host that no longer exists. Containers of other live workers sharing the
        Docker daemon are left alone.
        """
        if labels.get(self.LABEL_MANAGED) != "true":
            return False
        if labels.get("fereld.worker_instance") == self.instance_id:
            return False
        if labels.get("fereld.worker_id") == self.worker_id:
            return True
        if labels.get("fereld.worker_host") == socket.gethostname():
            try:
                return not self._pid_alive(int(labels.get("fereld.worker_pid", "")))
            except ValueError:
                return False
        return False

    def reap_orphaned_containers(self) -> list:
        """Removes containers a previous worker process left behind. Set FERELD_REAP_ORPHANS=0 to disable."""
        if os.getenv("FERELD_REAP_ORPHANS", "1").strip().lower() in ("0", "false", "no"):
            return []
        removed = []
        try:
            candidates = self.docker_client.containers.list(all=True, filters={"label": f"{self.LABEL_MANAGED}=true"})
        except Exception as e:
            print(f"[Orphan Cleanup Warning] Could not list containers: {e}")
            return removed
        for c in candidates:
            labels = (getattr(c, "labels", None) or {})
            if not self._is_orphaned(labels):
                continue
            try:
                c.remove(force=True)
                removed.append(c.name)
            except Exception as e:
                print(f"[Orphan Cleanup Warning] Could not remove {getattr(c, 'name', c)}: {e}")
        if removed:
            print(f"[Orphan Cleanup] Removed {len(removed)} container(s) left by a previous worker: {', '.join(removed)}")
        return removed

    def _sandbox_runtimes(self) -> list:
        """Advertise only explicitly installed supported runtimes."""
        try:
            runtimes = self.docker_client.info().get("Runtimes") or {}
            return ["docker", "gvisor"] if "runsc" in runtimes else ["docker"]
        except Exception:
            return ["docker"]

    @staticmethod
    def _build_gpu_device_requests(use_gpu, specs: dict, allocated_gpu_uuids: Optional[list] = None) -> list:
        """Builds Docker NVIDIA GPU DeviceRequest list pinned to scheduler-allocated UUIDs (fail-closed)."""
        if not use_gpu:
            return []
        gpus = (specs or {}).get("gpus") or []
        has_nvidia = any(
            str(g.get("uuid") or "").startswith(("GPU-", "MIG-"))
            or "nvidia" in str(g.get("name", "")).lower()
            for g in gpus
        )
        if has_nvidia:
            uuids = [str(u) for u in (allocated_gpu_uuids or []) if str(u).strip()]
            if not uuids:
                raise RuntimeError("GPU task refused: missing scheduler-allocated GPU UUIDs (fail-closed)")
            known = {str(g["uuid"]) for g in gpus if g.get("uuid")}
            if len(set(uuids)) != len(uuids) or not set(uuids).issubset(known):
                raise RuntimeError("GPU task refused: invalid or unknown allocated GPU UUID")
            return [docker.types.DeviceRequest(device_ids=uuids, capabilities=[["gpu"]])]
        return []

    @property
    def ws_url(self) -> str:
        if self.server_url.startswith("https://"):
            base = "wss://" + self.server_url[len("https://"):]
        elif self.server_url.startswith("http://"):
            base = "ws://" + self.server_url[len("http://"):]
        else:
            base = f"ws://{self.server_url}"
        return f"{base}/ws/worker"

    def _connect_control_plane(self):
        """Connects with the cluster token in an Authorization header so it never appears in URLs or access logs."""
        headers = {"Authorization": f"Bearer {self.token}"}
        try:
            major = int(str(websockets.__version__).split(".")[0])
        except (AttributeError, ValueError):
            major = 0
        kwargs = {"ping_interval": 20, "ping_timeout": 20}
        if major >= 14:
            return websockets.connect(self.ws_url, additional_headers=headers, **kwargs)
        return websockets.connect(self.ws_url, extra_headers=headers, **kwargs)

    async def run(self):
        print(f"\033[36m[Fereld Worker Agent]\033[0m ID: \033[1m{self.worker_id}\033[0m")
        print(f"Host: {self.specs['hostname']} | CPUs: {self.specs['cpu_count']} | RAM: {self.specs['ram_gb']}GB")
        if self.specs["gpus"]:
            gpu_names = ", ".join(g["name"] for g in self.specs["gpus"])
            print(f"GPUs Detected: {len(self.specs['gpus'])}x [{gpu_names}]")
        else:
            print("GPUs Detected: None (CPU Mode)")
        print(f"Connecting to Control Plane: {self.server_url} ...")

        await asyncio.get_running_loop().run_in_executor(None, self.reap_orphaned_containers)

        # Start background warm container reaper & image pre-caching
        asyncio.create_task(self._reap_warm_containers())
        asyncio.create_task(self._precache_base_images())

        retry_delay = 2
        while True:
            try:
                async with self._connect_control_plane() as ws:
                    # 1. Send Handshake
                    handshake = {
                        "type": "REGISTER",
                        # Tasks this process still runs or still has to report; the control plane
                        # recovers any other task leased to this worker id.
                        "active_task_ids": sorted(
                            set(self.active_tasks) | {p.get("task_id") for p in getattr(self, "_pending_reports", [])}
                        ),
                        "worker_id": self.worker_id,
                        "hostname": self.specs["hostname"],
                        "cpu_count": self.specs["cpu_count"],
                        "ram_gb": self.specs["ram_gb"],
                        "gpus": self.specs["gpus"],
                        "max_containers": self.max_containers,
                        "region": self.region,
                        "sandbox_runtimes": await asyncio.get_running_loop().run_in_executor(None, self._sandbox_runtimes),
                    }
                    await ws.send(json.dumps(handshake))

                    # 2. Start heartbeat & message loop
                    heartbeat_task = asyncio.create_task(self._heartbeat_loop(ws))
                    loop = asyncio.get_running_loop()
                    try:
                        async for msg_raw in ws:
                            msg = json.loads(msg_raw)
                            msg_type = msg.get("type")
                            if msg_type == "REGISTERED":
                                if msg.get("worker_id") != self.worker_id:
                                    raise SystemExit("The control plane confirmed a different worker identity")
                                print(f"Registered as available worker. ID: {self.worker_id}", flush=True)
                                retry_delay = 2
                                self._current_ws = ws
                                await self._flush_pending_reports(ws)
                            elif msg_type == "RUN_TASK":
                                asyncio.create_task(self._execute_task(ws, msg))
                            elif msg_type == "CANCEL_TASK":
                                tid = msg.get("task_id")
                                canceled = getattr(self, "_canceled_tasks", None)
                                if canceled is not None and tid:
                                    canceled.add(tid)
                                print(f"[Worker] Canceling task {tid[:8]} (stopping container)...")
                                ws_in = getattr(self, "active_ws_inputs", {}).pop(tid, None)
                                if ws_in:
                                    try:
                                        if isinstance(ws_in, tuple):
                                            _, sock_to_close = ws_in
                                            if sock_to_close:
                                                sock_to_close.close()
                                        elif hasattr(ws_in, "close"):
                                            ws_in.close()
                                    except Exception:
                                        pass
                                c_item = self.active_tasks.pop(tid, None)
                                if c_item:
                                    try:
                                        c_item.stop(timeout=1)
                                        c_item.remove(force=True)
                                    except Exception:
                                        pass
                            elif msg_type == "ASGI_WS_FRAME":
                                tid = msg.get("task_id")
                                frame = msg.get("frame") or {}
                                ws_inputs = getattr(self, "active_ws_inputs", {})
                                for _ in range(100):
                                    if tid in ws_inputs:
                                        break
                                    await asyncio.sleep(0.05)
                                entry = ws_inputs.get(tid)
                                if entry:
                                    def _send_to_container_stdin():
                                        raw_line = (json.dumps(frame) + "\n").encode("utf-8")
                                        s = None
                                        cntr = None
                                        if isinstance(entry, tuple):
                                            cntr, s = entry
                                        elif hasattr(entry, "_sock"):
                                            s = entry
                                        sent = False
                                        if s and hasattr(s, "_sock"):
                                            try:
                                                s._sock.sendall(raw_line)
                                                sent = True
                                            except Exception:
                                                sent = False
                                        if not sent and cntr:
                                            try:
                                                newsock = cntr.attach_socket(params={"stdin": 1, "stream": 1})
                                                newsock._sock.sendall(raw_line)
                                                if hasattr(self, "active_ws_inputs"):
                                                    self.active_ws_inputs[tid] = (cntr, newsock)
                                                sent = True
                                            except Exception:
                                                pass
                                    await loop.run_in_executor(None, _send_to_container_stdin)
                            elif msg_type == "START_SHELL":
                                asyncio.create_task(self._start_shell(ws, msg))
                            elif msg_type == "SHELL_INPUT":
                                session_id = msg.get("session_id")
                                for _ in range(250):
                                    if session_id in self.active_shells:
                                        break
                                    await asyncio.sleep(0.1)

                                if session_id in self.active_shells:
                                    try:
                                        self.active_shells[session_id]["sock"]._sock.send(msg.get("data", "").encode())
                                    except Exception as e:
                                        print(f"[Shell Input Send Error]: {e}")
                            elif msg_type == "SHELL_RESIZE":
                                session_id = msg.get("session_id")
                                rows = msg.get("rows", 24)
                                cols = msg.get("cols", 80)
                                if session_id in self.active_shells:
                                    try:
                                        c = self.active_shells[session_id]["container"]
                                        c.resize(height=rows, width=cols)
                                    except Exception:
                                        pass
                            elif msg_type == "STOP_SHELL":
                                session_id = msg.get("session_id")
                                item = self.active_shells.pop(session_id, None)
                                if item:
                                    try:
                                        item["container"].stop(timeout=1)
                                        item["container"].remove(force=True)
                                    except Exception:
                                        pass
                            elif msg_type == "CREATE_SANDBOX":
                                asyncio.create_task(self._create_sandbox(ws, msg))
                            elif msg_type == "EXEC_SANDBOX":
                                asyncio.create_task(self._exec_sandbox(ws, msg))
                            elif msg_type == "TERMINATE_SANDBOX":
                                asyncio.create_task(self._terminate_sandbox(ws, msg))
                            elif msg_type == "DEBUG_EVAL":
                                asyncio.create_task(self._debug_eval(ws, msg))
                            elif msg_type == "DEBUG_RELEASE":
                                tid = msg.get("task_id")
                                entry = self.held_debug_sessions.pop(tid, None)
                                if entry and entry.get("workdir"):
                                    shutil.rmtree(entry["workdir"], ignore_errors=True)
                    finally:
                        heartbeat_task.cancel()
                        if getattr(self, "_current_ws", None) is ws:
                            self._current_ws = None

            except websockets.exceptions.InvalidStatus as e:
                if e.response.status_code in (401, 403):
                    raise SystemExit("Worker authentication rejected. Check enrollment or revocation.") from None
                print(
                    f"\033[31mControl Plane rejected worker handshake ({e}). "
                    f"Verify --token / FERELD_CLUSTER_TOKEN matches the control plane's cluster token.\033[0m"
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 1.5, 30)
            except (websockets.exceptions.ConnectionClosed, ConnectionRefusedError) as e:
                if isinstance(e, websockets.exceptions.ConnectionClosed) and e.rcvd and e.rcvd.code in (4001, 4003):
                    raise SystemExit("Worker access denied or revoked. Contact the operator.") from None
                print(
                    f"\033[33mDisconnected from Control Plane at {self.server_url} ({e}). "
                    f"Verify the server URL is reachable and FERELD_CLUSTER_TOKEN matches. Retrying in {retry_delay}s...\033[0m"
                )
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 1.5, 30)
            except Exception as e:
                import traceback
                print(f"\033[31m[Worker Error]\033[0m {e}")
                traceback.print_exc()
                await asyncio.sleep(retry_delay)

    async def _heartbeat_loop(self, ws):
        while True:
            await asyncio.sleep(10)
            try:
                await ws.send(json.dumps({"type": "HEARTBEAT", "timestamp": time.time()}))
            except Exception:
                break

    async def _precache_base_images(self):
        """Asynchronously pre-caches standard baseline images (e.g. python:3.10-slim) in local Docker cache."""
        precache_env = os.getenv("FERELD_PRECACHE_IMAGES", "python:3.10-slim")
        target_images = [img.strip() for img in precache_env.split(",") if img.strip()]
        loop = asyncio.get_running_loop()

        for img_name in target_images:
            def _check_and_pull():
                try:
                    self.docker_client.images.get(img_name)
                    return True
                except Exception:
                    try:
                        print(f"[Image Pre-cache] Pulling base image {img_name} in background...")
                        self.docker_client.images.pull(img_name)
                        print(f"[Image Pre-cache] Successfully cached {img_name}")
                        return True
                    except Exception as err:
                        print(f"[Image Pre-cache Warning] Could not pull {img_name}: {err}")
                        return False

            await loop.run_in_executor(None, _check_and_pull)

    async def _reap_warm_containers(self):
        """Periodically checks and shuts down idle keep-warm containers and expired sandboxes."""
        while True:
            await asyncio.sleep(2)
            now = time.time()
            for pool_key, item in list(self.warm_pool.items()):
                lock = self._warm_locks.get(pool_key)
                idle_seconds = now - item["last_used"]
                if idle_seconds > item["keep_warm"] and not (lock and lock.locked()):
                    print(f"[Keep-Warm Expired] Container for \033[33m{pool_key}\033[0m idle {int(idle_seconds)}s > {item['keep_warm']}s. Releasing...")
                    try:
                        container = item["container"]
                        container.stop(timeout=2)
                        container.remove(force=True)
                    except Exception as e:
                        print(f"[Keep-Warm Cleanup Error]: {e}")
                    shutil.rmtree(item["workdir"], ignore_errors=True)
                    del self.warm_pool[pool_key]

            for sb_id, entry in list(self.active_sandboxes.items()):
                expires_at = entry.get("expires_at") if isinstance(entry, dict) else None
                if expires_at and now >= expires_at:
                    container = entry.get("container") if isinstance(entry, dict) else entry
                    self.active_sandboxes.pop(sb_id, None)
                    print(f"[Sandbox Expired] TTL reached for {sb_id[:8]}. Cleaning up container...")
                    if container is not None:
                        try:
                            container.stop(timeout=1)
                            container.remove(force=True)
                        except Exception as e:
                            print(f"[Sandbox Cleanup Error]: {e}")

            for dbg_tid, dbg_entry in list(self.held_debug_sessions.items()):
                if now >= dbg_entry.get("expires_at", 0):
                    self.held_debug_sessions.pop(dbg_tid, None)
                    shutil.rmtree(dbg_entry.get("workdir", ""), ignore_errors=True)
                    print(f"[Debug Hold Expired] Released workspace for {dbg_tid[:8]}")

    @staticmethod
    def _build_resource_kwargs(cpu_val, mem_val, allow_network: bool = True) -> dict:
        """Converts CPU, memory, and baseline isolation limits into Docker container run keyword arguments."""
        extra_run_kwargs = {
            "pids_limit": int(os.getenv("FERELD_CONTAINER_PIDS_LIMIT", "512")),
            "security_opt": ["no-new-privileges:true"],
        }
        if not allow_network:
            extra_run_kwargs["network_mode"] = "none"
        if cpu_val is not None:
            try:
                extra_run_kwargs["nano_cpus"] = int(float(cpu_val) * 1_000_000_000)
            except Exception:
                pass

        if mem_val is not None:
            try:
                mem_str = str(mem_val).lower().strip()
                import re
                m = re.match(r"^(\d+(?:\.\d+)?)\s*([a-zA-Z]*)$", mem_str)
                if m:
                    val, unit = m.group(1), m.group(2)
                    if not unit or unit in ("m", "mb", "mi", "mib"):
                        mem_str = f"{int(float(val))}m"
                    elif unit in ("g", "gb", "gi", "gib"):
                        mem_str = f"{int(float(val))}g"
                    elif unit in ("k", "kb", "ki", "kib"):
                        mem_str = f"{int(float(val))}k"
                extra_run_kwargs["mem_limit"] = mem_str
            except Exception:
                pass
        return extra_run_kwargs

    def _refresh_docker_if_needed(self, err: Exception):
        """Reinitializes Docker client if a socket or HTTP connection drop occurred."""
        err_str = f"{type(err).__name__}: {err}".lower()
        if any(k in err_str for k in ("connection", "remotedisconnected", "protocol", "socket", "broken pipe", "filenotfounderror")):
            try:
                self.docker_client = docker.from_env()
                print("[Worker] Refreshed Docker client connection after transient socket error.")
            except Exception as re_err:
                print(f"[Worker] Failed to refresh Docker client: {re_err}")

    def _container_server_url(self) -> str:
        """Translates loopback control plane URLs for container-to-host networking."""
        c_server_url = self.server_url
        if "localhost" in c_server_url or "127.0.0.1" in c_server_url:
            c_server_url = c_server_url.replace("localhost", "host.docker.internal").replace("127.0.0.1", "host.docker.internal")
        return c_server_url

    async def _prepare_task_container(self, ws, task_data: dict, loop, ctx: dict):
        """Builds custom images, syncs volumes, unpacks mounts, and obtains/boots the task container."""
        task_id = task_data["task_id"]
        image = task_data.get("image", "python:3.10-slim")
        image_recipe = task_data.get("image_recipe")
        volumes_cfg = task_data.get("volumes", {})
        use_gpu = task_data.get("gpu", False)
        pool_key = ctx["warm_key"]
        keep_warm = task_data["keep_warm"] if pool_key is not None else 0
        payload_b64 = task_data["payload_b64"]

        c_server_url = self._container_server_url()

        # 1. Custom Image Build / Cache Check
        if image_recipe and "dockerfile" in image_recipe:
            target_tag = image_recipe.get("tag", image)
            image_exists = False
            try:
                self.docker_client.images.get(target_tag)
                image_exists = True
            except docker.errors.ImageNotFound:
                image_exists = False

            if not image_exists:
                await ws.send(json.dumps({
                    "type": "LOG",
                    "task_id": task_id,
                    "data": f"[Worker] Building custom container layer (\033[36m{target_tag}\033[0m)...\n"
                }))
                dockerfile_content = image_recipe["dockerfile"]
                build_functions = image_recipe.get("build_functions", [])

                def _build_image_sync():
                    dockerfile_io = io.BytesIO(dockerfile_content.encode("utf-8"))
                    base_build_tag = f"{target_tag}-stage1" if build_functions else target_tag
                    self.docker_client.images.build(
                        fileobj=dockerfile_io,
                        tag=base_build_tag,
                        rm=True
                    )

                    if build_functions:
                        current_tag = base_build_tag
                        for idx, bf in enumerate(build_functions):
                            bf_name = bf.get("name", "build_fn")
                            bf_payload_b64 = bf.get("payload_b64", "")
                            stage_workdir = f"/tmp/fereld_bf_{uuid.uuid4().hex[:8]}"
                            os.makedirs(stage_workdir, exist_ok=True)
                            try:
                                payload_bytes = base64.b64decode(bf_payload_b64)
                                with open(os.path.join(stage_workdir, "bf_payload.pkl"), "wb") as f:
                                    f.write(payload_bytes)

                                bf_script = """import cloudpickle, base64, sys
with open('/tmp_bf/bf_payload.pkl', 'rb') as f:
    d = cloudpickle.load(f)
fn = d['func']
args = d.get('args', ())
kwargs = d.get('kwargs', {})
fn(*args, **kwargs)
"""
                                with open(os.path.join(stage_workdir, "run_bf.py"), "w") as f:
                                    f.write(bf_script)

                                temp_c = self.docker_client.containers.run(
                                    image=current_tag,
                                    command=["python", "/tmp_bf/run_bf.py"],
                                    volumes={stage_workdir: {"bind": "/tmp_bf", "mode": "rw"}},
                                    labels=self._container_labels("build"),
                                    detach=True
                                )
                                res = temp_c.wait()
                                if res.get("StatusCode", 0) != 0:
                                    logs = temp_c.logs().decode(errors="replace")
                                    temp_c.remove(force=True)
                                    raise RuntimeError(f"Build function '{bf_name}' failed: {logs}")

                                next_tag = target_tag if idx == len(build_functions) - 1 else f"{target_tag}-stage{idx+2}"
                                temp_c.commit(repository=next_tag)
                                temp_c.remove(force=True)
                                current_tag = next_tag
                            finally:
                                shutil.rmtree(stage_workdir, ignore_errors=True)

                    return self.docker_client.images.get(target_tag)

                await loop.run_in_executor(None, _build_image_sync)
                await ws.send(json.dumps({
                    "type": "LOG",
                    "task_id": task_id,
                    "data": f"[Worker] Image built & cached locally: \033[32m{target_tag}\033[0m\n"
                }))
            image = target_tag

        # 2. Setup Persistent Volumes with S3 Sync Down
        volume_mounts = {}
        shm_host_dir = "/tmp/fereld_shm"
        os.makedirs(shm_host_dir, exist_ok=True)
        volume_mounts[shm_host_dir] = {"bind": "/tmp/fereld_shm", "mode": "rw"}

        snap_host_dir = "/tmp/fereld_snapshots"
        os.makedirs(snap_host_dir, exist_ok=True)
        volume_mounts[snap_host_dir] = {"bind": "/tmp/fereld_snapshots", "mode": "rw"}

        volume_root = Path("/tmp/fereld_volumes").resolve()
        operator_endpoint = os.getenv("FERELD_S3_ENDPOINT") or os.getenv("AWS_ENDPOINT_URL")
        operator_bucket = os.getenv("FERELD_S3_BUCKET")
        for container_path, vol_meta in volumes_cfg.items():
            name = vol_meta["name"]
            host_vol_dir = volume_root / name
            if host_vol_dir.parent != volume_root or host_vol_dir.resolve() != host_vol_dir:
                raise ValueError("Invalid worker volume path")
            if (vol_meta.get("s3_endpoint") not in (None, operator_endpoint)
                    or vol_meta.get("s3_bucket") not in (None, operator_bucket)
                    or vol_meta.get("s3_prefix") not in (None, name)):
                raise ValueError("Volume storage is configured by the worker operator")
            host_vol_dir.mkdir(parents=True, exist_ok=True)
            sync_config = {"name": name}
            sync_volume_down(sync_config, str(host_vol_dir))
            volume_mounts[str(host_vol_dir)] = {"bind": container_path, "mode": "rw"}
            ctx.setdefault("mounted_volumes", []).append((sync_config, str(host_vol_dir)))

        # 3. Check for warm container reuse (disabled for bidirectional stdin WS sessions)
        invocation = task_data.get("invocation")
        is_asgi_ws = isinstance(invocation, dict) and invocation.get("mode") == "asgi_ws"
        is_warm_execution = False
        workdir = None
        container = None

        if keep_warm > 0 and pool_key in self.warm_pool:
            warm_entry = self.warm_pool[pool_key]
            container = warm_entry["container"]
            workdir = warm_entry["workdir"]
            # Check container health
            try:
                container.reload()
                if container.status == "running":
                    is_warm_execution = True
                    await ws.send(json.dumps({
                        "type": "LOG",
                        "task_id": task_id,
                        "data": f"[Worker] Reusing warm container for \033[33m{pool_key}\033[0m (0ms Cold Start)!\n"
                    }))
            except Exception:
                is_warm_execution = False

        if not is_warm_execution:
            # A recovered task can overlap its previous attempt on the same host.
            workspace_root = "/tmp/fereld_warm" if keep_warm > 0 else "/tmp/fereld_runs"
            workdir = os.path.join(workspace_root, uuid.uuid4().hex)
            os.makedirs(workdir, exist_ok=False)
            ctx["workdir"] = workdir
            volume_mounts[workdir] = {"bind": "/workspace", "mode": "rw"}

            # Inject cloudpickle runtime into container workspace
            import cloudpickle
            cp_src = os.path.dirname(cloudpickle.__file__)
            shutil.copytree(cp_src, os.path.join(workdir, "cloudpickle"), dirs_exist_ok=True)

            # Inject fereld SDK into container
            from importlib.util import find_spec
            sdk_src = Path(find_spec("fereld").origin).parent
            shutil.copytree(sdk_src, os.path.join(workdir, "fereld"), dirs_exist_ok=True)
        else:
            ctx["workdir"] = workdir
            ctx["container"] = container

        ctx["is_warm"] = is_warm_execution

        # Unpack local code mounts into workspace BEFORE container launch
        mounts_cfg = task_data.get("mounts", [])
        for m in mounts_cfg:
            remote_path = m.get("remote_path", "/workspace")
            tar_b64 = m.get("tar_b64")
            file_count = m.get("file_count", 0)
            if not tar_b64:
                continue

            tar_bytes = base64.b64decode(tar_b64)
            tar_io = io.BytesIO(tar_bytes)

            target = PurePosixPath(remote_path)
            if ".." in target.parts:
                raise ValueError("Local mount target must stay under the workspace")
            if target.is_relative_to("/workspace"):
                target = target.relative_to("/workspace")
            elif target.is_absolute():
                target = target.relative_to("/")
            dest_dir = Path(workdir).joinpath(*target.parts)
            dest_dir.mkdir(parents=True, exist_ok=True)
            with tarfile.open(fileobj=tar_io, mode="r:gz") as tar:
                tar.extractall(path=dest_dir, filter=_mount_member)

            await ws.send(json.dumps({
                "type": "LOG",
                "task_id": task_id,
                "data": f"[Worker Mount] Mounted {file_count} file(s) into \033[36m{remote_path}\033[0m\n"
            }))

        # Write runner and payload into workspace BEFORE container launch
        with open(os.path.join(workdir, "runner.py"), "w") as f:
            f.write(RUNNER_SCRIPT)

        payload_bytes = base64.b64decode(payload_b64)
        with open(os.path.join(workdir, "payload.pkl"), "wb") as f:
            f.write(payload_bytes)

        invocation_file = os.path.join(workdir, "invocation.json")
        if invocation is not None:
            with open(invocation_file, "w") as invf:
                json.dump(invocation, invf)
        elif os.path.exists(invocation_file):
            os.remove(invocation_file)

        for old_res in ("result.pkl", "result.json"):
            old_path = os.path.join(workdir, old_res)
            if os.path.exists(old_path):
                os.remove(old_path)

        if not is_warm_execution:
            # GPU configuration (pin to scheduler-allocated GPU UUIDs when provided)
            allocated_gpu_uuids = task_data.get("allocated_gpu_uuids") or []
            device_requests = self._build_gpu_device_requests(use_gpu, self.specs, allocated_gpu_uuids=allocated_gpu_uuids)
            if use_gpu and not device_requests:
                req_gpu_str = str(use_gpu).lower()
                if "apple" not in req_gpu_str and "mps" not in req_gpu_str:
                    raise RuntimeError("GPU requested, but host has no NVIDIA GPU passthrough (fail-closed)")

            container_env = {
                "FERELD_CONTROL_PLANE_URL": c_server_url,
                "PYTHONPATH": "/workspace"
            }
            if task_data.get("env"):
                container_env.update(task_data["env"])
            if allocated_gpu_uuids:
                container_env["CUDA_VISIBLE_DEVICES"] = ",".join(str(u) for u in allocated_gpu_uuids)
                container_env["NVIDIA_VISIBLE_DEVICES"] = container_env["CUDA_VISIBLE_DEVICES"]

            # Resource constraints (CPU & Memory)
            cpu_val = task_data.get("cpu")
            mem_val = task_data.get("memory")
            extra_run_kwargs = self._build_resource_kwargs(cpu_val, mem_val)

            # Port forward mappings
            ports_val = task_data.get("ports", [])
            if ports_val:
                port_bindings = {}
                for p in ports_val:
                    port_bindings[f"{p}/tcp"] = int(p)
                extra_run_kwargs["ports"] = port_bindings

            res_tags = []
            if cpu_val:
                res_tags.append(f"CPU: {cpu_val}")
            if mem_val:
                res_tags.append(f"RAM: {mem_val}")
            if ports_val:
                for p in ports_val:
                    res_tags.append(f"Port: {p}->{p}")
            res_str = f" [{', '.join(res_tags)}]" if res_tags else ""

            # Genuine Runtime Isolation (Fail-Closed on Unsupported Runtimes)
            sandbox = (task_data.get("sandbox") or "docker").lower().strip()
            if sandbox in ("gvisor", "kata", "firecracker", "microvm"):
                available_runtimes = {}
                try:
                    info = await loop.run_in_executor(None, self.docker_client.info)
                    available_runtimes = {k.lower(): k for k in (info.get("Runtimes") or {}).keys()}
                except Exception:
                    available_runtimes = {}

                if sandbox == "gvisor":
                    if "runsc" not in available_runtimes:
                        raise RuntimeError(
                            "Isolation policy fail-closed: gVisor ('runsc') runtime was requested but is not installed on this worker."
                        )
                    extra_run_kwargs["runtime"] = available_runtimes["runsc"]
                elif sandbox == "kata":
                    kata_rt = available_runtimes.get("kata") or available_runtimes.get("kata-runtime")
                    if not kata_rt:
                        raise RuntimeError(
                            "Isolation policy fail-closed: Kata ('kata'/'kata-runtime') runtime was requested but is not installed on this worker."
                        )
                    extra_run_kwargs["runtime"] = kata_rt
                elif sandbox == "firecracker":
                    fc_rt = available_runtimes.get("firecracker")
                    if not fc_rt:
                        raise RuntimeError(
                            "Isolation policy fail-closed: Firecracker ('firecracker') runtime was requested but is not installed on this worker."
                        )
                    extra_run_kwargs["runtime"] = fc_rt
                else:
                    kata_rt = available_runtimes.get("kata") or available_runtimes.get("kata-runtime")
                    fc_rt = available_runtimes.get("firecracker")
                    if not kata_rt and not fc_rt:
                        raise RuntimeError(
                            f"Isolation policy fail-closed: '{sandbox}' isolation requires Kata Containers or Firecracker, which is not installed on this worker."
                        )
                    extra_run_kwargs["runtime"] = fc_rt or kata_rt

                extra_run_kwargs["security_opt"] = ["no-new-privileges:true"]
                extra_run_kwargs["cap_drop"] = ["ALL"]
                extra_run_kwargs["pids_limit"] = 64
                extra_run_kwargs["tmpfs"] = {"/tmp": "rw,noexec,nosuid,size=64m"}
                await ws.send(json.dumps({
                    "type": "LOG",
                    "task_id": task_id,
                    "data": f"[Isolated Runtime: {sandbox}] Enforcing hardware/kernel isolation boundary\n"
                }))
            elif sandbox in ("hardened_docker", "hardened"):
                extra_run_kwargs["security_opt"] = ["no-new-privileges:true"]
                extra_run_kwargs["cap_drop"] = ["ALL"]
                extra_run_kwargs["pids_limit"] = 64
                extra_run_kwargs["network_mode"] = "none"
                extra_run_kwargs["tmpfs"] = {"/tmp": "rw,noexec,nosuid,size=64m"}

            # Never allow untrusted workloads to mount host Docker socket or sensitive host paths
            forbidden_prefixes = ("/var/run/docker.sock", "/run/docker.sock", "/etc", "/root", "/proc", "/sys")
            for host_bind in list(volume_mounts.keys()):
                norm_bind = os.path.normpath(str(host_bind))
                if any(norm_bind == fp or norm_bind.startswith(fp + "/") for fp in forbidden_prefixes):
                    raise RuntimeError(f"Security policy blocked forbidden host mount: {host_bind}")

            await ws.send(json.dumps({
                "type": "LOG",
                "task_id": task_id,
                "data": f"[Worker] Booting container with image \033[1m{image}\033[0m{res_str}...\n"
            }))
            if ports_val:
                for p in ports_val:
                    await ws.send(json.dumps({
                        "type": "LOG",
                        "task_id": task_id,
                        "data": f"[Port Forwarded] Container port \033[36m{p}\033[0m forwarded to \033[32mhttp://localhost:{p}\033[0m\n"
                    }))

            # Start container: keep alive if keep_warm > 0, else execute runner directly
            def _create_container():
                if keep_warm > 0:
                    cmd = ["tail", "-f", "/dev/null"]
                else:
                    cmd = ["python", "-u", "/workspace/runner.py"]

                run_kwargs = dict(extra_run_kwargs)
                if is_asgi_ws:
                    run_kwargs["stdin_open"] = True

                try:
                    c = self.docker_client.containers.run(
                        image=image,
                        command=cmd,
                        volumes=volume_mounts,
                        environment=container_env,
                        extra_hosts={"host.docker.internal": "host-gateway"},
                        device_requests=device_requests,
                        detach=True,
                        remove=False,
                        labels=self._container_labels("task"),
                        **run_kwargs
                    )
                    ws_sock = c.attach_socket(params={"stdin": 1, "stream": 1}) if is_asgi_ws else None
                    return c, ws_sock
                except docker.errors.ImageNotFound as img_err:
                    raise RuntimeError(
                        f"Container image '{image}' could not be pulled or found. Verify image name and registry credentials: {img_err}"
                    ) from img_err
                except docker.errors.APIError as api_err:
                    err_text = str(api_err)
                    if device_requests and ("nvidia" in err_text.lower() or "gpu" in err_text.lower() or "device" in err_text.lower()):
                        raise RuntimeError(
                            f"Failed to attach NVIDIA GPU to container '{image}' (check nvidia-container-toolkit & Docker daemon runtime): {api_err}"
                        ) from api_err
                    raise

            container, ws_sock = await loop.run_in_executor(None, _create_container)
            ctx["container"] = container
            if ws_sock is not None and hasattr(self, "active_ws_inputs"):
                self.active_ws_inputs[task_id] = (container, ws_sock)

            if keep_warm > 0:
                self.warm_pool[pool_key] = {
                    "container": container,
                    "workdir": workdir,
                    "keep_warm": keep_warm,
                    "last_used": time.time()
                }

    async def _execute_task(self, ws, task_data: dict):
        task_id = task_data["task_id"]
        app_name = task_data.get("app_name", "default")
        function_name = task_data.get("function_name", "default")
        pool_key = None
        keep_warm = 0
        acquired_warm_lock = None

        print(f"\n[Task Received] {task_id[:8]} ({app_name}/{function_name}) [keep_warm={keep_warm}s]")

        loop = asyncio.get_running_loop()
        c_server_url = self._container_server_url()
        container = None
        workdir = None
        is_warm_execution = False
        held_for_debug = False
        ctx = {"container": None, "workdir": None, "is_warm": False}
        self.active_tasks[task_id] = None

        try:
            pool_key = _task_warm_key(task_data)
            if pool_key is not None:
                lock = self._warm_locks.setdefault(pool_key, asyncio.Lock())
                await lock.acquire()
                acquired_warm_lock = lock
                keep_warm = task_data["keep_warm"]
            ctx["warm_key"] = pool_key
            await self._prepare_task_container(ws, task_data, loop, ctx)
            container = ctx["container"]
            workdir = ctx["workdir"]
            is_warm_execution = ctx["is_warm"]
            result_file = os.path.join(workdir, "result.pkl")
            result_json_file = os.path.join(workdir, "result.json")
            if container:
                self.active_tasks[task_id] = container

            # Stream output
            if is_warm_execution or keep_warm > 0:
                # Exec inside running warm container
                def _exec_stream():
                    exec_env = ["PYTHONPATH=/workspace", f"FERELD_CONTROL_PLANE_URL={c_server_url}"]
                    if task_data.get("env"):
                        for k, v in task_data["env"].items():
                            exec_env.append(f"{k}={v}")

                    exec_inst = container.client.api.exec_create(
                        container.id,
                        cmd=["python", "-u", "/workspace/runner.py"],
                        environment=exec_env
                    )
                    exec_id = exec_inst["Id"]
                    stream = container.client.api.exec_start(exec_id, stream=True)
                    buf = ""
                    for chunk in stream:
                        buf += chunk.decode("utf-8", errors="replace")
                        while "\n" in buf:
                            line, buf = buf.split("\n", 1)
                            yield line + "\n"
                    if buf:
                        yield buf

                stream_gen = _exec_stream()
            else:
                # Standard container logs
                def _stream_logs():
                    for chunk in container.logs(stream=True, follow=True):
                        yield chunk.decode("utf-8", errors="replace")

                stream_gen = _stream_logs()

            if task_id in getattr(self, "_canceled_tasks", ()):
                # CANCEL_TASK arrived while the container was still being prepared.
                await loop.run_in_executor(None, self._kill_task_container, container)

            task_timeout = float(task_data.get("timeout") or 0)
            run_deadline = time.monotonic() + task_timeout if task_timeout > 0 else None
            timed_out = False

            # Iterate stream lines and detect structured ASGI WS / Yield markers
            while True:
                next_line = loop.run_in_executor(None, lambda: next(stream_gen, None))
                if run_deadline is None:
                    line = await next_line
                else:
                    try:
                        line = await asyncio.wait_for(next_line, timeout=max(0.0, run_deadline - time.monotonic()))
                    except asyncio.TimeoutError:
                        # Killing the container ends every process in it and unblocks the log stream.
                        timed_out = True
                        await loop.run_in_executor(None, self._kill_task_container, container)
                        if keep_warm > 0 and pool_key is not None:
                            self.warm_pool.pop(pool_key, None)
                            keep_warm = 0
                        break
                if line is None:
                    break

                if "__OM_ASGI_WS__" in line and "__OM_END__" in line:
                    start_idx = line.find("__OM_ASGI_WS__") + len("__OM_ASGI_WS__")
                    end_idx = line.find("__OM_END__", start_idx)
                    if end_idx != -1:
                        try:
                            ev = json.loads(line[start_idx:end_idx])
                            await self._send_report(ws, {
                                "type": "ASGI_WS_EVENT",
                                "task_id": task_id,
                                "event": ev,
                            })
                        except Exception:
                            pass
                elif "__OM_YIELD__" in line and "__OM_END__" in line:
                    start_idx = line.find("__OM_YIELD__") + len("__OM_YIELD__")
                    end_idx = line.find("__OM_END__", start_idx)
                    raw_section = line[start_idx:end_idx] if end_idx != -1 else line[start_idx:]
                    data_json_val = None
                    if "__OM_YIELD_JSON__" in raw_section:
                        yield_b64, json_b64 = raw_section.split("__OM_YIELD_JSON__", 1)
                        try:
                            data_json_val = json.loads(base64.b64decode(json_b64).decode("utf-8"))
                        except Exception:
                            data_json_val = None
                    else:
                        yield_b64 = raw_section
                    yield_payload = {
                        "type": "YIELD",
                        "task_id": task_id,
                        "data_b64": yield_b64,
                    }
                    if task_data.get("attempt_id") is not None:
                        yield_payload["attempt_id"] = task_data.get("attempt_id")
                    if task_data.get("fencing_token") is not None:
                        yield_payload["fencing_token"] = task_data.get("fencing_token")
                    if data_json_val is not None:
                        yield_payload["data_json"] = data_json_val
                    await self._send_report(ws, yield_payload)
                else:
                    log_payload = {
                        "type": "LOG",
                        "task_id": task_id,
                        "data": line
                    }
                    if task_data.get("attempt_id") is not None:
                        log_payload["attempt_id"] = task_data.get("attempt_id")
                    if task_data.get("fencing_token") is not None:
                        log_payload["fencing_token"] = task_data.get("fencing_token")
                    await self._send_report(ws, log_payload)

            # Check completion result (with retry for host filesystem flush on macOS Docker VirtioFS)
            result_found = False
            for _ in range(0 if timed_out else 25):
                if os.path.exists(result_file) and os.path.getsize(result_file) > 0:
                    result_found = True
                    break
                await asyncio.sleep(0.04)

            if result_found:
                with open(result_file, "rb") as f:
                    result_bytes = f.read()
                result_b64 = base64.b64encode(result_bytes).decode("utf-8")
                result_json_str = None
                if os.path.exists(result_json_file) and os.path.getsize(result_json_file) > 0:
                    try:
                        with open(result_json_file, "r") as jf:
                            result_json_str = jf.read()
                    except Exception:
                        result_json_str = None

                complete_msg = {
                    "type": "TASK_COMPLETE",
                    "task_id": task_id,
                    "result_b64": result_b64
                }
                if task_data.get("attempt_id") is not None:
                    complete_msg["attempt_id"] = task_data.get("attempt_id")
                if task_data.get("fencing_token") is not None:
                    complete_msg["fencing_token"] = task_data.get("fencing_token")
                if result_json_str is not None:
                    complete_msg["result_json"] = result_json_str
                await self._send_report(ws, complete_msg, terminal=True)
                print(f"[Task Completed] {task_id[:8]}")

                if keep_warm > 0 and pool_key in self.warm_pool:
                    self.warm_pool[pool_key]["last_used"] = time.time()
            elif task_id in getattr(self, "_canceled_tasks", set()):
                print(f"[Task Canceled Cleanly] {task_id[:8]}")
            elif timed_out:
                err_msg = f"Task timed out after {task_timeout:g}s; its container was killed"
                timeout_payload = {"type": "TASK_FAILED", "task_id": task_id, "error": err_msg}
                if task_data.get("attempt_id") is not None:
                    timeout_payload["attempt_id"] = task_data.get("attempt_id")
                if task_data.get("fencing_token") is not None:
                    timeout_payload["fencing_token"] = task_data.get("fencing_token")
                await self._send_report(ws, timeout_payload, terminal=True)
                print(f"[Task Timed Out] {task_id[:8]} after {task_timeout:g}s")
            else:
                dbg_ctx = None
                err_msg = "Execution exited without writing result.pkl"
                debug_file = os.path.join(workdir, "debug_context.json") if workdir else None
                if debug_file and os.path.exists(debug_file):
                    try:
                        with open(debug_file, "r") as df:
                            dbg_ctx = json.load(df)
                        exc_t = dbg_ctx.get("exception_type")
                        exc_m = dbg_ctx.get("exception_message")
                        if exc_t:
                            err_msg = f"{exc_t}: {exc_m}"
                    except Exception:
                        dbg_ctx = None

                hold_sec = float((task_data.get("env") or {}).get("FERELD_DEBUG_HOLD_SECONDS", 0) or 0)
                if hold_sec > 0 and dbg_ctx is not None and workdir:
                    held_for_debug = True
                    self.held_debug_sessions[task_id] = {
                        "workdir": workdir,
                        "image": task_data.get("image", "python:3.10-slim"),
                        "expires_at": time.time() + min(hold_sec, 600.0),
                    }
                    dbg_ctx["held_for_eval"] = True

                fail_payload = {
                    "type": "TASK_FAILED",
                    "task_id": task_id,
                    "error": err_msg,
                }
                if task_data.get("attempt_id") is not None:
                    fail_payload["attempt_id"] = task_data.get("attempt_id")
                if task_data.get("fencing_token") is not None:
                    fail_payload["fencing_token"] = task_data.get("fencing_token")
                if dbg_ctx is not None:
                    fail_payload["debug_context"] = dbg_ctx

                await self._send_report(ws, fail_payload, terminal=True)
                print(f"[Task Failed] {task_id[:8]} ({err_msg})")

        except Exception as e:
            self._refresh_docker_if_needed(e)
            container = ctx.get("container") or container
            workdir = ctx.get("workdir") or workdir
            if keep_warm > 0 and pool_key in self.warm_pool:
                try:
                    self.warm_pool[pool_key]["container"].reload()
                except Exception:
                    self.warm_pool.pop(pool_key, None)
            try:
                err_payload = {
                    "type": "TASK_FAILED",
                    "task_id": task_id,
                    "error": f"Worker execution error: {str(e)}"
                }
                if task_data.get("attempt_id") is not None:
                    err_payload["attempt_id"] = task_data.get("attempt_id")
                if task_data.get("fencing_token") is not None:
                    err_payload["fencing_token"] = task_data.get("fencing_token")
                await self._send_report(ws, err_payload, terminal=True)
            except Exception as send_err:
                print(f"[Worker] Could not send TASK_FAILED for {task_id[:8]}: {send_err}")
            print(f"[Task Error] {task_id[:8]}: {e}")

        finally:
            try:
                self.active_tasks.pop(task_id, None)
                if hasattr(self, "active_ws_inputs"):
                    ws_in = self.active_ws_inputs.pop(task_id, None)
                    if ws_in:
                        try:
                            if isinstance(ws_in, tuple):
                                _, s_close = ws_in
                                if s_close:
                                    s_close.close()
                            elif hasattr(ws_in, "close"):
                                ws_in.close()
                        except Exception:
                            pass
                if hasattr(self, "_canceled_tasks"):
                    self._canceled_tasks.discard(task_id)
                container = ctx.get("container") or container
                workdir = ctx.get("workdir") or workdir
                # Sync volumes up to S3
                for sync_config, host_vol_dir in ctx.get("mounted_volumes", []):
                    sync_volume_up(sync_config, host_vol_dir)

                # If not keep-warm, cleanup container and workspace immediately (unless held for debug eval)
                if keep_warm <= 0:
                    if container:
                        try:
                            await loop.run_in_executor(None, lambda: container.remove(force=True))
                        except Exception:
                            pass
                    if not held_for_debug and workdir and os.path.exists(workdir):
                        shutil.rmtree(workdir, ignore_errors=True)
            finally:
                if acquired_warm_lock is not None:
                    acquired_warm_lock.release()


    async def _start_shell(self, ws, msg: dict):
        """Starts an interactive shell inside a container and pipes I/O directly to the control plane."""
        session_id = msg["session_id"]
        image = msg.get("image", "python:3.10-slim")
        use_gpu = msg.get("gpu", False)
        loop = asyncio.get_running_loop()

        try:
            device_requests = self._build_gpu_device_requests(use_gpu, self.specs, allocated_gpu_uuids=msg.get("allocated_gpu_uuids"))

            def _spawn_shell():
                c = self.docker_client.containers.run(
                    image=image,
                    command=["/bin/sh"],
                    stdin_open=True,
                    tty=True,
                    detach=True,
                    device_requests=device_requests,
                    labels=self._container_labels("shell"),
                )
                sock = c.attach_socket(params={"stdin": 1, "stdout": 1, "stderr": 1, "stream": 1})
                return c, sock

            container, sock = await loop.run_in_executor(None, _spawn_shell)
            self.active_shells[session_id] = {"container": container, "sock": sock}
            print(f"[Interactive Shell] Spawned session {session_id} on container {container.short_id}", flush=True)

            await ws.send(json.dumps({
                "type": "SHELL_OUTPUT",
                "session_id": session_id,
                "data": f"\r\n\033[32m[Container {container.short_id} Online]\033[0m\r\n# "
            }))
        except Exception as e:
            import traceback
            print(f"[Shell Spawn Error]: {e}", flush=True)
            traceback.print_exc()
            await ws.send(json.dumps({
                "type": "SHELL_OUTPUT",
                "session_id": session_id,
                "data": f"\r\n\033[31m[Container Spawn Failed: {e}]\033[0m\r\n"
            }))
            return

        def _read_pty():
            while session_id in self.active_shells:
                try:
                    raw_data = sock._sock.recv(1024)
                    if not raw_data:
                        break
                    fut = asyncio.run_coroutine_threadsafe(
                        ws.send(json.dumps({
                            "type": "SHELL_OUTPUT",
                            "session_id": session_id,
                            "data": raw_data.decode("utf-8", errors="replace")
                        })),
                        loop
                    )
                    fut.result(timeout=5)
                except Exception as e:
                    print(f"[Shell PTY Read Error]: {e}")
                    break

            # Shell closed
            try:
                container.stop(timeout=1)
                container.remove(force=True)
            except Exception:
                pass
            self.active_shells.pop(session_id, None)

        import threading
        t = threading.Thread(target=_read_pty, daemon=True)
        t.start()

    async def _create_sandbox(self, ws, msg: dict):
        req_id = msg.get("request_id")
        sandbox_id = msg.get("sandbox_id")
        image = msg.get("image", "python:3.10-slim")
        runtime = msg.get("runtime", "docker")
        allow_network = msg.get("allow_network", runtime == "docker")
        extra_run_kwargs = self._build_resource_kwargs(msg.get("cpu"), msg.get("memory"), allow_network=allow_network)
        loop = asyncio.get_running_loop()

        def _boot():
            if runtime not in self._sandbox_runtimes():
                raise RuntimeError(f"Sandbox runtime {runtime!r} is unavailable; no fallback is permitted")
            if runtime == "gvisor":
                if allow_network:
                    raise RuntimeError("gVisor sandbox preview requires network isolation")
                extra_run_kwargs.update(runtime="runsc", network_mode="none", cap_drop=["ALL"], user="65534:65534")
            try:
                self.docker_client.images.get(image)
            except Exception:
                try:
                    self.docker_client.images.pull(image)
                except Exception:
                    pass
            container = self.docker_client.containers.run(
                image=image,
                command=["tail", "-f", "/dev/null"],
                detach=True,
                remove=False,
                name=f"om-sb-{sandbox_id}",
                labels=self._container_labels("sandbox"),
                **extra_run_kwargs
            )
            if runtime == "gvisor":
                try:
                    container.reload()
                    if container.attrs.get("HostConfig", {}).get("Runtime") != "runsc":
                        raise RuntimeError("Docker did not confirm the requested runsc runtime")
                except Exception:
                    container.remove(force=True)
                    raise
            return container

        try:
            container = await loop.run_in_executor(None, _boot)
            ttl_s = float(msg.get("timeout", 600) or 600)
            self.active_sandboxes[sandbox_id] = {
                "container": container,
                "expires_at": (time.time() + ttl_s) if ttl_s > 0 else None,
                "timeout": ttl_s,
            }
            await ws.send(json.dumps({
                "type": "SANDBOX_RESPONSE",
                "request_id": req_id,
                "status": "CREATED",
                "runtime": runtime,
                "sandbox_id": sandbox_id
            }))
            print(f"[Sandbox Created] {sandbox_id[:8]} ({image}, ttl={int(ttl_s)}s)")
        except Exception as e:
            self._refresh_docker_if_needed(e)
            try:
                await ws.send(json.dumps({
                    "type": "SANDBOX_RESPONSE",
                    "request_id": req_id,
                    "status": "ERROR",
                    "error": str(e)
                }))
            except Exception:
                pass

    async def _exec_sandbox(self, ws, msg: dict):
        req_id = msg.get("request_id")
        sandbox_id = msg.get("sandbox_id")
        cmd = msg.get("command")
        workdir = msg.get("workdir")
        loop = asyncio.get_running_loop()

        entry = self.active_sandboxes.get(sandbox_id)
        container = entry.get("container") if isinstance(entry, dict) else entry
        expires_at = entry.get("expires_at") if isinstance(entry, dict) else None
        if expires_at and time.time() >= expires_at:
            self.active_sandboxes.pop(sandbox_id, None)
            if container is not None:
                try:
                    container.stop(timeout=1)
                    container.remove(force=True)
                except Exception:
                    pass
            container = None

        if not container:
            await ws.send(json.dumps({
                "type": "SANDBOX_RESPONSE",
                "request_id": req_id,
                "status": "ERROR",
                "error": f"Sandbox {sandbox_id} not found or expired on this worker"
            }))
            return

        def _do_exec():
            res = container.exec_run(cmd, stdout=True, stderr=True, demux=True, workdir=workdir)
            out_b, err_b = res.output
            stdout_str = out_b.decode("utf-8", errors="replace") if out_b else ""
            stderr_str = err_b.decode("utf-8", errors="replace") if err_b else ""
            return res.exit_code, stdout_str, stderr_str

        try:
            exit_code, stdout_str, stderr_str = await loop.run_in_executor(None, _do_exec)
            await ws.send(json.dumps({
                "type": "SANDBOX_RESPONSE",
                "request_id": req_id,
                "status": "COMPLETED",
                "exit_code": exit_code,
                "stdout": stdout_str,
                "stderr": stderr_str
            }))
        except Exception as e:
            await ws.send(json.dumps({
                "type": "SANDBOX_RESPONSE",
                "request_id": req_id,
                "status": "ERROR",
                "error": str(e)
            }))

    async def _terminate_sandbox(self, ws, msg: dict):
        req_id = msg.get("request_id")
        sandbox_id = msg.get("sandbox_id")
        entry = self.active_sandboxes.pop(sandbox_id, None)
        container = entry.get("container") if isinstance(entry, dict) else entry
        if container:
            try:
                container.stop(timeout=1)
                container.remove(force=True)
                print(f"[Sandbox Terminated] {sandbox_id[:8]}")
            except Exception:
                pass
        await ws.send(json.dumps({
            "type": "SANDBOX_RESPONSE",
            "request_id": req_id,
            "status": "TERMINATED",
            "sandbox_id": sandbox_id
        }))

    async def _debug_eval(self, ws, msg: dict):
        req_id = msg.get("request_id")
        task_id = msg.get("task_id")
        expr = msg.get("expression", "")
        entry = self.held_debug_sessions.get(task_id)
        if not entry or not os.path.exists(os.path.join(entry["workdir"], "debug_locals.pkl")):
            await ws.send(json.dumps({
                "type": "DEBUG_RESPONSE",
                "request_id": req_id,
                "status": "ERROR",
                "error": "No held debug workspace found on worker",
            }))
            return

        eval_script = (
            "import sys\n"
            "sys.path.insert(0, '/workspace')\n"
            "import cloudpickle\n"
            "data = cloudpickle.load(open('/workspace/debug_locals.pkl', 'rb'))\n"
            "ns = data.get('locals', {})\n"
            "val = eval(sys.argv[1], {'__builtins__': __builtins__}, ns)\n"
            "print(repr(val))\n"
        )
        loop = asyncio.get_running_loop()

        def _run_eval():
            out = self.docker_client.containers.run(
                image=entry["image"],
                command=["python", "-c", eval_script, expr],
                volumes={entry["workdir"]: {"bind": "/workspace", "mode": "ro"}},
                labels=self._container_labels("debug"),
                remove=True,
                stdout=True,
                stderr=True,
            )
            return out.decode("utf-8", errors="replace").strip()

        try:
            res_str = await loop.run_in_executor(None, _run_eval)
            await ws.send(json.dumps({
                "type": "DEBUG_RESPONSE",
                "request_id": req_id,
                "status": "OK",
                "source": "worker_container",
                "result": res_str,
            }))
        except Exception as e:
            await ws.send(json.dumps({
                "type": "DEBUG_RESPONSE",
                "request_id": req_id,
                "status": "ERROR",
                "error": str(e),
            }))

def _resolve_worker_cluster_token(server_url: str, cli_token: Optional[str]) -> str:
    token = (cli_token or os.getenv("FERELD_CLUSTER_TOKEN", "")).strip()
    if token:
        return token
    host = (urlparse(server_url).hostname or "").lower()
    if host in ("localhost", "127.0.0.1", "::1", "[::1]"):
        dev_secrets = Path.home() / ".fereld" / "dev-secrets.json"
        if dev_secrets.exists():
            try:
                data = json.loads(dev_secrets.read_text())
                if data.get("cluster_token"):
                    return str(data["cluster_token"]).strip()
            except Exception:
                pass
    raise SystemExit(
        "Missing worker cluster token.\n"
        "Pass `--token <FERELD_CLUSTER_TOKEN>` or set `FERELD_CLUSTER_TOKEN` in your environment.\n"
        "For local quickstart, start the control plane first so ~/.fereld/dev-secrets.json is created."
    )


def main():
    parser = argparse.ArgumentParser(description="Fereld Worker Agent Daemon")
    parser.add_argument("--server", default=os.getenv("FERELD_CONTROL_PLANE_URL", "http://localhost:8080"), help="Control Plane URL")
    parser.add_argument("--token", default="", help="Cluster Join Token (or set FERELD_CLUSTER_TOKEN)")
    parser.add_argument("--id", default=None, help="Custom Worker ID")
    parser.add_argument("--max-containers", type=int, default=4, help="Maximum concurrent containers")
    parser.add_argument("--region", default="local", help="Worker geographic region (e.g. us-east, eu-west, local)")
    args = parser.parse_args()

    cluster_token = _resolve_worker_cluster_token(args.server, args.token)

    try:
        worker = FereldWorker(
            server_url=args.server,
            token=cluster_token,
            worker_id=args.id,
            max_containers=args.max_containers,
            region=args.region
        )
        asyncio.run(worker.run())
    except KeyboardInterrupt:
        print("\nFereld Worker shutting down gracefully.")
    except RuntimeError as e:
        raise SystemExit(f"Worker startup failed: {e}")


if __name__ == "__main__":
    main()
