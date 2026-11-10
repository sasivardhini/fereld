import os
from pathlib import Path
from typing import Optional

DEFAULT_CONTROL_PLANE_URL = "http://localhost:8080"

class Config:
    def __init__(self):
        self.control_plane_url = os.getenv("OPENMODAL_CONTROL_PLANE_URL", DEFAULT_CONTROL_PLANE_URL).rstrip("/")
        self.api_key = os.getenv("OPENMODAL_API_KEY", "dev-secret-key")
        self.load_from_disk()

    def load_from_disk(self):
        config_file = Path.home() / ".openmodal" / "config.json"
        if config_file.exists():
            try:
                import json
                data = json.loads(config_file.read_text())
                self.control_plane_url = data.get("control_plane_url", self.control_plane_url)
                self.api_key = data.get("api_key", self.api_key)
            except Exception:
                pass

    @property
    def ws_url(self) -> str:
        if self.control_plane_url.startswith("https://"):
            return "wss://" + self.control_plane_url[len("https://"):]
        elif self.control_plane_url.startswith("http://"):
            return "ws://" + self.control_plane_url[len("http://"):]
        return f"ws://{self.control_plane_url}"

config = Config()

