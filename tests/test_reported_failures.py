"""Failures that used to be swallowed now reach the user, and local credentials are private from creation."""

import contextlib
import io
import json
import os
import stat
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from control_plane import config as server_config
from fereld.app import App
from fereld.queue import DistributedQueue


def _response(payload):
    body = io.BytesIO(json.dumps(payload).encode())
    return contextlib.nullcontext(body)


class RegistrationTests(unittest.TestCase):
    def test_failed_endpoint_registration_warns_without_raising(self):
        app = App("demo")
        stderr = io.StringIO()
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("connection refused")), contextlib.redirect_stderr(stderr):
            @app.web_endpoint(method="GET")
            def hello():
                return "hi"
        self.assertIn("demo/hello", stderr.getvalue())
        self.assertIn("connection refused", stderr.getvalue())


class QueueReadTests(unittest.TestCase):
    def setUp(self):
        self.queue = DistributedQueue("jobs")

    def test_empty_queue_returns_none(self):
        with patch("urllib.request.urlopen", return_value=_response({"empty": True})):
            self.assertIsNone(self.queue.get())

    def test_unreachable_server_is_not_an_empty_queue(self):
        with patch("urllib.request.urlopen", side_effect=urllib.error.URLError("refused")), self.assertRaisesRegex(RuntimeError, "refused"):
            self.queue.get()

    def test_rejected_credentials_fail_without_waiting_for_the_timeout(self):
        denied = urllib.error.HTTPError("http://x", 401, "Unauthorized", {}, None)
        with patch("urllib.request.urlopen", side_effect=denied) as call, self.assertRaisesRegex(RuntimeError, "HTTP 401"):
            self.queue.get(timeout=30)
        self.assertEqual(call.call_count, 1)

    def test_brief_outage_is_retried_until_the_timeout(self):
        replies = [urllib.error.URLError("restarting"), _response({"empty": False, "item": 7})]
        with patch("urllib.request.urlopen", side_effect=replies), patch("time.sleep"):
            self.assertEqual(self.queue.get(timeout=5), 7)


class LocalCredentialTests(unittest.TestCase):
    def test_file_is_private_and_unreadable_content_is_replaced(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "home" / "dev-secrets.json"
            path.parent.mkdir()
            path.write_text("not json")
            os.chmod(path, 0o644)
            with patch.object(server_config, "DEV_SECRETS_FILE", path), self.assertLogs("fereld.config", "WARNING"):
                created = server_config._load_or_create_loopback_dev_secrets()
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            with patch.object(server_config, "DEV_SECRETS_FILE", path):
                self.assertEqual(server_config._load_or_create_loopback_dev_secrets(), created)


if __name__ == "__main__":
    unittest.main()
