import os
import time
import cloudpickle
from typing import Any, Dict, Optional, List

SNAPSHOT_DIR = os.getenv("OPENMODAL_SNAPSHOT_DIR", "/tmp/openmodal_snapshots")

class Snapshot:
    """
    OpenModal Memory State Snapshotting Engine.
    Provides sub-millisecond cold start acceleration by checkpointing initialized
    process state, neural network weights, or model pipelines to high-speed disk memory dumps.
    """
    @staticmethod
    def _validate_snapshot_id(snapshot_id: str) -> str:
        clean = os.path.basename(snapshot_id.strip())
        if not clean or ".." in snapshot_id or "/" in snapshot_id or "\\" in snapshot_id:
            raise ValueError(f"Invalid snapshot_id: '{snapshot_id}'")
        return clean

    @staticmethod
    def create(snapshot_id: str, state_dict: Any) -> str:
        clean_id = Snapshot._validate_snapshot_id(snapshot_id)
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        path = os.path.join(SNAPSHOT_DIR, f"{clean_id}.snap")
        with open(path, "wb") as f:
            cloudpickle.dump({
                "snapshot_id": clean_id,
                "created_at": time.time(),
                "state": state_dict
            }, f)
        return path

    @staticmethod
    def restore(snapshot_id: str) -> Any:
        clean_id = Snapshot._validate_snapshot_id(snapshot_id)
        path = os.path.join(SNAPSHOT_DIR, f"{clean_id}.snap")
        if not os.path.exists(path):
            raise FileNotFoundError(f"Snapshot '{clean_id}' not found at {path}")
        with open(path, "rb") as f:
            data = cloudpickle.load(f)
        return data["state"]

    @staticmethod
    def exists(snapshot_id: str) -> bool:
        clean_id = Snapshot._validate_snapshot_id(snapshot_id)
        path = os.path.join(SNAPSHOT_DIR, f"{clean_id}.snap")
        return os.path.exists(path)

    @staticmethod
    def list() -> List[Dict[str, Any]]:
        if not os.path.exists(SNAPSHOT_DIR):
            return []
        res = []
        for fn in os.listdir(SNAPSHOT_DIR):
            if fn.endswith(".snap"):
                p = os.path.join(SNAPSHOT_DIR, fn)
                res.append({
                    "snapshot_id": fn[:-5],
                    "size_bytes": os.path.getsize(p),
                    "created_at": os.path.getmtime(p)
                })
        return res
