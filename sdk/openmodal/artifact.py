import os
from pathlib import Path
import hashlib
import json
import urllib.request
import urllib.error
from typing import Optional, Dict, Any
from .config import config

class Artifact:
    """
    OpenModal Content-Addressable Model Artifact Hub.
    Provides versioned storage, chunk-level deduplication, SHA-256 integrity verification,
    and fast direct filesystem mounting for machine learning model weights, checkpoints, and tokenizers.
    """
    def __init__(self, name: str, version: str = "v1"):
        self.name = name
        self.version = version
        self._manifest: Dict[str, Dict[str, Any]] = {}

    def upload_file(self, local_path: str, remote_filename: Optional[str] = None) -> Dict[str, Any]:
        """Uploads a single model file or weight checkpoint with SHA-256 deduplication."""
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
            headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "OpenModal-SDK"},
        )
        blob_exists = False
        try:
            with urllib.request.urlopen(check_req, timeout=5) as res:
                check_data = json.loads(res.read().decode())
                if check_data.get("exists"):
                    blob_exists = True
                    print(f"⚡ [Deduplicated Blob] {remote_name} (sha256={sha256[:12]}...) reused existing blob (0 bytes transferred)")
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
                    "User-Agent": "OpenModal-SDK"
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

        # Update registry manifest
        self._sync_manifest()
        return self._manifest[remote_name]

    def upload_dir(self, dir_path: str) -> Dict[str, Any]:
        """Uploads an entire directory of model files (safetensors, configs, vocab)."""
        if not os.path.isdir(dir_path):
            raise NotADirectoryError(f"'{dir_path}' is not a directory")

        for root, _, files in os.walk(dir_path):
            for file in files:
                full_path = os.path.join(root, file)
                rel_path = os.path.relpath(full_path, dir_path)
                self.upload_file(full_path, remote_filename=rel_path)

        return self.manifest()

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
                "User-Agent": "OpenModal-SDK"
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
            headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "OpenModal-SDK"}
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
                headers={"Authorization": f"Bearer {config.api_key}", "User-Agent": "OpenModal-SDK"},
            )
            with urllib.request.urlopen(req, timeout=30) as res:
                content = res.read()

            actual_sha = hashlib.sha256(content).hexdigest()
            if actual_sha != sha256:
                raise ValueError(f"Checksum mismatch for '{filename}'! Expected {sha256}, got {actual_sha}")

            with open(out_file, "wb") as f:
                f.write(content)
            print(f"✔ [Downloaded] {filename} -> {out_file}")

    def mount(self, remote_mount_path: str = "/models") -> Dict[str, Any]:
        """
        Generates an OpenModal Volume-compatible mount definition for mounting
        the materialized artifact directly into a container's filesystem.
        """
        # Materialize files in a shared local volume directory
        vol_name = f"artifact-{self.name}-{self.version}"
        vol_dir = f"/tmp/openmodal_volumes/{vol_name}"
        os.makedirs(vol_dir, exist_ok=True)
        self.download(vol_dir)
        from .volume import Volume
        vol = Volume.persisted(name=vol_name)
        return {remote_mount_path: vol}

    def __repr__(self) -> str:
        return f"<Artifact name='{self.name}' version='{self.version}'>"
