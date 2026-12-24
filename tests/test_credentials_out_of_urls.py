"""Credentials must travel in headers (or a browser subprotocol), never in URLs or access logs."""

import asyncio
import logging
import unittest
from unittest.mock import patch

from control_plane.auth import websocket_credentials
from control_plane.observability import UrlSecretRedactionFilter, redact_url_secrets


class _FakeWebSocket:
    def __init__(self, headers):
        self.headers = {k.lower(): v for k, v in headers.items()}


async def _asgi_websocket(app, path, headers=None, subprotocols=None):
    """Opens a WebSocket against the ASGI app and returns the first message the server sends."""
    raw_headers = [(b"host", b"localhost")]
    for k, v in (headers or {}).items():
        raw_headers.append((k.lower().encode("latin1"), v.encode("latin1")))
    if subprotocols:
        raw_headers.append((b"sec-websocket-protocol", ", ".join(subprotocols).encode("latin1")))
    path_only, _, query = path.partition("?")
    scope = {
        "type": "websocket",
        "asgi": {"version": "3.0"},
        "scheme": "ws",
        "path": path_only,
        "raw_path": path_only.encode("latin1"),
        "query_string": query.encode("latin1"),
        "headers": raw_headers,
        "subprotocols": list(subprotocols or []),
        "client": ("127.0.0.1", 50000),
        "server": ("127.0.0.1", 8080),
    }
    sent = []
    first = asyncio.Event()
    steps = iter([{"type": "websocket.connect"}])

    async def receive():
        try:
            return next(steps)
        except StopIteration:
            await first.wait()
            return {"type": "websocket.disconnect", "code": 1000}

    async def send(msg):
        sent.append(msg)
        first.set()

    await asyncio.wait_for(app(scope, receive, send), timeout=10)
    return sent[0]


class WebSocketCredentialTests(unittest.TestCase):
    def test_authorization_header_wins(self):
        ws = _FakeWebSocket({"Authorization": "Bearer from-header"})
        self.assertEqual(websocket_credentials(ws, "from-query"), ("from-header", None))

    def test_browser_subprotocol_token(self):
        ws = _FakeWebSocket({"Sec-WebSocket-Protocol": "fereld.v1, fereld.auth.abc_DEF-123"})
        self.assertEqual(websocket_credentials(ws, None), ("abc_DEF-123", "fereld.v1"))

    def test_legacy_query_token_still_accepted(self):
        ws = _FakeWebSocket({})
        self.assertEqual(websocket_credentials(ws, " legacy "), ("legacy", None))

    def test_no_credentials(self):
        self.assertEqual(websocket_credentials(_FakeWebSocket({}), None), ("", None))


class TaskStreamHandshakeTests(unittest.TestCase):
    def test_stream_accepts_header_and_subprotocol_and_rejects_missing(self):
        from control_plane import config
        from control_plane.main import app

        if not config.ADMIN_API_KEY:
            self.skipTest("no admin key configured")
        key = config.ADMIN_API_KEY

        msg = asyncio.run(_asgi_websocket(app, "/v1/tasks/none/stream", headers={"Authorization": f"Bearer {key}"}))
        self.assertEqual(msg["type"], "websocket.accept")

        if all(c.isalnum() or c in "._~-" for c in key):
            msg = asyncio.run(_asgi_websocket(app, "/v1/tasks/none/stream", subprotocols=["fereld.v1", f"fereld.auth.{key}"]))
            self.assertEqual(msg["type"], "websocket.accept")
            self.assertEqual(msg.get("subprotocol"), "fereld.v1")

        msg = asyncio.run(_asgi_websocket(app, "/v1/tasks/none/stream"))
        self.assertEqual(msg["type"], "websocket.close")
        self.assertEqual(msg["code"], 4001)


class AccessLogRedactionTests(unittest.TestCase):
    def test_redacts_query_credentials(self):
        self.assertEqual(
            redact_url_secrets("GET /ws/worker?token=abc123&x=1 HTTP/1.1"),
            "GET /ws/worker?token=[REDACTED]&x=1 HTTP/1.1",
        )
        self.assertEqual(redact_url_secrets("/a?api_key=k&token=t"), "/a?api_key=[REDACTED]&token=[REDACTED]")
        self.assertEqual(redact_url_secrets("/plain?image=python"), "/plain?image=python")

    def test_filter_rewrites_uvicorn_access_args(self):
        record = logging.LogRecord(
            "uvicorn.access", logging.INFO, __file__, 1,
            '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:1", "GET", "/ws/shell?token=s3cret", "1.1", 101), None,
        )
        UrlSecretRedactionFilter().filter(record)
        self.assertNotIn("s3cret", record.getMessage())

    def test_filter_installed_on_uvicorn_loggers(self):
        from control_plane.observability import configure_logging

        configure_logging()
        for name in ("uvicorn.access", "uvicorn.error"):
            self.assertTrue(any(isinstance(f, UrlSecretRedactionFilter) for f in logging.getLogger(name).filters))


class ClientHeaderTests(unittest.TestCase):
    def test_sdk_helper_sends_bearer_header(self):
        from fereld import _ws

        with patch.object(_ws.websockets, "connect") as connect:
            _ws.connect_authenticated("ws://cp/v1/tasks/t/stream", "tok")
        url = connect.call_args.args[0]
        kwargs = connect.call_args.kwargs
        headers = kwargs.get("additional_headers") or kwargs.get("extra_headers")
        self.assertNotIn("tok", url)
        self.assertEqual(headers, {"Authorization": "Bearer tok"})

    def test_worker_url_has_no_token_and_connect_uses_header(self):
        import agent.worker as worker_mod

        worker = object.__new__(worker_mod.FereldWorker)
        worker.server_url = "https://cp.example"
        worker.token = "cluster-secret"
        self.assertEqual(worker.ws_url, "wss://cp.example/ws/worker")
        with patch.object(worker_mod.websockets, "connect") as connect:
            worker._connect_control_plane()
        kwargs = connect.call_args.kwargs
        headers = kwargs.get("additional_headers") or kwargs.get("extra_headers")
        self.assertEqual(headers, {"Authorization": "Bearer cluster-secret"})
        self.assertNotIn("cluster-secret", connect.call_args.args[0])

    def test_sdk_and_cli_sources_never_put_api_key_in_urls(self):
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        workers = [str(p.relative_to(root)) for p in sorted((root / "agent").glob("worker*.py"))]
        for rel in ("sdk/fereld/function.py", "sdk/fereld/cli.py", *workers):
            text = (root / rel).read_text()
            self.assertNotIn("?token={config.api_key}", text, rel)
            self.assertNotIn("?token={self.token}", text, rel)


if __name__ == "__main__":
    unittest.main()
