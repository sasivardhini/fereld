"""
Example 30: WebSockets in ASGI Web Apps (@openmodal.asgi_app with @web_app.websocket)
Demonstrates bidirectional WebSocket streaming directly through OpenModal's scale-to-zero
ASGI application proxy for real-time chat, LLM live streaming, or collaborative apps.
"""

import asyncio
import json
import websockets
import openmodal

app = openmodal.App("example-asgi-ws")

# Define the container image with FastAPI installed
image = openmodal.Image.debian_slim().pip_install("fastapi")

@app.function(image=image)
@openmodal.asgi_app()
def websocket_app():
    from fastapi import FastAPI, WebSocket, WebSocketDisconnect
    web = FastAPI(title="WebSocket Echo API")

    @web.websocket("/ws")
    async def ws_endpoint(ws: WebSocket):
        await ws.accept()
        try:
            while True:
                msg = await ws.receive_text()
                await ws.send_text(f"ECHO_FROM_OPENMODAL: {msg}")
        except WebSocketDisconnect:
            pass

    return web

async def test_websocket_client():
    ws_url = "ws://localhost:8080/web/example-asgi-ws/websocket_app/ws"
    print(f"🔌 Connecting client to ASGI WebSocket: {ws_url}...")

    async with websockets.connect(ws_url) as ws:
        # Message 1
        msg1 = "Hello OpenModal WebSocket!"
        print(f"📤 Sending: '{msg1}'")
        await ws.send(msg1)
        resp1 = await ws.recv()
        print(f"📥 Received: '{resp1}'")
        assert resp1 == f"ECHO_FROM_OPENMODAL: {msg1}", f"Unexpected response: {resp1}"

        # Message 2
        msg2 = "Streaming Bidirectional Test"
        print(f"📤 Sending: '{msg2}'")
        await ws.send(msg2)
        resp2 = await ws.recv()
        print(f"📥 Received: '{resp2}'")
        assert resp2 == f"ECHO_FROM_OPENMODAL: {msg2}", f"Unexpected response: {resp2}"

    print("✔ WebSocket Client Session Closed Cleanly.")

if __name__ == "__main__":
    print("🚀 Testing Full Bidirectional WebSockets in ASGI Web Apps...")
    asyncio.run(test_websocket_client())
    print("🎉 Example 30 (WebSockets in ASGI Web Apps) PASSED perfectly!")

