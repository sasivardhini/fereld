"""
Test OpenModal Interactive Shell over WebSocket
"""

import asyncio
import json
import websockets

async def test_shell():
    ws_url = "ws://localhost:8080/ws/shell?token=dev-secret-key&image=python:3.10-slim&gpu=false"
    print("Connecting to OpenModal Interactive Shell...")

    async with websockets.connect(ws_url) as ws:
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
        print("✔ Interactive Remote Shell test PASSED!")

if __name__ == "__main__":
    asyncio.run(test_shell())
