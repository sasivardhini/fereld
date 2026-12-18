from typing import Optional

class Volume:
    """
    Fereld Volume: Persistent storage for files, model weights, and datasets.
    Supports local persistent caching and cross-machine S3/MinIO cloud sync.
    """
    def __init__(
        self,
        name: str,
        s3_bucket: Optional[str] = None,
        s3_endpoint: Optional[str] = None,
        s3_prefix: Optional[str] = None,
        s3_region: Optional[str] = "us-east-1"
    ):
        self.name = name
        self.s3_bucket = s3_bucket
        self.s3_endpoint = s3_endpoint
        self.s3_prefix = s3_prefix or name
        self.s3_region = s3_region

    @classmethod
    def persisted(
        cls,
        name: str,
        s3_bucket: Optional[str] = None,
        s3_endpoint: Optional[str] = None,
        s3_prefix: Optional[str] = None,
        s3_region: Optional[str] = "us-east-1"
    ) -> "Volume":
        """
        Reference or create a persistent volume by name.
        Optionally backs the volume by an S3 or MinIO bucket for multi-server synchronization.
        """
        return cls(
            name=name,
            s3_bucket=s3_bucket,
            s3_endpoint=s3_endpoint,
            s3_prefix=s3_prefix,
            s3_region=s3_region
        )

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "s3_bucket": self.s3_bucket,
            "s3_endpoint": self.s3_endpoint,
            "s3_prefix": self.s3_prefix,
            "s3_region": self.s3_region
        }

    def _resolve_local_dir(self, local_dir: Optional[str] = None) -> str:
        import os

        if local_dir:
            return os.path.abspath(os.path.expanduser(local_dir))
        mnt_dir = f"/mnt/{self.name}"
        if os.path.isdir(mnt_dir):
            return mnt_dir
        return os.path.join("/tmp/fereld_volumes", self.name)

    def reload(self, local_dir: Optional[str] = None, *, require_s3: bool = False) -> dict:
        """Reloads volume contents from S3/MinIO backing into local_dir (or validates local persistence)."""
        import os

        target_dir = self._resolve_local_dir(local_dir)
        os.makedirs(target_dir, exist_ok=True)
        bucket = self.s3_bucket or os.getenv("FERELD_S3_BUCKET")
        if bucket:
            from agent.s3_sync import sync_volume_down

            count = sync_volume_down(self.to_dict(), target_dir)
            return {"ok": True, "volume": self.name, "mode": "s3", "bucket": bucket, "path": target_dir, "synced_files": count}
        if require_s3:
            raise RuntimeError(f"Volume '{self.name}' has no s3_bucket configured for reload")
        file_count = sum(len(files) for _, _, files in os.walk(target_dir))
        return {"ok": True, "volume": self.name, "mode": "local", "path": target_dir, "synced_files": file_count}

    def commit(self, local_dir: Optional[str] = None, *, require_s3: bool = False) -> dict:
        """Commits local volume changes up to S3/MinIO backing (or flushes local directory state)."""
        import os

        target_dir = self._resolve_local_dir(local_dir)
        if not os.path.isdir(target_dir):
            raise FileNotFoundError(f"Volume directory does not exist: {target_dir}")
        bucket = self.s3_bucket or os.getenv("FERELD_S3_BUCKET")
        if bucket:
            from agent.s3_sync import sync_volume_up

            count = sync_volume_up(self.to_dict(), target_dir)
            return {"ok": True, "volume": self.name, "mode": "s3", "bucket": bucket, "path": target_dir, "synced_files": count}
        if require_s3:
            raise RuntimeError(f"Volume '{self.name}' has no s3_bucket configured for commit")
        file_count = sum(len(files) for _, _, files in os.walk(target_dir))
        return {"ok": True, "volume": self.name, "mode": "local", "path": target_dir, "synced_files": file_count}


