import asyncio
import base64
import json
import queue
import sys
import threading
import cloudpickle
import urllib.request
import urllib.error
from typing import Any, Callable, Iterable, List, Optional, Union, Dict, Generator
from .config import config
from .image import Image
from .volume import Volume
from .secret import Secret

class RemoteFunction:
    def __init__(
        self,
        app: "App",
        fn: Callable,
        image: Union[str, Image] = "python:3.10-slim",
        gpu: Union[bool, str] = False,
        timeout: int = 300,
        keep_warm: int = 0,
        secrets: Optional[List[Secret]] = None,
        volumes: Optional[Dict[str, Volume]] = None,
        is_web_endpoint: bool = False,
        name: Optional[str] = None
    ):
        self.app = app
        self.fn = fn
        self.image = image
        self.gpu = gpu
        self.timeout = timeout
        self.keep_warm = keep_warm
        self.secrets = secrets or []
        self.volumes = volumes or {}
        self.is_web_endpoint = is_web_endpoint
        self.name = name or fn.__name__

    def remote(self, *args, **kwargs) -> Any:
        """
        Executes this function remotely on an OpenModal worker node.
        Streams logs directly to stdout/stderr and returns the computed result.
        """
        return asyncio.run(self._execute_remote_async(*args, **kwargs))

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
        payload_bytes = cloudpickle.dumps({
            "func": self.fn,
            "args": args,
            "kwargs": kwargs,
            "name": self.name,
        })
        payload_b64 = base64.b64encode(payload_bytes).decode("utf-8")

        image_name = self.image if isinstance(self.image, str) else self.image.tag
        image_recipe = self.image.to_dict() if isinstance(self.image, Image) else None
        volumes_dict = {mount_path: vol.to_dict() for mount_path, vol in self.volumes.items()}

        submit_url = f"{config.control_plane_url}/v1/tasks"
        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json",
            "User-Agent": "OpenModal-SDK"
        }
        body = {
            "app_name": self.app.name,
            "function_name": self.name,
            "image": image_name,
            "image_recipe": image_recipe,
            "volumes": volumes_dict,
            "gpu": self.gpu,
            "timeout": self.timeout,
            "keep_warm": self.keep_warm,
            "secrets": [s.to_dict() for s in self.secrets],
            "payload_b64": payload_b64
        }

        try:
            req = urllib.request.Request(
                submit_url,
                data=json.dumps(body).encode("utf-8"),
                headers=headers,
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=10) as res:
                res_data = json.loads(res.read().decode())
                task_id = res_data["task_id"]
                worker_id = res_data.get("worker_id", "queued")
                gpu_tag = f" [GPU: {self.gpu}]" if self.gpu else ""
                warm_tag = f" [Keep-Warm: {self.keep_warm}s]" if self.keep_warm > 0 else ""
                print(f"\033[36m⚡ [OpenModal]\033[0m Task \033[1m{task_id[:8]}\033[0m{gpu_tag}{warm_tag} dispatched to worker (\033[33m{worker_id}\033[0m)...")
                return task_id
        except urllib.error.HTTPError as e:
            err_msg = e.read().decode()
            raise RuntimeError(f"[OpenModal] Task submission failed ({e.code}): {err_msg}")
        except urllib.error.URLError:
            raise RuntimeError(
                f"[OpenModal] Could not connect to Control Plane at {config.control_plane_url}.\n"
                "Make sure your OpenModal control plane is running!"
            )

    async def _execute_remote_async(self, *args, **kwargs) -> Any:
        task_id = self._submit_task(*args, **kwargs)
        import websockets
        ws_url = f"{config.ws_url}/v1/tasks/{task_id}/stream?token={config.api_key}"
        result_payload = None
        error_msg = None

        async with websockets.connect(ws_url) as ws:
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
                    break

                elif event_type == "error":
                    error_msg = msg.get("error", "Unknown remote error occurred")
                    break

        if error_msg:
            raise RuntimeError(f"\033[31m[OpenModal Remote Error]\033[0m {error_msg}")

        return result_payload

    async def _execute_remote_gen_async(self, q: queue.Queue, *args, **kwargs):
        task_id = self._submit_task(*args, **kwargs)
        import websockets
        ws_url = f"{config.ws_url}/v1/tasks/{task_id}/stream?token={config.api_key}"

        async with websockets.connect(ws_url) as ws:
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
                    q.put(("ERROR", RuntimeError(f"\033[31m[OpenModal Generator Error]\033[0m {err}")))
                    break

    def map(self, inputs: Iterable[Any]) -> List[Any]:
        """
        Executes this function remotely for each item in inputs in parallel.
        """
        async def _run_all():
            tasks = [self._execute_remote_async(item) for item in inputs]
            return await asyncio.gather(*tasks)

        return asyncio.run(_run_all())
