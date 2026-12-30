"""Resume a private partial download, then publish only a verified file."""
import hashlib
import os
import stat
from pathlib import Path

from .config import config

CHUNK_BYTES = 1024 * 1024


def _digest_name(value: str) -> bool:
    return len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def download_file(url: str, destination: Path, *, expected_sha: str | None = None,
                  expected_size: int | None = None, partial_root: Path | None = None,
                  resume_path: Path | None = None) -> int:
    """Bind saved progress to the origin, credentials and destination. Never append across versions."""
    import fcntl

    root = destination.parent if partial_root is None else partial_root
    relative = (resume_path or destination).relative_to(root)
    identity = "\0".join((url, config.api_key, str(relative)))
    workspace = root / f".fereld-{hashlib.sha256(identity.encode()).hexdigest()}.part"
    workspace.mkdir(mode=0o700, exist_ok=True)
    directory = os.open(workspace, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    acquired = False
    try:
        fcntl.flock(directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        info = os.fstat(directory)
        if info.st_uid != os.geteuid() or info.st_mode & 0o077 or not os.path.samestat(info, workspace.lstat()):
            raise PermissionError("Download workspace must be private and owned by the current user")
        acquired = True
        saved = list(workspace.iterdir())
        if len(saved) > 1 or (saved and not _digest_name(saved[0].name)):
            raise ValueError("Invalid download workspace")
        headers = {"Authorization": f"Bearer {config.api_key}", "Accept-Encoding": "identity"}
        offset = 0
        if saved:
            previous = saved[0].lstat()
            if not stat.S_ISREG(previous.st_mode) or previous.st_nlink != 1 or previous.st_uid != os.geteuid():
                raise PermissionError("Unsafe partial download")
            offset = previous.st_size
            if offset:
                headers.update({"Range": f"bytes={offset}-", "If-Range": f'"{saved[0].name}"'})

        import requests  # Not installed in task containers, which import this module but do not download.

        with requests.get(url, headers=headers, stream=True, timeout=120, allow_redirects=False) as response:
            status = response.status_code
            if status != 416:
                response.raise_for_status()
            etag = response.headers.get("ETag", "")
            digest = etag[1:-1]
            if not _digest_name(digest) or etag != f'"{digest}"' or (expected_sha and digest != expected_sha):
                raise ValueError("Unexpected download identity")
            if response.headers.get("Content-Encoding", "identity") != "identity":
                raise ValueError("Encoded download cannot be resumed safely")
            partial = workspace / digest
            length = int(response.headers["Content-Length"])
            if status == 200:
                offset = 0
                if saved and saved[0] != partial:
                    saved[0].unlink()
            elif not offset or etag != headers["If-Range"]:
                raise ValueError("Unexpected partial response")
            elif status == 206:
                if length <= 0 or response.headers.get("Content-Range") != f"bytes {offset}-{offset+length-1}/{offset+length}":
                    raise ValueError("Invalid resume range")
            elif status != 416 or length or response.headers.get("Content-Range") != f"bytes */{offset}":
                raise ValueError("Invalid download response")
            total = offset + length
            if expected_size is not None and total != expected_size:
                raise ValueError("Download size differs from artifact manifest")

            checksum = hashlib.sha256()
            fd = os.open(partial, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "r+b") as stream:
                if offset:
                    for chunk in iter(lambda: stream.read(CHUNK_BYTES), b""):
                        checksum.update(chunk)
                else:
                    stream.truncate(0)
                if stream.tell() != offset:
                    raise ValueError("Partial download changed")
                for chunk in response.iter_content(CHUNK_BYTES):
                    if stream.tell() + len(chunk) > total:
                        raise ValueError("Download exceeds advertised size")
                    stream.write(chunk)
                    checksum.update(chunk)
                if stream.tell() != total:
                    raise OSError("Incomplete download")
                if checksum.hexdigest() != digest:
                    partial.unlink()
                    raise ValueError(f"Checksum mismatch for '{destination.name}'")
                stream.flush()
                os.fsync(stream.fileno())
        os.replace(partial, destination)
        return total
    finally:
        try:
            if acquired and not os.listdir(directory) and os.path.samestat(os.fstat(directory), workspace.lstat()):
                workspace.rmdir()
        finally:
            os.close(directory)
