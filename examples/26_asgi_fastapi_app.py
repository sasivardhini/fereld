"""
Example 26: Full ASGI Web Applications (@openmodal.asgi_app / @app.asgi_app)
Demonstrates deploying and hosting complete FastAPI / Starlette ASGI applications
on OpenModal with automatic URL prefix routing, scale-to-zero, and warm container pooling.
"""

import json
import urllib.request
import openmodal

app = openmodal.App("example-asgi-fastapi")

# Define the container image with FastAPI installed
image = openmodal.Image.debian_slim().pip_install("fastapi")

@app.function(image=image, keep_warm=60)
@openmodal.asgi_app()
def fastapi_app():
    from fastapi import FastAPI, Request
    web = FastAPI(title="OpenModal Serverless API")

    @web.get("/")
    def read_root():
        return {
            "message": "Hello from FastAPI on OpenModal!",
            "runtime": "serverless-container",
            "status": "ok"
        }

    @web.get("/items/{item_id}")
    def read_item(item_id: int, q: str = None):
        return {
            "item_id": item_id,
            "category": "electronics",
            "query": q
        }

    @web.post("/echo")
    async def echo_payload(request: Request):
        data = await request.json()
        return {
            "status": "echoed",
            "payload": data
        }

    return web

if __name__ == "__main__":
    print("🚀 Deploying and testing ASGI FastAPI app on OpenModal...")

    base_url = "http://localhost:8080/web/example-asgi-fastapi/fastapi_app"

    # 1. Test Root GET /
    print(f"\n📡 [1/3] GET {base_url}/")
    req1 = urllib.request.Request(f"{base_url}/")
    with urllib.request.urlopen(req1, timeout=30) as res1:
        assert res1.status == 200, f"Expected 200, got {res1.status}"
        data1 = json.loads(res1.read().decode())
        print("✔ Root Response:", data1)
        assert data1["status"] == "ok"
        assert "FastAPI on OpenModal" in data1["message"]

    # 2. Test Subpath GET /items/42?q=searchterm
    print(f"\n📡 [2/3] GET {base_url}/items/42?q=modal-killer")
    req2 = urllib.request.Request(f"{base_url}/items/42?q=modal-killer")
    with urllib.request.urlopen(req2, timeout=15) as res2:
        assert res2.status == 200, f"Expected 200, got {res2.status}"
        data2 = json.loads(res2.read().decode())
        print("✔ Items Response:", data2)
        assert data2["item_id"] == 42
        assert data2["query"] == "modal-killer"

    # 3. Test POST /echo with JSON payload
    print(f"\n📡 [3/3] POST {base_url}/echo")
    payload = json.dumps({"framework": "FastAPI", "platform": "OpenModal", "stars": 5000}).encode()
    req3 = urllib.request.Request(
        f"{base_url}/echo",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req3, timeout=15) as res3:
        assert res3.status == 200, f"Expected 200, got {res3.status}"
        data3 = json.loads(res3.read().decode())
        print("✔ Echo Response:", data3)
        assert data3["status"] == "echoed"
        assert data3["payload"]["platform"] == "OpenModal"

    print("\n🎉 Example 26 (Full FastAPI ASGI Web App) PASSED perfectly!")

