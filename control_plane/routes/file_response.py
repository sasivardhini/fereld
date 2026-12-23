"""Authenticated downloads pinned to one open file across atomic replacement."""
import os
from email.utils import formatdate
from urllib.parse import quote

from fastapi.responses import Response, StreamingResponse
from starlette.datastructures import Headers

from ..storage import download_digest


def _byte_range(value: str, size: int) -> tuple[int, int]:
    """Convert one HTTP byte range to a half-open interval."""
    unit, _, bounds = value.partition("=")
    first, dash, last = bounds.strip().partition("-")
    if unit.lower() != "bytes" or not dash or not bounds.isascii():
        raise ValueError("Invalid byte range")
    if any(part and (not part.isdecimal() or len(part) > 20) for part in (first, last)):
        raise ValueError("Invalid byte offset")
    if first:
        start = int(first)
        end = min(size, int(last) + 1) if last else size
    else:
        start, end = max(0, size - int(last)), size
    if start >= end:
        raise ValueError("Unsatisfiable range")
    return start, end


class OpenFileResponse(StreamingResponse):
    def __init__(self, stream, *, filename: str | None = None, digest: str | None = None):
        self.stream = stream
        info = os.fstat(stream.fileno())
        self.size = self.remaining = info.st_size
        if digest is None:
            digest = download_digest(stream)
        self.etag = f'"{digest}"'
        headers = {
            "Content-Length": str(self.size), "Accept-Ranges": "bytes", "ETag": self.etag,
            "Last-Modified": formatdate(info.st_mtime, usegmt=True),
            "Cache-Control": "private, no-cache, no-transform",
        }
        if filename:
            headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(filename, safe="")
        super().__init__(self._chunks(), headers=headers, media_type="application/octet-stream")

    def _chunks(self):
        while self.remaining:
            chunk = self.stream.read(min(self.remaining, 1024 * 1024))
            if not chunk:
                raise OSError("File truncated during download")
            self.remaining -= len(chunk)
            yield chunk

    async def __call__(self, scope, receive, send):
        with self.stream:
            headers = Headers(scope=scope)
            validators = {k: self.headers[k] for k in ("etag", "last-modified", "cache-control", "accept-ranges")}
            match = headers.get("if-match")
            if match and not any(tag.strip() in ("*", self.etag) for tag in match.split(",")):
                return await Response(status_code=412, headers=validators)(scope, receive, send)
            candidates = headers.get("if-none-match", "").split(",")
            if any(tag.strip().removeprefix("W/") in ("*", self.etag) for tag in candidates):
                return await Response(status_code=304, headers=validators)(scope, receive, send)
            if scope["method"] == "HEAD":
                return await Response(headers=dict(self.headers))(scope, receive, send)
            ranges = headers.getlist("range")
            if ranges and headers.get("if-range", self.etag) == self.etag:
                try:
                    start, end = _byte_range(",".join(ranges), self.size)
                except ValueError:
                    validators["Content-Range"] = f"bytes */{self.size}"
                    return await Response(status_code=416, headers=validators)(scope, receive, send)
                self.stream.seek(start)
                self.remaining = end - start
                self.status_code = 206
                self.headers["Content-Range"] = f"bytes {start}-{end - 1}/{self.size}"
                self.headers["Content-Length"] = str(self.remaining)
            await super().__call__(scope, receive, send)
