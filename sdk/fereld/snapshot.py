"""Trusted local Python object snapshots, not process or GPU checkpoints."""

import hashlib
import hmac
import os
import tempfile
import time
import cloudpickle
from typing import Any, Dict, List

SNAPSHOT_DIR = os.getenv("FERELD_SNAPSHOT_DIR", "/tmp/fereld_snapshots")
_MAGIC = b"FERELD-SNAPSHOT-V1\n"
_DIGEST_BYTES = 32


def _digest(stream):
    digest = hashlib.sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(chunk)
    return digest.digest()


class Snapshot:
    """Serialize trusted Python objects to local storage with corruption detection.

    Only restore snapshots from trusted sources: pickle can execute code.
    This does not capture a running process, GPU memory, or cross-host state.
    """

    @staticmethod
    def _validate_snapshot_id(snapshot_id: str) -> str:
        clean = os.path.basename(snapshot_id.strip())
        if not clean or clean == "." or ".." in snapshot_id or "/" in snapshot_id or "\\" in snapshot_id:
            raise ValueError(f"Invalid snapshot_id: '{snapshot_id}'")
        return clean

    @staticmethod
    def create(snapshot_id: str, state_dict: Any) -> str:
        clean_id = Snapshot._validate_snapshot_id(snapshot_id)
        os.makedirs(SNAPSHOT_DIR, exist_ok=True)
        path = os.path.join(SNAPSHOT_DIR, f"{clean_id}.snap")
        staged = None
        try:
            with tempfile.NamedTemporaryFile(dir=SNAPSHOT_DIR, mode="w+b", delete=False) as stream:
                staged = stream.name
                stream.write(_MAGIC)
                stream.write(b"\0" * _DIGEST_BYTES)
                offset = stream.tell()
                cloudpickle.dump({"snapshot_id": clean_id, "created_at": time.time(), "state": state_dict}, stream)
                stream.seek(offset)
                checksum = _digest(stream)
                stream.seek(len(_MAGIC))
                stream.write(checksum)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, path)
            return path
        finally:
            if staged and os.path.exists(staged):
                os.unlink(staged)

    @staticmethod
    def restore(snapshot_id: str) -> Any:
        clean_id = Snapshot._validate_snapshot_id(snapshot_id)
        path = os.path.join(SNAPSHOT_DIR, f"{clean_id}.snap")
        with open(path, "rb") as stream:
            header = stream.read(len(_MAGIC))
            if header == _MAGIC:
                expected = stream.read(_DIGEST_BYTES)
                offset = stream.tell()
                if not hmac.compare_digest(expected, _digest(stream)):
                    raise ValueError("Snapshot checksum mismatch")
                stream.seek(offset)
            elif header.startswith(b"FERELD-SNAPSHOT"):
                raise ValueError("Unknown or damaged snapshot format")
            else:
                # Older snapshots used a plain pickle. Trusted legacy reads
                # remain compatible, but have no integrity checksum.
                stream.seek(0)
            data = cloudpickle.load(stream)
            if data.get("snapshot_id") != clean_id:
                raise ValueError("Snapshot identity mismatch")
            return data["state"]

    @staticmethod
    def exists(snapshot_id: str) -> bool:
        clean_id = Snapshot._validate_snapshot_id(snapshot_id)
        return os.path.isfile(os.path.join(SNAPSHOT_DIR, f"{clean_id}.snap"))

    @staticmethod
    def list() -> List[Dict[str, Any]]:
        if not os.path.isdir(SNAPSHOT_DIR):
            return []
        result = []
        for name in sorted(os.listdir(SNAPSHOT_DIR)):
            path = os.path.join(SNAPSHOT_DIR, name)
            if name.endswith(".snap") and os.path.isfile(path):
                result.append({"snapshot_id": name[:-5], "size_bytes": os.path.getsize(path),
                               "created_at": os.path.getmtime(path)})
        return result
