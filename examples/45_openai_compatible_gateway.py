"""
Example 45: Drop-in OpenAI-Compatible API Gateway (/v1/chat/completions, /v1/models).
Demonstrates zero-code integration with OpenAI SDK, LangChain, Cursor, and OpenWebUI.
Supports both non-streaming JSON and real-time SSE token streaming with automated micro-metering.
"""
import time
import json
import urllib.request
import urllib.error
import openmodal
from openmodal.config import config

app = openmodal.App(name="openai-gateway-demo")


@app.llm(model="openmodal-demo/echo-llm", engine="custom", gpu=False)
def serve_echo_llm(prompt: str, temperature: float = 0.7):
    return f"OpenModal worker response to: {prompt} (temperature={temperature})"


def main():
    print("=" * 70)
    print("⚡ OpenModal Example 45: Drop-in OpenAI-Compatible API Gateway")
    print("=" * 70)

    base_url = f"{config.control_plane_url}/v1"
    api_key = config.api_key

    # 0. Verify unknown model fails explicitly with 404
    req_unknown = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps({"model": "nonexistent/model", "messages": [{"role": "user", "content": "hi"}]}).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req_unknown, timeout=10):
            raise AssertionError("Expected 404 for unknown model")
    except urllib.error.HTTPError as err:
        assert err.code == 404, f"Expected 404, got {err.code}"
        print("✔ Verified unknown model returns explicit 404")

    # 1. Test GET /v1/models
    print("\n1. Testing GET /v1/models...")
    req_models = urllib.request.Request(
        f"{base_url}/models",
        headers={"Authorization": f"Bearer {api_key}"}
    )
    with urllib.request.urlopen(req_models, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        print(f"✔ Status: {resp.status}")
        models = data.get("data", [])
        model_ids = [m["id"] for m in models]
        print(f"✔ Available Models: {model_ids}")
        assert "openmodal-demo/echo-llm" in model_ids
        model_id = "openmodal-demo/echo-llm"

    # 2. Test POST /v1/chat/completions (Non-Streaming JSON)
    print(f"\n2. Testing POST /v1/chat/completions (Standard JSON) with {model_id}...")
    req_body = {
        "model": model_id,
        "messages": [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "How fast is serverless GPU cold start?"}
        ],
        "temperature": 0.7,
        "stream": False
    }
    req_json = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(req_body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json"
        },
        method="POST"
    )
    with urllib.request.urlopen(req_json, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        assert res["object"] == "chat.completion"
        choice = res["choices"][0]
        content = choice["message"]["content"]
        usage = res["usage"]
        print(f"✔ Completion ID: {res['id']}")
        print(f"✔ Response Message: {content}")
        print(f"✔ Tokens: {usage['prompt_tokens']} prompt + {usage['completion_tokens']} completion = {usage['total_tokens']} total")
        assert len(content) > 0

    # 3. Test POST /v1/chat/completions (Real-Time SSE Streaming)
    print(f"\n3. Testing POST /v1/chat/completions (SSE Stream) with {model_id}...")
    req_stream_body = {
        "model": model_id,
        "messages": [
            {"role": "user", "content": "Stream me an explanation of zero-copy shared memory."}
        ],
        "stream": True
    }
    req_stream = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(req_stream_body).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream"
        },
        method="POST"
    )

    streamed_chunks = []
    print("🌊 Stream: \033[32m", end="", flush=True)
    with urllib.request.urlopen(req_stream, timeout=30) as resp:
        assert "text/event-stream" in resp.headers.get("content-type", "")
        for line in resp:
            line_str = line.decode("utf-8").strip()
            if not line_str.startswith("data:"):
                continue
            payload = line_str[len("data:"):].strip()
            if payload == "[DONE]":
                break
            chunk = json.loads(payload)
            assert chunk["object"] == "chat.completion.chunk"
            delta = chunk["choices"][0].get("delta", {})
            token = delta.get("content", "")
            if token:
                print(token, end="", flush=True)
                streamed_chunks.append(token)
    print("\033[0m\n")

    assert len(streamed_chunks) >= 3, "Expected streaming tokens from inference gateway"
    print(f"✔ Streamed {len(streamed_chunks)} chunks successfully!")
    print("=" * 70)
    print("🎉 Example 45 passed successfully!\n")

if __name__ == "__main__":
    main()
