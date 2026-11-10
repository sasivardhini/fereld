import functools
import inspect
from typing import Callable, Any, Optional, Union, Dict, List
from .function import RemoteFunction
from .image import Image
from .volume import Volume

def enter():
    """Decorator to mark a method to run once when the remote class instance initializes."""
    def decorator(fn: Callable):
        fn.__openmodal_enter__ = True
        return fn
    return decorator

def method():
    """Decorator to mark a method on a class as remotely callable."""
    def decorator(fn: Callable):
        fn.__openmodal_method__ = True
        return fn
    return decorator

class RemoteClassWrapper:
    def __init__(
        self,
        app: "App",
        user_cls: type,
        image: Union[str, Image] = "python:3.10-slim",
        gpu: Union[bool, str] = False,
        timeout: int = 300,
        keep_warm: int = 0,
        secrets: Optional[List[Any]] = None,
        volumes: Optional[Dict[str, Volume]] = None
    ):
        self.app = app
        self.user_cls = user_cls
        self.image = image
        self.gpu = gpu
        self.timeout = timeout
        self.keep_warm = keep_warm
        self.secrets = secrets or []
        self.volumes = volumes or {}

    def __call__(self, *init_args, **init_kwargs):
        return RemoteClassInstance(self, init_args, init_kwargs)

class RemoteClassInstance:
    def __init__(self, wrapper: RemoteClassWrapper, init_args, init_kwargs):
        self.wrapper = wrapper
        self.init_args = init_args
        self.init_kwargs = init_kwargs

    def __getattr__(self, name: str):
        # Dynamically build a RemoteFunction that instantiates the class,
        # executes all @enter() methods, and then calls the target method
        user_cls = self.wrapper.user_cls
        init_args = self.init_args
        init_kwargs = self.init_kwargs

        def runner_fn(*call_args, **call_kwargs):
            instance = user_cls(*init_args, **init_kwargs)
            
            # Execute all methods decorated with @enter()
            for attr_name in dir(instance):
                attr = getattr(instance, attr_name)
                if callable(attr) and getattr(attr, "__openmodal_enter__", False):
                    print(f"🔥 [OpenModal @enter] Initializing lifecycle: {attr_name}()")
                    attr()

            # Execute target method
            target_method = getattr(instance, name)
            return target_method(*call_args, **call_kwargs)

        runner_fn.__name__ = f"{user_cls.__name__}_{name}"

        remote_fn = RemoteFunction(
            app=self.wrapper.app,
            fn=runner_fn,
            image=self.wrapper.image,
            gpu=self.wrapper.gpu,
            timeout=self.wrapper.timeout,
            keep_warm=self.wrapper.keep_warm,
            secrets=self.wrapper.secrets,
            volumes=self.wrapper.volumes,
            name=f"{user_cls.__name__}.{name}"
        )
        return remote_fn

