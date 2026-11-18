"""
Example 47: Continuous Batching Native LLM Engine (@app.llm).
Demonstrates high-throughput vLLM / continuous batching model definition and automatic
registration into OpenModal's OpenAI-compatible gateway (/v1/chat/completions).
"""
import os
import time
import json
import urllib.request
import openmodal
from openmodal.config import config

app = openmodal.App(name="llm-cluster-app")

@app.llm(
    model="deepseek-ai/DeepSeek-V3",
    engine="vllm",
    context_length=32768,
    gpu=os.environ.get("OPENMODAL_LLM_GPU", "") or False,
)
def serve_deepseek(prompt: str, temperature: float = 0.7):
    """Native LLM inference handler running on continuous batching engine."""
    return f"deepseek-ai/DeepSeek-V3 served prompt: '{prompt}' with continuous batching at temperature {temperature}"

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 47: Continuous Batching Native LLM Engine (@app.llm)")
    print("=" * 70)

    base_url = f"{config.control_plane_url}/v1"
    api_key = config.api_key

    # 1. Verify model is registered in /v1/models
    print("\n1. Verifying registered models via OpenAI-compatible GET /v1/models...")
    req_models = urllib.request.Request(
        f"{base_url}/models",
        headers={"Authorization": f"Bearer {api_key}"}
    )
    with urllib.request.urlopen(req_models, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        models = [m["id"] for m in data.get("data", [])]
        print(f"✔ Available Models: {models}")
        assert "deepseek-ai/DeepSeek-V3" in models, "Expected registered DeepSeek model in /v1/models"

    # 2. Invoke via OpenAI Gateway (/v1/chat/completions)
    print("\n2. Routing chat completion via OpenAI gateway for DeepSeek-V3...")
    req_body = {
        "model": "deepseek-ai/DeepSeek-V3",
        "messages": [
            {"role": "system", "content": "You are DeepSeek-V3."},
            {"role": "user", "content": "How does continuous batching maximize GPU memory throughput?"}
        ],
        "temperature": 0.2,
        "stream": False
    }
    req = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(req_body).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        assert res["object"] == "chat.completion"
        assert res["model"] == "deepseek-ai/DeepSeek-V3"
        content = res["choices"][0]["message"]["content"]
        print(f"✔ Gateway Response: {content}")
        assert "deepseek-ai/DeepSeek-V3" in content

    # 3. Stream tokens from the model
    print("\n3. Testing streaming token generation from DeepSeek-V3...")
    req_stream_body = {
        "model": "deepseek-ai/DeepSeek-V3",
        "messages": [{"role": "user", "content": "Explain PagedAttention."}],
        "stream": True
    }
    req_stream = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(req_stream_body).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST"
    )
    streamed = []
    print("🌊 Stream: \033[36m", end="", flush=True)
    with urllib.request.urlopen(req_stream, timeout=30) as resp:
        for line in resp:
            line_str = line.decode("utf-8").strip()
            if not line_str.startswith("data:"):
                continue
            payload = line_str[len("data:"):].strip()
            if payload == "[DONE]":
                break
            chunk = json.loads(payload)
            token = chunk["choices"][0].get("delta", {}).get("content", "")
            if token:
                print(token, end="", flush=True)
                streamed.append(token)
    print("\033[0m\n")
    assert len(streamed) >= 3

    print("=" * 70)
    print("🎉 Example 47 passed successfully!\n")

if __name__ == "__main__":
    main()
