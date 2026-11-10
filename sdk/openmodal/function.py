import asyncio
import base64
import json
import sys
import cloudpickle
import urllib.request
import urllib.error
from typing import Any, Callable, Iterable, List, Optional, Union, Dict
from .config import config
from .image import Image
from .volume import Volume

class RemoteFunction:
    def __init__(
        self,
        app: "App",
        fn: Callable,
        image: Union[str, Image] = "python:3.10-slim",
        gpu: bool = False,
        timeout: int = 300,
        volumes: Optional[Dict[str, Volume]] = None,
        is_web_endpoint: bool = False,
        name: Optional[str] = None
    ):
        self.app = app
        self.fn = fn
        self.image = image
        self.gpu = gpu
        self.timeout = timeout
        self.volumes = volumes or {}
        self.is_web_endpoint = is_web_endpoint
        self.name = name or fn.__name__

    def remote(self, *args, **kwargs) -> Any:
        """
        Executes this function remotely on an OpenModal worker node.
        Streams logs directly to stdout/stderr and returns the computed result.
        """
        return asyncio.run(self._execute_remote_async(*args, **kwargs))

    async def _execute_remote_async(self, *args, **kwargs) -> Any:
        # 1. Serialize function and inputs using cloudpickle
        payload_bytes = cloudpickle.dumps({
            "func": self.fn,
            "args": args,
            "kwargs": kwargs,
            "name": self.name,
        })
        payload_b64 = base64.b64encode(payload_bytes).decode("utf-8")

        # Format image recipe
        image_name = self.image if isinstance(self.image, str) else self.image.tag
        image_recipe = self.image.to_dict() if isinstance(self.image, Image) else None

        # Format volumes
        volumes_dict = {
            mount_path: vol.to_dict() for mount_path, vol in self.volumes.items()
        }

        # 2. Dispatch task to Control Plane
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
        except urllib.error.HTTPError as e:
            err_msg = e.read().decode()
            raise RuntimeError(f"[OpenModal] Task submission failed ({e.code}): {err_msg}")
        except urllib.error.URLError:
            raise RuntimeError(
                f"[OpenModal] Could not connect to Control Plane at {config.control_plane_url}.\n"
                "Make sure your OpenModal control plane is running!"
            )

        print(f"\033[36m⚡ [OpenModal]\033[0m Task \033[1m{task_id[:8]}\033[0m dispatched to worker (\033[33m{worker_id}\033[0m)...")

        # 3. Stream real-time logs via WebSocket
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

    def map(self, inputs: Iterable[Any]) -> List[Any]:
        """
        Executes this function remotely for each item in inputs in parallel.
        """
        async def _run_all():
            tasks = [self._execute_remote_async(item) for item in inputs]
            return await asyncio.gather(*tasks)

        return asyncio.run(_run_all())
