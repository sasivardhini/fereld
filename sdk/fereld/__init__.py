"""
Fereld - Open-source serverless Python compute platform.
"""

from typing import Callable, Optional, Union
from ._compat import apply_legacy_env

apply_legacy_env()
from .app import App
from .function import RemoteFunction, FunctionCall, gather
from .image import Image
from .volume import Volume
from .secret import Secret
from .mount import Mount
from .retries import Retries
from .dict import Dict
from .queue import Queue
from .cron import Cron, Period
from .cls import enter, exit, method
from .workflow import Workflow, StepNode, WorkflowFunction
from .object_store import ObjectRef, put, get, free
from .artifact import Artifact
from .snapshot import Snapshot
from .config import config
from .sandbox import Sandbox

def asgi_app(label_or_fn: Optional[Union[Callable, str]] = None):
    """
    Decorator to designate a function as returning an ASGI app (FastAPI, Starlette, etc.)
    Usage:
        @app.function(...)
        @fereld.asgi_app()
        def my_app():
            return fastapi_app
    """
    def decorator(fn: Callable):
        fn.__fereld_asgi__ = True
        return fn

    if callable(label_or_fn):
        fn = label_or_fn
        fn.__fereld_asgi__ = True
        return fn
    return decorator

def forward(port: int):
    """
    Decorator to expose/forward a container port to localhost.
    Usage:
        @app.function()
        @fereld.forward(8000)
        def run_server():
            ...
    """
    def decorator(fn: Callable):
        fn.__fereld_port__ = port
        return fn
    return decorator

__version__ = "1.7.0"
__all__ = [
    "App",
    "RemoteFunction",
    "FunctionCall",
    "gather",
    "asgi_app",
    "forward",
    "Image",
    "Volume",
    "Secret",
    "Mount",
    "Retries",
    "Dict",
    "Queue",
    "Cron",
    "Period",
    "Workflow",
    "StepNode",
    "WorkflowFunction",
    "ObjectRef",
    "put",
    "get",
    "free",
    "Artifact",
    "Snapshot",
    "Sandbox",
    "enter",
    "exit",
    "method",
    "config",
]
