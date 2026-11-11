"""
Example 40: Streaming Server-Sent Events (SSE) Web Endpoint.
Demonstrates token-by-token LLM streaming inference over HTTP with zero buffering.
"""
import time
import json
import urllib.request
import openmodal

app = openmodal.App(name="streaming-app")

@app.web_endpoint(method="POST", stream=True)
def stream_llm_inference(prompt: str = "Explain quantum computing"):
    """Simulates an LLM token-by-token generation pipeline."""
    tokens = [
        "OpenModal", " ", "v1.4.0", " ", "provides", " ",
        "real-time", " ", "server-sent", " ", "events", " ",
        "(SSE)", " ", "streaming", " ", "for", " ",
        "frontier", " ", "LLM", " ", "inference!"
    ]
    for token in tokens:
        time.sleep(0.04)  # Simulate generation latency
        yield {"token": token, "timestamp": time.time()}

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 40: Real-Time Token Streaming Web Endpoint (SSE)")
    print("=" * 70)

    endpoint_url = "http://localhost:8080/web/streaming-app/stream_llm_inference"
    req_body = json.dumps({"prompt": "Hello OpenModal"}).encode("utf-8")
    req = urllib.request.Request(
        endpoint_url,
        data=req_body,
        headers={
            "Content-Type": "application/json",
            "Accept": "text/event-stream"
        },
        method="POST"
    )

    print(f"📡 Sending request to: \033[36m{endpoint_url}\033[0m")
    print("🌊 Stream received: \033[32m", end="", flush=True)

    streamed_tokens = []
    start_time = time.time()
    first_token_time = None

    with urllib.request.urlopen(req, timeout=15) as response:
        assert "text/event-stream" in response.headers.get("content-type", "")
        for line in response:
            line_str = line.decode("utf-8").strip()
            if not line_str.startswith("data:"):
                continue

            payload_str = line_str[len("data:"):].strip()
            if payload_str == "[DONE]":
                break

            data = json.loads(payload_str)
            token = data.get("token") or data.get("text", "")
            if first_token_time is None:
                first_token_time = time.time()

            print(token, end="", flush=True)
            streamed_tokens.append(token)

    total_time = time.time() - start_time
    ttft_ms = (first_token_time - start_time) * 1000 if first_token_time else 0.0

    print("\033[0m\n")
    print(f"✔ Stream completed in {total_time:.2f}s ({len(streamed_tokens)} tokens)")
    print(f"⚡ Time to First Token (TTFT): {ttft_ms:.1f}ms")
    assert len(streamed_tokens) > 10, "Expected multiple streamed tokens"
    print("=" * 70)
    print("🎉 Example 40 passed successfully!\n")

if __name__ == "__main__":
    main()
