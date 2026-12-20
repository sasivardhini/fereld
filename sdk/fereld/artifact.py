import os
from pathlib import Path, PurePosixPath
import hashlib
import json
import re
import tempfile
import urllib.request
import urllib.error
from typing import Optional, Dict, Any
from .config import config

_CHUNK_BYTES = 1024 * 1024


def _hash_stream(stream):
    digest = hashlib.sha256()
    size = 0
    while True:
        chunk = stream.read(_CHUNK_BYTES)
        if not chunk:
            break
        digest.update(chunk)
        size += len(chunk)
    return digest.hexdigest(), size


def _artifact_filename(name):
    path = PurePosixPath(name)
    if not path.parts or path.is_absolute() or ".." in path.parts or "\\" in name:
        raise ValueError("Artifact paths must be relative POSIX paths")
    if str(path) != name:
        raise ValueError("Artifact paths must be canonical")
    return path


class Artifact:
    """Versioned file storage with whole-file SHA-256 deduplication."""
    def __init__(self, name: str, version: str = "v1"):
        self.name = name
        self.version = version
        self._manifest: Dict[str, Dict[str, Any]] = {}

    def upload_file(self, local_path: str, remote_filename: Optional[str] = None) -> Dict[str, Any]:
        """Uploads a single model file or weight checkpoint with SHA-256 deduplication."""
        remote_name = remote_filename or os.path.basename(local_path)
        entry = self._stage_file(Path(local_path), remote_name)
        self._sync_manifest({**self._manifest, remote_name: entry})
        return entry

    def _stage_file(self, path: Path, remote_name: str):
        _artifact_filename(remote_name)
        if not path.exists():
            raise FileNotFoundError(path)
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Artifact source must be a regular file: {path}")
        with path.open("rb") as stream:
            sha256, size_bytes = _hash_stream(stream)
            stream.seek(0)
            self._upload_blob(stream, sha256, size_bytes)
        return {"sha256": sha256, "size_bytes": size_bytes}

    def _upload_blob(self, stream, sha256, size_bytes):
        headers = {"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-SDK"}
        url = f"{config.control_plane_url}/v1/artifacts/blobs/{sha256}"
        check_req = urllib.request.Request(url + "/check", headers=headers)
        with urllib.request.urlopen(check_req, timeout=120) as response:
            existing = json.load(response)
        if existing.get("exists"):
            if existing.get("size_bytes") != size_bytes:
                raise ValueError("Stored blob size differs from local file")
            return

        req = urllib.request.Request(
            url,
            data=stream,
            headers={**headers, "Content-Type": "application/octet-stream", "Content-Length": str(size_bytes)},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=120) as response:
                result = json.load(response)
        except urllib.error.HTTPError as exc:
            raise RuntimeError(f"Blob upload failed (HTTP {exc.code})") from exc
        if result.get("sha256") != sha256 or result.get("size_bytes") != size_bytes:
            raise ValueError("Upload response does not match the local file")

    def upload_dir(self, dir_path: str) -> Dict[str, Any]:
        """Uploads an entire directory of model files (safetensors, configs, vocab)."""
        if not os.path.isdir(dir_path):
            raise NotADirectoryError(f"'{dir_path}' is not a directory")

        root = Path(dir_path)
        pending = {}

        def visit(directory):
            for path in sorted(directory.iterdir()):
                if path.is_symlink():
                    raise ValueError(f"Artifact source cannot contain symbolic links: {path}")
                if path.is_dir():
                    visit(path)
                else:
                    name = path.relative_to(root).as_posix()
                    pending[name] = self._stage_file(path, name)

        if root.is_symlink():
            raise ValueError("Artifact source directory cannot be a symbolic link")
        visit(root)
        if not pending:
            raise ValueError("Cannot publish an empty artifact directory")
        self._sync_manifest(pending)
        return self.manifest()

    def _sync_manifest(self, manifest):
        total_bytes = sum(item["size_bytes"] for item in manifest.values())
        reg_url = f"{config.control_plane_url}/v1/artifacts/register"
        body = json.dumps({
            "name": self.name,
            "version": self.version,
            "manifest": manifest,
            "total_bytes": total_bytes
        }).encode("utf-8")

        req = urllib.request.Request(
            reg_url,
            data=body,
            headers={
                "Authorization": f"Bearer {config.api_key}",
                "Content-Type": "application/json",
                "User-Agent": "Fereld-SDK"
            },
            method="POST"
        )
        with urllib.request.urlopen(req, timeout=300):
            self._manifest = manifest

    def manifest(self) -> Dict[str, Any]:
        """Retrieves the full artifact manifest from the registry."""
        url = f"{config.control_plane_url}/v1/artifacts/{self.name}/{self.version}"
        req = urllib.request.Request(
            url,
            headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-SDK"}
        )
        with urllib.request.urlopen(req, timeout=10) as res:
            data = json.loads(res.read().decode())
            self._manifest = data.get("manifest", {})
            return data

    def restore(self, dest_dir: str):
        """Publish one complete, verified artifact into a new directory."""
        destination = Path(dest_dir).absolute()
        if destination.exists() or destination.is_symlink():
            raise FileExistsError(f"Restore requires a new destination: {destination}")
        destination.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(dir=destination.parent) as staging:
            self.download(staging)
            if not self._manifest:
                raise ValueError("Cannot restore an empty artifact")
            os.rename(staging, destination)
        return {"files": len(self._manifest), "destination": str(destination)}

    def download(self, dest_dir: str):
        """Downloads all artifact files to a local directory verifying checksums."""
        destination = Path(dest_dir).resolve()
        destination.mkdir(parents=True, exist_ok=True)
        m = self.manifest()
        file_manifest = m.get("manifest", {})

        # Validate the full manifest before creating files. Each file is committed
        # atomically after its digest matches; an entire directory is not transactional.
        entries = []
        for filename, meta in file_manifest.items():
            path = _artifact_filename(filename)
            sha256 = meta["sha256"]
            if not isinstance(sha256, str) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
                raise ValueError("Invalid artifact digest")
            size = meta.get("size_bytes", meta.get("size"))
            if size is not None and (type(size) is not int or size < 0):
                raise ValueError("Invalid artifact size")
            out_file = (destination / path).resolve()
            if out_file == destination or not out_file.is_relative_to(destination):
                raise ValueError(f"Artifact path escapes the download destination: {filename}")
            entries.append((out_file, sha256.lower(), size))
        for out_file, sha256, size in entries:
            out_file.parent.mkdir(parents=True, exist_ok=True)
            self._download_blob(out_file, sha256, size)

    def _download_blob(self, out_file, sha256, expected_size):
        blob_url = f"{config.control_plane_url}/v1/artifacts/blobs/{sha256}"
        req = urllib.request.Request(
            blob_url, headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-SDK"},
        )
        staged = None
        digest = hashlib.sha256()
        size = 0
        try:
            with urllib.request.urlopen(req, timeout=120) as response:
                with tempfile.NamedTemporaryFile(dir=out_file.parent, delete=False) as stream:
                    staged = Path(stream.name)
                    while True:
                        chunk = response.read(_CHUNK_BYTES)
                        if not chunk:
                            break
                        size += len(chunk)
                        if expected_size is not None and size > expected_size:
                            raise ValueError("Artifact exceeds recorded size")
                        digest.update(chunk)
                        stream.write(chunk)
                    if digest.hexdigest() != sha256 or (expected_size is not None and size != expected_size):
                        raise ValueError(f"Checksum or size mismatch for '{out_file.name}'")
                    stream.flush()
                    os.fsync(stream.fileno())
            os.replace(staged, out_file)
        finally:
            if staged is not None:
                staged.unlink(missing_ok=True)

    def mount(self, remote_mount_path: str = "/models") -> Dict[str, Any]:
        """
        Generates a Fereld Volume-compatible mount definition for mounting
        the materialized artifact directly into a container's filesystem.
        """
        # Materialize files in a shared local volume directory
        vol_name = f"artifact-{self.name}-{self.version}"
        vol_dir = f"/tmp/fereld_volumes/{vol_name}"
        os.makedirs(vol_dir, exist_ok=True)
        self.download(vol_dir)
        from .volume import Volume
        vol = Volume.persisted(name=vol_name)
        return {remote_mount_path: vol}

    def __repr__(self) -> str:
        return f"<Artifact name='{self.name}' version='{self.version}'>"
