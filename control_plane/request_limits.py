"""Bound HTTP request bodies as they are consumed, including chunked uploads."""

import os

from starlette.exceptions import HTTPException
from starlette.responses import JSONResponse


MAX_REQUEST_BYTES = int(os.getenv("FERELD_MAX_REQUEST_BYTES", str(32 * 1024 * 1024)))


class BodyLimitExceeded(HTTPException):
    def __init__(self):
        super().__init__(status_code=413, detail="Request payload too large")


class RequestBodyLimitMiddleware:
    def __init__(self, app, max_bytes):
        if max_bytes <= 0:
            raise ValueError("FERELD_MAX_REQUEST_BYTES must be positive")
        self.app = app
        self.max_bytes = max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        lengths = [value for name, value in scope.get("headers", []) if name.lower() == b"content-length"]
        if lengths:
            try:
                if len(lengths) != 1 or not lengths[0].isdigit():
                    raise ValueError("Invalid Content-Length")
                declared = int(lengths[0])
            except ValueError:
                await JSONResponse({"detail": "Invalid Content-Length"}, status_code=400)(scope, receive, send)
                return
            if declared > self.max_bytes:
                await self._reject(scope, receive, send)
                return

        size = 0
        exceeded = False
        response_started = False
        replaced = False

        async def bounded_receive():
            nonlocal size, exceeded
            if exceeded:
                raise BodyLimitExceeded()
            message = await receive()
            if message["type"] == "http.request":
                size += len(message.get("body", b""))
                if size > self.max_bytes:
                    exceeded = True
                    raise BodyLimitExceeded()
            return message

        async def bounded_send(message):
            nonlocal response_started, replaced
            if replaced:
                return
            if message["type"] == "http.response.start":
                if exceeded:
                    # Even if a route catches HTTPException and attempts to
                    # return success or another status, enforce the byte limit.
                    await self._reject(scope, receive, send)
                    replaced = True
                    response_started = True
                    return
                response_started = True
            await send(message)

        try:
            await self.app(scope, bounded_receive, bounded_send)
        except BodyLimitExceeded:
            if not response_started:
                await self._reject(scope, receive, send)
            elif not replaced:
                # An already-started streaming response cannot change status.
                raise

    @staticmethod
    async def _reject(scope, receive, send):
        await JSONResponse({"detail": "Request payload too large"}, status_code=413)(scope, receive, send)
