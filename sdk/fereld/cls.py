from typing import Callable, Any, Optional, Union, Dict, List, TYPE_CHECKING
from .function import RemoteFunction
from .image import DEFAULT_IMAGE, Image
from .volume import Volume
from .mount import Mount
from .retries import Retries

if TYPE_CHECKING:
    from .app import App

def enter():
    """Decorator to mark a method to run once when the remote class instance initializes."""
    def decorator(fn: Callable):
        fn.__fereld_enter__ = True
        return fn
    return decorator

def exit():
    """Decorator to mark a method to run when the remote class instance tears down / finishes."""
    def decorator(fn: Callable):
        fn.__fereld_exit__ = True
        return fn
    return decorator

def method():
    """Decorator to mark a method on a class as remotely callable."""
    def decorator(fn: Callable):
        fn.__fereld_method__ = True
        return fn
    return decorator

class RemoteClassWrapper:
    def __init__(
        self,
        app: "App",
        user_cls: type,
        image: Union[str, Image] = DEFAULT_IMAGE,
        gpu: Union[bool, str] = False,
        cpu: Optional[float] = None,
        memory: Optional[Union[int, str]] = None,
        retries: Union[int, Retries] = 0,
        retry_backoff: float = 2.0,
        concurrency_limit: Optional[int] = None,
        timeout: int = 300,
        keep_warm: int = 0,
        secrets: Optional[List[Any]] = None,
        volumes: Optional[Dict[str, Volume]] = None,
        mounts: Optional[List[Mount]] = None
    ):
        self.app = app
        self.user_cls = user_cls
        self.image = image
        self.gpu = gpu
        self.cpu = cpu
        self.memory = memory
        self.retries = retries
        self.retry_backoff = retry_backoff
        self.concurrency_limit = concurrency_limit
        self.timeout = timeout
        self.keep_warm = keep_warm
        self.secrets = secrets or []
        self.volumes = volumes or {}
        self.mounts = mounts or []

    def __call__(self, *init_args, **init_kwargs):
        return RemoteClassInstance(self, init_args, init_kwargs)

class RemoteClassInstance:
    def __init__(self, wrapper: RemoteClassWrapper, init_args, init_kwargs):
        self.wrapper = wrapper
        self.init_args = init_args
        self.init_kwargs = init_kwargs

    def __getattr__(self, name: str):
        if name.startswith("_") or not hasattr(self.wrapper.user_cls, name):
            raise AttributeError(f"{self.wrapper.user_cls.__name__!r} has no attribute {name!r}")

        # Dynamically build a RemoteFunction that instantiates the class,
        # executes all @enter() methods, calls the target method, and runs @exit() hooks
        user_cls = self.wrapper.user_cls
        init_args = self.init_args
        init_kwargs = self.init_kwargs

        def runner_fn(*call_args, **call_kwargs):
            instance = user_cls(*init_args, **init_kwargs)
            try:
                # Execute all methods decorated with @enter()
                for attr_name in dir(instance):
                    attr = getattr(instance, attr_name)
                    if callable(attr) and (getattr(attr, "__fereld_enter__", False) or getattr(attr, "__openmodal_enter__", False)):
                        print(f"[Fereld @enter] Initializing lifecycle: {attr_name}()")
                        attr()

                # Execute target method
                target_method = getattr(instance, name)
                return target_method(*call_args, **call_kwargs)
            finally:
                # Execute all methods decorated with @exit()
                for attr_name in dir(instance):
                    attr = getattr(instance, attr_name)
                    if callable(attr) and (getattr(attr, "__fereld_exit__", False)):
                        print(f"[Fereld @exit] Running teardown lifecycle: {attr_name}()")
                        try:
                            attr()
                        except Exception as e:
                            print(f"Error in @exit lifecycle hook: {e}")

        runner_fn.__name__ = f"{user_cls.__name__}_{name}"

        remote_fn = RemoteFunction(
            app=self.wrapper.app,
            fn=runner_fn,
            image=self.wrapper.image,
            gpu=self.wrapper.gpu,
            cpu=self.wrapper.cpu,
            memory=self.wrapper.memory,
            retries=self.wrapper.retries,
            retry_backoff=self.wrapper.retry_backoff,
            concurrency_limit=self.wrapper.concurrency_limit,
            timeout=self.wrapper.timeout,
            keep_warm=self.wrapper.keep_warm,
            secrets=self.wrapper.secrets,
            volumes=self.wrapper.volumes,
            mounts=self.wrapper.mounts,
            name=f"{user_cls.__name__}.{name}"
        )
        return remote_fn
