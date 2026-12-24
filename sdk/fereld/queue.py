import urllib.request
import urllib.error
import json
import time
from typing import Any, Optional
from .config import config

class DistributedQueue:
    def __init__(self, name: str):
        self.name = name

    @classmethod
    def from_name(cls, name: str) -> "DistributedQueue":
        return cls(name=name)

    def _auth_headers(self, extra: Optional[dict] = None) -> dict:
        tok = config.store_token or config.api_key
        h = {"User-Agent": "Fereld-SDK"}
        if tok:
            h["Authorization"] = f"Bearer {tok}"
        if extra:
            h.update(extra)
        return h

    def put(self, item: Any):
        url = f"{config.control_plane_url}/v1/stores/queue/{self.name}/put"
        payload_bytes = json.dumps({"item": item}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=payload_bytes,
            headers=self._auth_headers({"Content-Type": "application/json"}),
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=5):
                pass
        except Exception as e:
            raise RuntimeError(f"Failed to put item in Queue: {str(e)}")

    def get(self, timeout: Optional[float] = None) -> Any:
        url = f"{config.control_plane_url}/v1/stores/queue/{self.name}/pop"
        start = time.time()

        while True:
            try:
                req = urllib.request.Request(
                    url,
                    data=b"{}",
                    headers=self._auth_headers({"Content-Type": "application/json"}),
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=5) as res:
                    data = json.loads(res.read().decode())
                    if not data.get("empty"):
                        return data["item"]
                last_error = None
            except urllib.error.HTTPError as exc:
                if exc.code < 500:
                    raise RuntimeError(f"Queue '{self.name}' get was rejected: HTTP {exc.code}") from exc
                last_error = exc
            except (OSError, ValueError) as exc:
                last_error = exc

            if last_error is not None and timeout is None:
                raise RuntimeError(f"Could not read queue '{self.name}': {last_error}") from last_error

            if timeout is not None and (time.time() - start) >= timeout:
                raise TimeoutError(f"Queue '{self.name}' get timed out after {timeout}s") from last_error

            if timeout is None:
                return None

            time.sleep(0.5)

    def qsize(self) -> int:
        url = f"{config.control_plane_url}/v1/stores/queue/{self.name}/size"
        try:
            req = urllib.request.Request(url, headers=self._auth_headers())
            with urllib.request.urlopen(req, timeout=5) as res:
                data = json.loads(res.read().decode())
                return data.get("size", 0)
        except Exception:
            return 0

    def empty(self) -> bool:
        return self.qsize() == 0

    def __repr__(self) -> str:
        return f"<fereld.Queue name='{self.name}' size={self.qsize()}>"

Queue = DistributedQueue
