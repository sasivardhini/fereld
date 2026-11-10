"""
OpenModal - Open-source serverless Python compute platform.
"""

from .app import App
from .function import RemoteFunction
from .image import Image
from .volume import Volume
from .secret import Secret
from .dict import Dict
from .queue import Queue
from .cron import Cron, Period
from .cls import enter, method
from .config import config

__version__ = "0.4.0"
__all__ = [
    "App",
    "RemoteFunction",
    "Image",
    "Volume",
    "Secret",
    "Dict",
    "Queue",
    "Cron",
    "Period",
    "enter",
    "method",
    "config",
]
