import argparse
import asyncio
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import urlparse
from weakref import WeakValueDictionary

import docker
import websockets

try:
    from .bridge_relay import relay_for_containers
except ImportError:
    from bridge_relay import relay_for_containers
try:
    from .worker_files import _discard_container, _parse_cpu_limit, _parse_memory_limit
except ImportError:
    from worker_files import _discard_container, _parse_cpu_limit, _parse_memory_limit
try:
    from .worker_sessions import InteractiveSessions
except ImportError:
    from worker_sessions import InteractiveSessions
try:
    from .worker_tasks import TaskExecution
except ImportError:
    from worker_tasks import TaskExecution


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
                text=True,
                timeout=10,
            )
            if smi.returncode == 0:
                for line in smi.stdout.strip().split("\n"):
                    if line.strip():
                        parts = [p.strip() for p in line.split(",")]
                        if len(parts) != 3 or not parts[0] or not parts[1]:
                            continue
                        memory = int(parts[2]) if parts[2].isdecimal() else None
                        gpus.append({"uuid": parts[0], "name": parts[1], "memory_mb": memory})
        except (OSError, subprocess.SubprocessError):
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

class FereldWorker(TaskExecution, InteractiveSessions):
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
        if self.docker_client.info().get("PidsLimit") is False:
            print("[Worker] Warning: Docker cannot limit the number of processes here, so a task can exhaust the machine.")
        self.specs = detect_hardware()
        # Keep-warm container pool: pool_key -> {container, workdir, keep_warm, last_used, lock}
        self.warm_pool: Dict[str, Dict[str, Any]] = {}
        self._warm_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        # Interactive shell sessions
        self.active_shells: Dict[str, Dict[str, Any]] = {}
        # Active task containers: task_id -> container
        self.active_tasks: Dict[str, Any] = {}
        self._unacknowledged = {}
        self._attempts = {}
        self._report_socket = None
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

        self._bridge_relay = await relay_for_containers(self.docker_client, self.server_url)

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
                        "attempts": {
                            **{attempt: fence for attempt, fence in self._attempts.values()},
                            **{key: report["fencing_token"] for key, report in self._unacknowledged.items()},
                        },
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
                                self._report_socket = ws
                                for report in list(self._unacknowledged.values()):
                                    await ws.send(json.dumps(report))
                            elif msg_type == "TASK_ACK":
                                self._unacknowledged.pop(msg["attempt_id"], None)
                            elif msg_type == "RUN_TASK":
                                if msg["task_id"] in self.active_tasks:
                                    await ws.close(code=4002, reason="Overlapping task execution")
                                    break
                                self.active_tasks[msg["task_id"]] = None
                                asyncio.create_task(self._execute_task(ws, msg))
                            elif msg_type in ("CANCEL_TASK", "LEASE_REJECTED"):
                                if msg_type == "LEASE_REJECTED" and self._attempts.get(msg.get("task_id")) != (
                                    msg.get("attempt_id"), msg.get("fencing_token")
                                ):
                                    continue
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
                                    _discard_container(c_item)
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
                                    _discard_container(item["container"])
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

    async def _send_report(self, payload, *, terminal=False):
        """Keep fenced terminal results until their disposition is acknowledged."""
        if terminal and payload.get("attempt_id") and payload.get("fencing_token") is not None:
            self._unacknowledged[payload["attempt_id"]] = payload
        try:
            await self._report_socket.send(json.dumps(payload))
        except (websockets.exceptions.ConnectionClosed, OSError):
            # Registration replays terminal reports only. Streaming events are not replayable.
            return

    async def _heartbeat_loop(self, ws):
        while True:
            await asyncio.sleep(10)
            try:
                await ws.send(json.dumps({"type": "HEARTBEAT", "timestamp": time.time()}))
                for tid, (attempt, fence) in list(self._attempts.items()):
                    await ws.send(json.dumps({"type": "TASK_HEARTBEAT", "task_id": tid,
                                              "attempt_id": attempt, "fencing_token": fence}))
            except Exception:
                break

    async def _precache_base_images(self):
        """Asynchronously pre-caches standard baseline images (this Python version by default) in local Docker cache."""
        precache_env = os.getenv("FERELD_PRECACHE_IMAGES", f"python:{sys.version_info.major}.{sys.version_info.minor}-slim")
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
                    _discard_container(item["container"], timeout=2)
                    shutil.rmtree(item["workdir"], ignore_errors=True)
                    del self.warm_pool[pool_key]

            for sb_id, entry in list(self.active_sandboxes.items()):
                expires_at = entry.get("expires_at") if isinstance(entry, dict) else None
                if expires_at and now >= expires_at:
                    container = entry.get("container") if isinstance(entry, dict) else entry
                    self.active_sandboxes.pop(sb_id, None)
                    print(f"[Sandbox Expired] TTL reached for {sb_id[:8]}. Cleaning up container...")
                    if container is not None:
                        _discard_container(container)

            for dbg_tid, dbg_entry in list(self.held_debug_sessions.items()):
                if now >= dbg_entry.get("expires_at", 0):
                    self.held_debug_sessions.pop(dbg_tid, None)
                    shutil.rmtree(dbg_entry.get("workdir", ""), ignore_errors=True)
                    print(f"[Debug Hold Expired] Released workspace for {dbg_tid[:8]}")

    def _require_limit_support(self, cpu_val, mem_val):
        """Docker accepts limits it cannot enforce and only warns, so refuse them here."""
        if cpu_val is None and mem_val is None:
            return
        info = self.docker_client.info()
        for value, key, name in ((cpu_val, "CPUCfsQuota", "CPU"), (mem_val, "MemoryLimit", "memory")):
            if value is not None and info.get(key) is False:
                raise RuntimeError(f"Docker on this worker cannot enforce {name} limits. Rootless Docker needs cgroup v2 "
                                   "with that controller delegated to its user.")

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
            extra_run_kwargs["nano_cpus"] = _parse_cpu_limit(cpu_val)
        if mem_val is not None:
            extra_run_kwargs["mem_limit"] = _parse_memory_limit(mem_val)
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
            except (OSError, ValueError, AttributeError) as exc:
                print(f"[Worker] Ignoring unreadable {dev_secrets}: {exc}")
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
