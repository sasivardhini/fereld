import cloudpickle
import base64
import requests
from typing import Callable, Optional, Union, Dict
from .function import RemoteFunction
from .image import Image
from .volume import Volume
from .config import config

class App:
    def __init__(self, name: str = "default-app"):
        self.name = name
        self.registered_endpoints = []

    def function(
        self,
        image: Union[str, Image] = "python:3.10-slim",
        gpu: bool = False,
        timeout: int = 300,
        volumes: Optional[Dict[str, Volume]] = None,
        name: Optional[str] = None
    ) -> Callable[[Callable], RemoteFunction]:
        """
        Decorator that marks a Python function for remote serverless execution.
        """
        def decorator(fn: Callable) -> RemoteFunction:
            return RemoteFunction(
                app=self,
                fn=fn,
                image=image,
                gpu=gpu,
                timeout=timeout,
                volumes=volumes,
                name=name
            )
        return decorator

    def web_endpoint(
        self,
        method: str = "POST",
        image: Union[str, Image] = "python:3.10-slim",
        gpu: bool = False,
        timeout: int = 300,
        volumes: Optional[Dict[str, Volume]] = None,
        name: Optional[str] = None
    ) -> Callable[[Callable], RemoteFunction]:
        """
        Decorator that exposes a Python function as a public HTTPS web endpoint with scale-to-zero.
        """
        def decorator(fn: Callable) -> RemoteFunction:
            remote_fn = RemoteFunction(
                app=self,
                fn=fn,
                image=image,
                gpu=gpu,
                timeout=timeout,
                volumes=volumes,
                is_web_endpoint=True,
                name=name
            )
            # Register endpoint with control plane
            self._register_web_endpoint(remote_fn, method)
            return remote_fn
        return decorator

    def _register_web_endpoint(self, remote_fn: RemoteFunction, method: str):
        endpoint_url = f"{config.control_plane_url}/v1/web/register"
        headers = {
            "Authorization": f"Bearer {config.api_key}",
            "Content-Type": "application/json"
        }
        
        # Package function
        payload_bytes = cloudpickle.dumps({
            "func": remote_fn.fn,
            "args": (),
            "kwargs": {},
            "name": remote_fn.name,
        })
        payload_b64 = base64.b64encode(payload_bytes).decode("utf-8")
        
        image_name = remote_fn.image if isinstance(remote_fn.image, str) else remote_fn.image.tag
        image_recipe = remote_fn.image.to_dict() if isinstance(remote_fn.image, Image) else None
        volumes_dict = {m: v.to_dict() for m, v in remote_fn.volumes.items()}

        body = {
            "app_name": self.name,
            "function_name": remote_fn.name,
            "method": method.upper(),
            "image": image_name,
            "image_recipe": image_recipe,
            "volumes": volumes_dict,
            "gpu": remote_fn.gpu,
            "timeout": remote_fn.timeout,
            "payload_b64": payload_b64
        }
        try:
            res = requests.post(endpoint_url, json=body, headers=headers, timeout=5)
            if res.ok:
                url_path = res.json().get("endpoint_url", f"/web/{self.name}/{remote_fn.name}")
                full_url = f"{config.control_plane_url}{url_path}"
                print(f"\033[32m✔ [Web Endpoint Live]\033[0m {method.upper()} \033[1m{full_url}\033[0m")
        except Exception:
            pass
