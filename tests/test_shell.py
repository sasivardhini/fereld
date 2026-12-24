"""Interactive shell over WebSocket. Needs a control plane with a Docker worker; ci_runtime_smoke.sh provides one."""

import asyncio
import os
import unittest
from urllib.parse import urlencode

from fereld._ws import connect_authenticated
from fereld.config import config


@unittest.skipUnless(os.getenv("FERELD_TEST_LIVE_SHELL") == "1", "set FERELD_TEST_LIVE_SHELL=1 with a running cluster")
class InteractiveShellTests(unittest.IsolatedAsyncioTestCase):
    async def test_commands_run_in_the_requested_container(self):
        query = urlencode({"image": os.getenv("FERELD_SMOKE_IMAGE", "python:3.10-slim"), "gpu": "false"})
        async with connect_authenticated(f"{config.ws_url}/ws/shell?{query}", config.api_key) as ws:
            await asyncio.wait_for(ws.recv(), timeout=60)
            # The terminal echoes input, so the expected text must not appear in the command itself.
            await ws.send("echo shell-$((6 * 7)); test -f /.dockerenv && echo in-container-$((1 + 1))\n")
            received = ""
            while "shell-42" not in received or "in-container-2" not in received:
                received += await asyncio.wait_for(ws.recv(), timeout=30)
            await ws.send("exit\n")


if __name__ == "__main__":
    unittest.main()
