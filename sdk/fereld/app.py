import cloudpickle
import base64
import json
import sys
import urllib.request
import urllib.error
from typing import Callable, Optional, Union, Dict, List
from .function import RemoteFunction
from .image import Image
from .volume import Volume
from .secret import Secret
from .mount import Mount
from .retries import Retries
from .cron import Cron, Period
from .cls import RemoteClassWrapper
from .config import config


def _warn_unregistered(what: str, exc: Exception) -> None:
    """Importing an app must work without a control plane, so a failed registration warns and never raises."""
    if isinstance(exc, urllib.error.HTTPError):
        reason = f"HTTP {exc.code}"
    else:
        reason = str(getattr(exc, "reason", None) or exc)
    print(f"[Fereld] {what} was not registered with {config.control_plane_url}: {reason}", file=sys.stderr)


class App:
    def __init__(self, name: str = "default-app"):
        self.name = name
        self.registered_functions: Dict[str, RemoteFunction] = {}
        self.registered_endpoints: Dict[str, dict] = {}
        self.registered_crons: Dict[str, dict] = {}
        self._local_entrypoint_fn: Optional[Callable] = None

    def local_entrypoint(self) -> Callable[[Callable], Callable]:
        """
        Decorator to designate the local entrypoint function executed by `fereld run script.py`.
        """
        def decorator(fn: Callable) -> Callable:
            self._local_entrypoint_fn = fn
            return fn
        return decorator

    def function(
        self,
        image: Union[str, Image] = "python:3.10-slim",
        gpu: Union[bool, str] = False,
        cpu: Optional[float] = None,
        memory: Optional[Union[int, str]] = None,
        retries: Union[int, Retries] = 0,
        retry_backoff: float = 2.0,
        concurrency_limit: Optional[int] = None,
        timeout: int = 300,
        keep_warm: int = 0,
        ports: Optional[List[int]] = None,
        secrets: Optional[List[Secret]] = None,
        volumes: Optional[Dict[str, Volume]] = None,
        mounts: Optional[List[Mount]] = None,
        schedule: Optional[Union[Cron, Period]] = None,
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
    ) -> Callable[[Callable], RemoteFunction]:
        """
        Decorator that marks a Python function for remote serverless execution.
        Optionally supports scheduled background execution via schedule=fereld.Cron(...) or Period(...),
        dynamic micro-batching via batched=True, distributed multi-worker training via workers=N or distributed=True,
        microvm isolation via sandbox="microvm", regional federation via region="us-east",
        container keep-warm via keep_warm=300 (seconds), retries, concurrency limits, port forwarding, and secrets.
        """
        def decorator(fn: Callable) -> RemoteFunction:
            is_asgi = getattr(fn, "__fereld_asgi__", False)
            fn_port = getattr(fn, "__fereld_port__", None)
            all_ports = list(ports) if ports else []
            if fn_port and fn_port not in all_ports:
                all_ports.append(fn_port)

            remote_fn = RemoteFunction(
                app=self,
                fn=fn,
                image=image,
                gpu=gpu,
                cpu=cpu,
                memory=memory,
                retries=retries,
                retry_backoff=retry_backoff,
                concurrency_limit=concurrency_limit,
                timeout=timeout,
                keep_warm=keep_warm,
                ports=all_ports,
                secrets=secrets,
                volumes=volumes,
                mounts=mounts,
                is_web_endpoint=is_asgi,
                is_asgi=is_asgi,
                batched=batched,
                max_batch_size=max_batch_size,
                wait_ms=wait_ms,
                workers=workers,
                distributed=distributed,
                world_size=world_size,
                region=region,
                sandbox=sandbox,
                snapshot=snapshot,
                name=name
            )

            self.registered_functions[remote_fn.name] = remote_fn

            # If decorated with @fereld.asgi_app(), register as ASGI web app
            if is_asgi:
                self._register_web_endpoint(remote_fn, method="*", auth=False, is_asgi=True)

            # If scheduled, register with control plane
            if schedule:
                self._register_cron_job(remote_fn, schedule)

            return remote_fn
        return decorator

    def cls(
        self,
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
        mounts: Optional[List[Mount]] = None
    ) -> Callable[[type], RemoteClassWrapper]:
        """
        Decorator that wraps a Python class for remote stateful execution with @fereld.enter() and @fereld.exit() lifecycle.
        """
        def decorator(user_cls: type) -> RemoteClassWrapper:
            wrapper = RemoteClassWrapper(
                app=self,
                user_cls=user_cls,
                image=image,
                gpu=gpu,
                cpu=cpu,
                memory=memory,
                retries=retries,
                retry_backoff=retry_backoff,
                concurrency_limit=concurrency_limit,
                timeout=timeout,
                keep_warm=keep_warm,
                secrets=secrets,
                volumes=volumes,
                mounts=mounts
            )
            return wrapper
        return decorator

    def web_endpoint(
        self,
        method: str = "POST",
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
        auth: bool = False,
        stream: bool = False,
        name: Optional[str] = None
    ) -> Callable[[Callable], RemoteFunction]:
        """
        Decorator that exposes a Python function as a public HTTPS web endpoint with scale-to-zero.
        If auth=True, requires 'Authorization: Bearer <token>' header on incoming requests.
        If stream=True, yields real-time Server-Sent Events (SSE) token chunks over HTTP.
        """
        def decorator(fn: Callable) -> RemoteFunction:
            remote_fn = RemoteFunction(
                app=self,
                fn=fn,
                image=image,
                gpu=gpu,
                cpu=cpu,
                memory=memory,
                retries=retries,
                retry_backoff=retry_backoff,
                concurrency_limit=concurrency_limit,
                timeout=timeout,
                keep_warm=keep_warm,
                secrets=secrets,
                volumes=volumes,
                mounts=mounts,
                is_web_endpoint=True,
                is_asgi=False,
                name=name
            )
            self.registered_functions[remote_fn.name] = remote_fn
            self._register_web_endpoint(remote_fn, method, auth=auth, is_asgi=False, stream=stream)
            return remote_fn
        return decorator

    def asgi_app(
        self,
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
        auth: bool = False,
        name: Optional[str] = None
    ) -> Callable[[Callable], RemoteFunction]:
        """
        Decorator that mounts and exposes a full FastAPI, Starlette, or Quart ASGI web application
        as a serverless web app on Fereld with automatic multi-path routing and scale-to-zero.
        """
        def decorator(fn: Callable) -> RemoteFunction:
            fn.__fereld_asgi__ = True
            remote_fn = RemoteFunction(
                app=self,
                fn=fn,
                image=image,
                gpu=gpu,
                cpu=cpu,
                memory=memory,
                retries=retries,
                retry_backoff=retry_backoff,
                concurrency_limit=concurrency_limit,
                timeout=timeout,
                keep_warm=keep_warm,
                secrets=secrets,
                volumes=volumes,
                mounts=mounts,
                is_web_endpoint=True,
                is_asgi=True,
                name=name
            )
            self.registered_functions[remote_fn.name] = remote_fn
            self._register_web_endpoint(remote_fn, method="*", auth=auth, is_asgi=True)
            return remote_fn
        return decorator

    def workflow(self, name: Optional[str] = None):
        """
        Decorator that defines a multi-step DAG workflow pipeline.
        Steps created with fn.step(...) are orchestrated topologically with automatic
        dependency resolution and step-level retries.
        """
        from .workflow import WorkflowFunction
        def decorator(fn: Callable):
            return WorkflowFunction(self, fn, name=name)
        return decorator

    def llm(
        self,
        model: str,
        engine: str = "vllm",
        gpu: Union[bool, str] = False,
        context_length: int = 8192,
        max_tokens: int = 512,
        temperature: float = 0.7,
        image: Union[str, Image] = "python:3.10-slim",
        name: Optional[str] = None
    ) -> Callable[[Callable], RemoteFunction]:
        """
        Decorator that defines a high-throughput vLLM / continuous batching serving model.
        Automatically registers the model with Fereld's OpenAI-compatible gateway (/v1/chat/completions).
        """
        def decorator(fn: Callable) -> RemoteFunction:
            remote_fn = self.function(
                image=image,
                gpu=gpu,
                timeout=600,
                keep_warm=300,
                name=name or fn.__name__
            )(fn)
            self._register_llm(model, remote_fn, engine=engine, context_length=context_length)
            return remote_fn
        return decorator

    def _register_llm(self, model_id: str, remote_fn: RemoteFunction, engine: str = "vllm", context_length: int = 8192):
        llm_url = f"{config.control_plane_url}/v1/llm/register"
        payload_bytes = cloudpickle.dumps({
            "func": remote_fn.fn,
            "args": (),
            "kwargs": {},
            "name": remote_fn.name,
        })
        payload_b64 = base64.b64encode(payload_bytes).decode("utf-8")
        image_name = remote_fn.image if isinstance(remote_fn.image, str) else remote_fn.image.tag
        image_recipe = remote_fn.image.to_dict() if isinstance(remote_fn.image, Image) else None
        body = json.dumps({
            "model_id": model_id,
            "app_name": self.name,
            "function_name": remote_fn.name,
            "engine": engine,
            "context_length": context_length,
            "payload_b64": payload_b64,
            "image": image_name,
            "image_recipe": image_recipe,
            "gpu": remote_fn.gpu,
            "keep_warm": remote_fn.keep_warm,
            "timeout": remote_fn.timeout,
        }).encode("utf-8")
        try:
            req = urllib.request.Request(
                llm_url,
                data=body,
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Fereld-SDK"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=5):
                print(f"\033[32m[LLM Engine Registered]\033[0m \033[1m{model_id}\033[0m ({engine.upper()}) -> OpenAI Gateway Live")
        except Exception as exc:
            _warn_unregistered(f"LLM engine {model_id}", exc)

    def lora(
        self,
        base_model: str,
        adapter_name: str,
        path: str = "",
        config: Optional[dict] = None
    ) -> Callable[[Callable], RemoteFunction]:
        """
        Decorator that registers a dynamic LoRA adapter on top of a cached base foundation model.
        Allows instant per-request multi-tenant LoRA adapter switching without reloading base weights.
        """
        def decorator(fn: Callable) -> RemoteFunction:
            remote_fn = self.function(name=fn.__name__)(fn)
            self._register_lora(base_model, adapter_name, path=path, adapter_config=config or {}, remote_fn=remote_fn)
            return remote_fn
        return decorator

    def _register_lora(self, base_model: str, adapter_name: str, path: str = "", adapter_config: dict = None, remote_fn: Optional[RemoteFunction] = None):
        lora_url = f"{config.control_plane_url}/v1/lora/register"
        payload_b64 = ""
        if remote_fn is not None:
            payload_b64 = base64.b64encode(cloudpickle.dumps({
                "func": remote_fn.fn,
                "args": (),
                "kwargs": {},
                "name": remote_fn.name,
            })).decode("utf-8")
        body = json.dumps({
            "adapter_id": adapter_name,
            "base_model": base_model,
            "app_name": self.name,
            "adapter_path": path,
            "config_json": json.dumps(adapter_config or {}),
            "payload_b64": payload_b64,
        }).encode("utf-8")
        try:
            req = urllib.request.Request(
                lora_url,
                data=body,
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Fereld-SDK"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=5):
                print(f"\033[32m[LoRA Adapter Registered]\033[0m \033[1m{adapter_name}\033[0m -> Base: \033[36m{base_model}\033[0m")
        except Exception:
            pass

    def _register_cron_job(self, remote_fn: RemoteFunction, schedule: Union[Cron, Period]):
        cron_url = f"{config.control_plane_url}/v1/cron/register"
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
            "schedule_type": schedule.type,
            "schedule_expr": schedule.expr if hasattr(schedule, "expr") else str(schedule.seconds),
            "image": image_name,
            "image_recipe": image_recipe,
            "volumes": volumes_dict,
            "gpu": remote_fn.gpu,
            "timeout": remote_fn.timeout,
            "payload_b64": payload_b64
        }
        self.registered_crons[remote_fn.name] = body
        try:
            req = urllib.request.Request(
                cron_url,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Fereld-SDK"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=5):
                sched_desc = f"every {schedule.seconds}s" if schedule.type == "PERIOD" else f"cron({schedule.expr})"
                print(f"\033[32m[Cron Scheduled]\033[0m {self.name}/{remote_fn.name}() -> \033[1m{sched_desc}\033[0m")
        except Exception as exc:
            _warn_unregistered(f"Schedule for {self.name}/{remote_fn.name}", exc)

    def _register_web_endpoint(self, remote_fn: RemoteFunction, method: str, auth: bool = False, is_asgi: bool = False, stream: bool = False):
        endpoint_url = f"{config.control_plane_url}/v1/web/register"
        payload_bytes = cloudpickle.dumps({
            "func": remote_fn.fn,
            "args": (),
            "kwargs": {},
            "name": remote_fn.name,
            "is_asgi": is_asgi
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
            "keep_warm": remote_fn.keep_warm,
            "auth": auth,
            "is_asgi": is_asgi,
            "stream": stream,
            "secrets": [s.to_dict() for s in (remote_fn.secrets or [])],
            "payload_b64": payload_b64
        }
        self.registered_endpoints[remote_fn.name] = body
        try:
            req = urllib.request.Request(
                endpoint_url,
                data=json.dumps(body).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/json",
                    "User-Agent": "Fereld-SDK"
                },
                method="POST"
            )
            with urllib.request.urlopen(req, timeout=5) as response:
                body["endpoint_url"] = json.load(response)["endpoint_url"]
                full_url = f"{config.control_plane_url}{body['endpoint_url']}"
                tag = "ASGI Web App Live" if is_asgi else f"Web Endpoint Live: {method.upper()}"
                print(f"\033[32m[{tag}]\033[0m \033[1m{full_url}\033[0m")
        except Exception as exc:
            _warn_unregistered(f"Web endpoint {self.name}/{remote_fn.name}", exc)
