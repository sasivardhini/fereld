import json
import unittest

from fastapi import FastAPI, Request

from control_plane.request_limits import RequestBodyLimitMiddleware


async def request(app, path, chunks, headers=()):
    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
        "method": "POST", "scheme": "http", "path": path, "raw_path": path.encode(),
        "query_string": b"", "headers": ([(b"content-type", b"application/json")] if path == "/json" else []) + list(headers),
        "client": ("127.0.0.1", 1234), "server": ("localhost", 8080),
    }
    messages = [{"type": "http.request", "body": chunk, "more_body": index < len(chunks) - 1}
                for index, chunk in enumerate(chunks)]
    sent = []
    reads = 0

    async def receive():
        nonlocal reads
        reads += 1
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    await app(scope, receive, send)
    starts = [msg for msg in sent if msg["type"] == "http.response.start"]
    if len(starts) != 1:
        raise AssertionError("Expected exactly one response")
    body = b"".join(msg.get("body", b"") for msg in sent if msg["type"] == "http.response.body")
    return starts[0]["status"], json.loads(body), reads


class RequestBodyLimitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        app = FastAPI()
        self.handler_called = False

        @app.post("/json")
        async def parsed(data: dict):
            self.handler_called = True
            return data

        @app.post("/stream")
        async def streamed(req: Request):
            size = 0
            # Simulate an endpoint that handles malformed or interrupted input
            # itself. Its error handler must not mask a size-limit violation.
            try:
                async for chunk in req.stream():
                    size += len(chunk)
            except Exception:
                return {"received": size, "caught": True}
            return {"received": size}

        app.add_middleware(RequestBodyLimitMiddleware, max_bytes=16)
        self.app = app

    async def test_exact_limit_without_length(self):
        code, body, reads = await request(self.app, "/stream", [b"12345678", b"abcdefgh"])
        self.assertEqual((code, body, reads), (200, {"received": 16}, 2))

    async def test_oversize_chunked_json_never_calls_handler(self):
        code, body, reads = await request(self.app, "/json", [b'{"key":"', b"abcdefghij", b'"}'])
        self.assertEqual(code, 413)
        self.assertEqual(body["detail"], "Request payload too large")
        self.assertFalse(self.handler_called)
        self.assertEqual(reads, 2)

    async def test_caught_exception_still_returns_413(self):
        code, body, reads = await request(self.app, "/stream", [b"a" * 10, b"b" * 10, b"c"])
        self.assertEqual((code, reads), (413, 2))
        self.assertEqual(body["detail"], "Request payload too large")

    async def test_declared_length_rejected_before_reading(self):
        code, _, reads = await request(self.app, "/stream", [b"x"], [(b"content-length", b"17")])
        self.assertEqual((code, reads), (413, 0))

    async def test_understated_length_cannot_bypass_limit(self):
        code, _, reads = await request(self.app, "/stream", [b"x" * 17], [(b"content-length", b"1")])
        self.assertEqual((code, reads), (413, 1))

    async def test_invalid_length(self):
        code, _, reads = await request(self.app, "/stream", [b"x"], [(b"content-length", b"-1")])
        self.assertEqual((code, reads), (400, 0))

    async def test_valid_json(self):
        code, body, _ = await request(self.app, "/json", [b'{"key": 1}'])
        self.assertEqual((code, body), (200, {"key": 1}))
        self.assertTrue(self.handler_called)
