"""
Test Fereld Interactive Shell over WebSocket
"""

import asyncio
import json
from fereld.config import config
from fereld._ws import connect_authenticated

async def test_shell():
    ws_base = config.control_plane_url.replace("http://", "ws://").replace("https://", "wss://")
    ws_url = f"{ws_base}/ws/shell?image=python:3.10-slim&gpu=false"
    print("Connecting to Fereld Interactive Shell...")

    async with connect_authenticated(ws_url, config.api_key) as ws:
        # Read spawn banner
        msg = await ws.recv()
        print(f"Shell Banner: {msg.strip()}")

        # Wait for container to be ready
        ready_chunk = await asyncio.wait_for(ws.recv(), timeout=60.0)
        print(f"Container: {ready_chunk.strip()}")

        # Send command
        await ws.send("uname -a && python --version && exit\n")

        received = ""
        while True:
            try:
                chunk = await asyncio.wait_for(ws.recv(), timeout=8.0)
                print(f"[RECV]: {repr(chunk)}")
                received += chunk
                if "Linux" in received or "Python" in received:
                    break
            except asyncio.TimeoutError:
                print("[Timeout waiting for more chunks]")
                break

        print("\n--- Shell Output Received ---")
        print(received.strip())
        print("-----------------------------\n")

        assert "Linux" in received or "Python 3.10" in received, "Interactive shell did not execute commands"
        print("Interactive Remote Shell test PASSED!")

if __name__ == "__main__":
    asyncio.run(test_shell())
