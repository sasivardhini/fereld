"""Send headers and content from one opened version even during atomic replacement."""
import os
from urllib.parse import quote

from fastapi.responses import StreamingResponse


class OpenFileResponse(StreamingResponse):
    def __init__(self, stream, *, filename: str | None = None):
        self.stream = stream
        headers = {"Content-Length": str(os.fstat(stream.fileno()).st_size)}
        if filename:
            headers["Content-Disposition"] = "attachment; filename*=UTF-8''" + quote(filename, safe="")
        super().__init__(iter(lambda: stream.read(1024 * 1024), b""),
                         headers=headers, media_type="application/octet-stream")

    async def __call__(self, scope, receive, send):
        with self.stream:
            await super().__call__(scope, receive, send)
