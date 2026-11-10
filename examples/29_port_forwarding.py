"""
Example 29: Port Forwarding & Container Tunnels (ports=[...] / @openmodal.forward)
Demonstrates exposing arbitrary TCP/HTTP server ports inside a remote container
directly to the developer's localhost for interactive servers, Jupyter, vLLM, or custom APIs.
"""

import time
import urllib.request
import threading
import openmodal

app = openmodal.App("example-port-forward")

# Define server running inside container with port 8999 forwarded to host
@app.function(ports=[8999])
def run_internal_web_service():
    import http.server
    import socketserver
    import time

    class SimpleHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status": "PORT_FORWARD_ACTIVE", "port": 8999}')

        def log_message(self, format, *args):
            pass

    server = socketserver.TCPServer(("0.0.0.0", 8999), SimpleHandler)
    server.timeout = 1.0

    print("⚡ [Internal Service] Server running on 0.0.0.0:8999 inside container...", flush=True)
    # Serve for 3 seconds then shutdown cleanly
    start = time.time()
    while time.time() - start < 3.0:
        server.handle_request()

    server.server_close()
    return {"status": "SERVER_COMPLETED"}

if __name__ == "__main__":
    print("🚀 Testing Port Forwarding (ports=[8999])...")

    # Spawn server non-blocking
    call = run_internal_web_service.spawn()
    print(f"⚡ Spawned server task: {call.task_id[:8]}")

    # Wait 1.5 seconds for container to boot and port to bind
    time.sleep(1.5)

    # Query localhost:8999 directly through the Docker port mapping
    url = "http://localhost:8999/"
    print(f"📡 Querying forwarded port: {url}")
    req = urllib.request.Request(url)
    with urllib.request.urlopen(req, timeout=5) as res:
        data = res.read().decode()
        print("✔ Port Forward Response from container:", data)
        assert res.status == 200
        assert "PORT_FORWARD_ACTIVE" in data

    # Wait for server task to finish
    result = call.get(timeout=10)
    print("✔ Server Task Finished:", result)
    assert result["status"] == "SERVER_COMPLETED"

    print("🎉 Example 29 (Port Forwarding & Tunnels) PASSED perfectly!")

