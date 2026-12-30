import json
import logging
import os
from pathlib import Path
from urllib.parse import urlparse


log = logging.getLogger("fereld.config")

DEFAULT_CONTROL_PLANE_URL = "http://localhost:8080"
_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_LEGACY_PLACEHOLDERS = {"dev-secret-key", "cluster-secret-token"}


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urlparse(url).hostname or "").strip().lower()
        return host in _LOOPBACK_HOSTS
    except Exception:
        return False


class Config:
    def __init__(self):
        self.reload()

    def reload(self):
        self.control_plane_url = os.getenv("FERELD_CONTROL_PLANE_URL", DEFAULT_CONTROL_PLANE_URL).rstrip("/")
        self.api_key = os.getenv("FERELD_API_KEY", "").strip()
        self.store_token = os.getenv("FERELD_STORE_TOKEN", "").strip()
        self.load_from_disk()
        if not self.api_key and not self.store_token and _is_loopback_url(self.control_plane_url):
            self._load_local_dev_secret()

    def load_from_disk(self):
        config_file = Path.home() / ".fereld" / "config.json"
        if config_file.exists():
            try:
                data = json.loads(config_file.read_text())
                if not os.getenv("FERELD_CONTROL_PLANE_URL") and data.get("control_plane_url"):
                    self.control_plane_url = str(data["control_plane_url"]).rstrip("/")
                if not os.getenv("FERELD_API_KEY") and data.get("api_key"):
                    disk_key = str(data["api_key"]).strip()
                    if disk_key not in _LEGACY_PLACEHOLDERS:
                        self.api_key = disk_key
            except (OSError, ValueError, AttributeError) as exc:
                log.warning("Ignoring unreadable %s: %s", config_file, exc)
        if self.control_plane_url == DEFAULT_CONTROL_PLANE_URL and not os.getenv("FERELD_CONTROL_PLANE_URL"):
            # `fereld setup` records its address here, so a custom FERELD_PORT works in every later command.
            home = Path(os.getenv("FERELD_HOME", Path.home() / ".fereld" / "local")).expanduser()
            try:
                url = (home / "url").read_text().strip()
            except OSError:
                return
            if _is_loopback_url(url):
                self.control_plane_url = url

    def _load_local_dev_secret(self):
        dev_file = Path.home() / ".fereld" / "dev-secrets.json"
        if dev_file.exists():
            try:
                data = json.loads(dev_file.read_text())
                if data.get("api_key"):
                    self.api_key = str(data["api_key"]).strip()
            except (OSError, ValueError, AttributeError) as exc:
                log.warning("Ignoring unreadable %s: %s", dev_file, exc)

    @property
    def ws_url(self) -> str:
        if self.control_plane_url.startswith("https://"):
            return "wss://" + self.control_plane_url[len("https://"):]
        elif self.control_plane_url.startswith("http://"):
            return "ws://" + self.control_plane_url[len("http://"):]
        return f"ws://{self.control_plane_url}"


config = Config()

