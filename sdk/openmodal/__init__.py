"""
OpenModal - Open-source serverless Python compute platform.
"""

from .app import App
from .function import RemoteFunction
from .config import config

__version__ = "0.1.0"
__all__ = ["App", "RemoteFunction", "config"]
