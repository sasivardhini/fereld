import urllib.request
import urllib.error
import json
from typing import Any, Dict, Optional
from .config import config

class DistributedDict:
    def __init__(self, name: str):
        self.name = name

    @classmethod
    def from_name(cls, name: str) -> "DistributedDict":
        return cls(name=name)

    def __getitem__(self, key: str) -> Any:
        url = f"{config.control_plane_url}/v1/stores/dict/{self.name}/{key}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "OpenModal-SDK"})
            with urllib.request.urlopen(req, timeout=5) as res:
                data = json.loads(res.read().decode())
                return data["value"]
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise KeyError(f"Key '{key}' not found in Dict '{self.name}'")
            raise RuntimeError(f"Dict error: {e.read().decode()}")

    def __setitem__(self, key: str, value: Any):
        url = f"{config.control_plane_url}/v1/stores/dict/{self.name}/{key}"
        payload_bytes = json.dumps({"value": value}).encode("utf-8")
        req = urllib.request.Request(url, data=payload_bytes, headers={
            "Content-Type": "application/json",
            "User-Agent": "OpenModal-SDK"
        }, method="PUT")
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                pass
        except Exception as e:
            raise RuntimeError(f"Failed to set key in Dict: {str(e)}")

    def __delitem__(self, key: str):
        url = f"{config.control_plane_url}/v1/stores/dict/{self.name}/{key}"
        req = urllib.request.Request(url, headers={"User-Agent": "OpenModal-SDK"}, method="DELETE")
        try:
            with urllib.request.urlopen(req, timeout=5) as res:
                pass
        except urllib.error.HTTPError as e:
            if e.code == 404:
                raise KeyError(key)

    def get(self, key: str, default: Any = None) -> Any:
        try:
            return self[key]
        except KeyError:
            return default

    def to_dict(self) -> Dict[str, Any]:
        url = f"{config.control_plane_url}/v1/stores/dict/{self.name}"
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "OpenModal-SDK"})
            with urllib.request.urlopen(req, timeout=5) as res:
                data = json.loads(res.read().decode())
                return data.get("items", {})
        except Exception:
            return {}

    def keys(self):
        return self.to_dict().keys()

    def values(self):
        return self.to_dict().values()

    def items(self):
        return self.to_dict().items()

    def __repr__(self) -> str:
        return f"<openmodal.Dict name='{self.name}' items={self.to_dict()}>"

Dict = DistributedDict
