import os
from pathlib import Path
import hashlib
import http.client
import json
import urllib.request
import urllib.error
from typing import Optional, Dict, Any
from .config import config

class Artifact:
    """
    Fereld Content-Addressable Model Artifact Hub.
    Provides versioned storage, chunk-level deduplication, SHA-256 integrity verification,
    and fast direct filesystem mounting for machine learning model weights, checkpoints, and tokenizers.
    """
    def __init__(self, name: str, version: str = "v1"):
        self.name = name
        self.version = version
        self._manifest: Dict[str, Dict[str, Any]] = {}

    def upload_file(self, local_path: str, remote_filename: Optional[str] = None, publish: bool = True) -> Dict[str, Any]:
        """Uploads a single model file or weight checkpoint with SHA-256 deduplication.

        Published versions are immutable. Pass ``publish=False`` to stage several files and
        call :meth:`publish` once all of them are uploaded.
        """
        if not os.path.exists(local_path):
            raise FileNotFoundError(f"Local file '{local_path}' not found")

        remote_name = remote_filename or os.path.basename(local_path)
        with open(local_path, "rb") as f:
            data = f.read()

        sha256 = hashlib.sha256(data).hexdigest()
        size_bytes = len(data)

        # 1. Check if blob already exists on control plane (CAS Deduplication)
        check_url = f"{config.control_plane_url}/v1/artifacts/blobs/{sha256}/check"
        check_req = urllib.request.Request(
            check_url,
            headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-SDK"},
        )
        blob_exists = False
        try:
            with urllib.request.urlopen(check_req, timeout=5) as res:
                check_data = json.loads(res.read().decode())
                if check_data.get("exists"):
                    blob_exists = True
                    print(f"[Deduplicated Blob] {remote_name} (sha256={sha256[:12]}...) reused existing blob (0 bytes transferred)")
        except Exception:
            blob_exists = False

        # 2. Upload blob only if not already present
        if not blob_exists:
            upload_url = f"{config.control_plane_url}/v1/artifacts/blobs/{sha256}"
            req = urllib.request.Request(
                upload_url,
                data=data,
                headers={
                    "Authorization": f"Bearer {config.api_key}",
                    "Content-Type": "application/octet-stream",
                    "User-Agent": "Fereld-SDK"
                },
                method="POST"
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as res:
                    json.loads(res.read().decode())
                    print(f"⬆ [Uploaded Blob] {remote_name} ({size_bytes / 1024:.1f} KB, sha256={sha256[:12]}...)")
            except urllib.error.HTTPError as e:
                raise RuntimeError(f"Failed to upload blob: {e.read().decode()}")

        self._manifest[remote_name] = {
            "sha256": sha256,
            "size_bytes": size_bytes
        }

        if publish:
            self.publish()
        return self._manifest[remote_name]

    def upload_dir(self, dir_path: str) -> Dict[str, Any]:
        """Uploads an entire directory of model files (safetensors, configs, vocab)."""
        if not os.path.isdir(dir_path):
            raise NotADirectoryError(f"'{dir_path}' is not a directory")

        for root, _, files in os.walk(dir_path):
            for file in files:
                full_path = os.path.join(root, file)
                rel_path = os.path.relpath(full_path, dir_path)
                self.upload_file(full_path, remote_filename=rel_path, publish=False)

        self.publish()
        return self.manifest()

    def publish(self) -> None:
        """Registers the staged files as this immutable version (409 if it exists with other content)."""
        try:
            self._sync_manifest()
        except urllib.error.HTTPError as e:
            if e.code == 409:
                raise RuntimeError(
                    f"Artifact '{self.name}' version '{self.version}' is already published with different files; "
                    "publish a new version instead"
                ) from e
            raise

    def _sync_manifest(self):
        total_bytes = sum(item["size_bytes"] for item in self._manifest.values())
        reg_url = f"{config.control_plane_url}/v1/artifacts/register"
        body = json.dumps({
            "name": self.name,
            "version": self.version,
            "manifest": self._manifest,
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
        with urllib.request.urlopen(req, timeout=10):
            pass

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

    def download(self, dest_dir: str):
        """Downloads all artifact files to a local directory verifying checksums."""
        destination = Path(dest_dir).resolve()
        destination.mkdir(parents=True, exist_ok=True)
        m = self.manifest()
        file_manifest = m.get("manifest", {})

        for filename, meta in file_manifest.items():
            sha256 = meta["sha256"]
            out_file = (destination / filename).resolve()
            if out_file == destination or not out_file.is_relative_to(destination):
                raise ValueError(f"Artifact path escapes the download destination: {filename}")
            out_file.parent.mkdir(parents=True, exist_ok=True)

            blob_url = f"{config.control_plane_url}/v1/artifacts/blobs/{sha256}"
            req = urllib.request.Request(
                blob_url,
                headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "Fereld-SDK"},
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as res:
                    content = res.read()
            except http.client.IncompleteRead as e:
                # The server cuts the stream when the stored blob fails its SHA-256 check.
                raise ValueError(f"Download of '{filename}' was cut off before completion (blob failed verification or the connection dropped)") from e

            actual_sha = hashlib.sha256(content).hexdigest()
            if actual_sha != sha256:
                raise ValueError(f"Checksum mismatch for '{filename}'! Expected {sha256}, got {actual_sha}")

            # Write under a temporary name and rename, so readers never see a partial file.
            tmp_file = out_file.with_name(f".{out_file.name}.{os.getpid()}.fereld-partial")
            try:
                with open(tmp_file, "wb") as f:
                    f.write(content)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(tmp_file, out_file)
            finally:
                tmp_file.unlink(missing_ok=True)
            print(f"[Downloaded] {filename} -> {out_file}")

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
