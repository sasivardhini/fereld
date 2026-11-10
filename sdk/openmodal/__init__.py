"""
OpenModal - Open-source serverless Python compute platform.
"""

from .app import App
from .function import RemoteFunction
from .image import Image
from .volume import Volume
from .config import config

__version__ = "0.2.0"
__all__ = ["App", "RemoteFunction", "Image", "Volume", "config"]
