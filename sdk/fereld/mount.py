import base64
import io
import os
from pathlib import PurePosixPath
import tarfile
from typing import Callable, Optional, Dict, Any


def _validate_remote_path(remote_path: str) -> str:
    if not isinstance(remote_path, str) or not remote_path.strip() or "\0" in remote_path:
        raise ValueError("Mount remote_path must be a non-empty string")
    if ".." in PurePosixPath(remote_path).parts:
        raise ValueError(f"Mount remote_path cannot contain '..': {remote_path!r}")
    return remote_path

class Mount:
    """
    Mounts local files or directories into remote container workspaces without
    rebuilding container images.
    """
    def __init__(self, remote_path: str, tar_b64: str, file_count: int = 1):
        self.remote_path = remote_path
        self.tar_b64 = tar_b64
        self.file_count = file_count

    @classmethod
    def from_local_dir(
        cls,
        local_path: str,
        remote_path: str,
        condition: Optional[Callable[[str], bool]] = None,
        recursive: bool = True
    ) -> "Mount":
        """
        Packs a local directory into an in-memory tarball and maps it to remote_path.
        """
        remote_path = _validate_remote_path(remote_path)
        local_path = os.path.abspath(os.path.expanduser(local_path))
        if not os.path.isdir(local_path):
            raise FileNotFoundError(f"[Fereld Mount] Directory does not exist: {local_path}")

        tar_buf = io.BytesIO()
        count = 0
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
            for root, dirs, files in os.walk(local_path):
                if not recursive:
                    dirs[:] = []
                for file in files:
                    full_path = os.path.join(root, file)
                    rel_path = os.path.relpath(full_path, local_path)
                    if condition and not condition(full_path):
                        continue
                    tar.add(full_path, arcname=rel_path)
                    count += 1

        tar_buf.seek(0)
        tar_b64 = base64.b64encode(tar_buf.read()).decode("utf-8")
        return cls(remote_path=remote_path, tar_b64=tar_b64, file_count=count)

    @classmethod
    def from_local_file(cls, local_path: str, remote_path: str) -> "Mount":
        """
        Packs a single local file into an in-memory tarball mapped to remote_path.
        """
        remote_path = _validate_remote_path(remote_path)
        local_path = os.path.abspath(os.path.expanduser(local_path))
        if not os.path.isfile(local_path):
            raise FileNotFoundError(f"[Fereld Mount] File does not exist: {local_path}")

        tar_buf = io.BytesIO()
        file_name = os.path.basename(local_path)
        with tarfile.open(fileobj=tar_buf, mode="w:gz") as tar:
            tar.add(local_path, arcname=file_name)

        tar_buf.seek(0)
        tar_b64 = base64.b64encode(tar_buf.read()).decode("utf-8")
        return cls(remote_path=remote_path, tar_b64=tar_b64, file_count=1)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "remote_path": self.remote_path,
            "tar_b64": self.tar_b64,
            "file_count": self.file_count
        }

