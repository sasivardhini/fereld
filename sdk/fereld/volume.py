from typing import Optional

class Volume:
    """
    Fereld Volume: Persistent storage for files, model weights, and datasets.
    Worker-managed S3/MinIO synchronization is an operator-configured preview.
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

    def reload(self):
        """Manual mid-task synchronization is not supported."""
        raise NotImplementedError("Volume.reload() is unsupported; worker-managed sync runs before task execution")

    def commit(self):
        """Manual mid-task synchronization is not supported."""
        raise NotImplementedError("Volume.commit() is unsupported; worker-managed sync runs after task execution")


