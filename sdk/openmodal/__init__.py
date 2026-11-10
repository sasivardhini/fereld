"""
OpenModal - Open-source serverless Python compute platform.
"""

from .app import App
from .function import RemoteFunction, FunctionCall
from .image import Image
from .volume import Volume
from .secret import Secret
from .mount import Mount
from .retries import Retries
from .dict import Dict
from .queue import Queue
from .cron import Cron, Period
from .cls import enter, exit, method
from .config import config

__version__ = "0.5.0"
__all__ = [
    "App",
    "RemoteFunction",
    "FunctionCall",
    "Image",
    "Volume",
    "Secret",
    "Mount",
    "Retries",
    "Dict",
    "Queue",
    "Cron",
    "Period",
    "enter",
    "exit",
    "method",
    "config",
]
