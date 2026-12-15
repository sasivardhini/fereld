import os
from pathlib import Path
from typing import Dict, Any

try:
    import boto3
    BOTO3_AVAILABLE = True
except ImportError:
    BOTO3_AVAILABLE = False

def get_s3_client(vol_cfg: Dict[str, Any]):
    if not BOTO3_AVAILABLE:
        return None

    endpoint = vol_cfg.get("s3_endpoint") or os.getenv("OPENMODAL_S3_ENDPOINT") or os.getenv("AWS_ENDPOINT_URL")
    region = vol_cfg.get("s3_region") or os.getenv("AWS_DEFAULT_REGION", "us-east-1")
    access_key = os.getenv("AWS_ACCESS_KEY_ID")
    secret_key = os.getenv("AWS_SECRET_ACCESS_KEY")

    kwargs = {"region_name": region}
    if endpoint:
        kwargs["endpoint_url"] = endpoint
    if access_key and secret_key:
        kwargs["aws_access_key_id"] = access_key
        kwargs["aws_secret_access_key"] = secret_key

    try:
        return boto3.client("s3", **kwargs)
    except Exception as e:
        print(f"⚠️  [S3 Client Error] Failed to initialize S3 client: {e}")
        return None

def sync_volume_down(vol_cfg: Dict[str, Any], local_dir: str) -> int:
    """
    Syncs objects from S3 bucket/prefix down to local volume directory before container starts.
    Returns number of files downloaded.
    """
    bucket = vol_cfg.get("s3_bucket") or os.getenv("OPENMODAL_S3_BUCKET")
    if not bucket:
        return 0

    prefix = vol_cfg.get("s3_prefix") or vol_cfg.get("name", "")
    prefix = prefix.strip("/")
    if prefix:
        prefix += "/"

    client = get_s3_client(vol_cfg)
    if not client:
        return 0

    downloaded = 0
    root = Path(local_dir).resolve()
    try:
        paginator = client.get_paginator("list_objects_v2")
        for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
            if "Contents" not in page:
                continue
            for item in page["Contents"]:
                key = item["Key"]
                rel_path = key[len(prefix):] if key.startswith(prefix) else key
                if not rel_path or rel_path.endswith("/"):
                    continue

                local_path = (root / rel_path).resolve()
                if not local_path.is_relative_to(root) or local_path == root:
                    raise ValueError("Object storage path escapes the volume")
                local_path.parent.mkdir(parents=True, exist_ok=True)

                # Check if file already exists with same size
                if os.path.exists(local_path) and os.path.getsize(local_path) == item["Size"]:
                    continue

                client.download_file(bucket, key, str(local_path))
                downloaded += 1

        if downloaded > 0:
            print(f"☁️  [S3 Sync Down] Downloaded {downloaded} file(s) from s3://{bucket}/{prefix} -> {local_dir}")
    except Exception as e:
        print(f"⚠️  [S3 Sync Down Error] Could not sync from s3://{bucket}/{prefix}: {e}")

    return downloaded

def sync_volume_up(vol_cfg: Dict[str, Any], local_dir: str) -> int:
    """
    Syncs modified or new files from local volume directory up to S3 bucket after container finishes.
    Returns number of files uploaded.
    """
    bucket = vol_cfg.get("s3_bucket") or os.getenv("OPENMODAL_S3_BUCKET")
    if not bucket:
        return 0

    prefix = vol_cfg.get("s3_prefix") or vol_cfg.get("name", "")
    prefix = prefix.strip("/")
    if prefix:
        prefix += "/"

    client = get_s3_client(vol_cfg)
    if not client:
        return 0

    uploaded = 0
    try:
        for root, dirs, files in os.walk(local_dir):
            for file in files:
                full_path = os.path.join(root, file)
                if os.path.islink(full_path) or not os.path.isfile(full_path):
                    continue
                rel_path = os.path.relpath(full_path, local_dir)
                key = f"{prefix}{rel_path}"

                client.upload_file(full_path, bucket, key)
                uploaded += 1

        if uploaded > 0:
            print(f"☁️  [S3 Sync Up] Uploaded {uploaded} file(s) from {local_dir} -> s3://{bucket}/{prefix}")
    except Exception as e:
        print(f"⚠️  [S3 Sync Up Error] Could not upload to s3://{bucket}/{prefix}: {e}")

    return uploaded

