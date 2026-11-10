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

    def put(self, item: Any):
        url = f"{config.control_plane_url}/v1/stores/queue/{self.name}/put"
        payload_bytes = json.dumps({"item": item}).encode("utf-8")
        req = urllib.request.Request(url, data=payload_bytes, headers={
            "Content-Type": "application/json",
            "User-Agent": "OpenModal-SDK"
        }, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                pass
        except Exception as e:
            raise RuntimeError(f"Failed to put item in Queue: {str(e)}")

    def get(self, timeout: Optional[float] = None) -> Any:
        url = f"{config.control_plane_url}/v1/stores/queue/{self.name}/pop"
        start = time.time()
        
        while True:
            try:
                req = urllib.request.Request(url, data=b"{}", headers={
                    "Content-Type": "application/json",
                    "User-Agent": "OpenModal-SDK"
                }, method="POST")
                with urllib.request.urlopen(req, timeout=5) as res:
                    data = json.loads(res.read().decode())
                    if not data.get("empty"):
                        return data["item"]
            except Exception:
                pass

            if timeout is not None and (time.time() - start) >= timeout:
                raise TimeoutError(f"Queue '{self.name}' get timed out after {timeout}s")

            if timeout is None:
                return None

            time.sleep(0.5)

    def qsize(self) -> int:
        url = f"{config.control_plane_url}/v1/stores/queue/{self.name}/size"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "OpenModal-SDK"})
            with urllib.request.urlopen(req, timeout=5) as res:
                data = json.loads(res.read().decode())
                return data.get("size", 0)
        except Exception:
            return 0

    def empty(self) -> bool:
        return self.qsize() == 0

    def __repr__(self) -> str:
        return f"<openmodal.Queue name='{self.name}' size={self.qsize()}>"

Queue = DistributedQueue
