"""
Example 50: Multi-Tenant Dynamic LoRA Adapter Swapping (@app.lora).
Demonstrates zero-VRAM-duplication LoRA adapter registration and instant
per-request adapter swapping on top of a continuous batching base model.
"""
import time
import json
import urllib.request
import openmodal
from openmodal.config import config

app = openmodal.App(name="lora-serving-app")


@app.llm(model="meta-llama/Meta-Llama-3-8B-Instruct", engine="custom", gpu=False)
def serve_base_llama(prompt: str, lora_adapter: str = None, lora_path: str = ""):
    adapter_tag = lora_adapter or "base"
    return f"[{adapter_tag} @ {lora_path or 'base'}] response for: {prompt}"


# 1. Define Dynamic LoRA Adapters on top of base model
@app.lora(base_model="meta-llama/Meta-Llama-3-8B-Instruct", adapter_name="finance-lora-v1", path="checkpoints/finance_adapter")
def serve_finance(prompt: str):
    return f"Finance response for: {prompt}"

@app.lora(base_model="meta-llama/Meta-Llama-3-8B-Instruct", adapter_name="medical-lora-v2", path="checkpoints/medical_adapter")
def serve_medical(prompt: str):
    return f"Medical response for: {prompt}"

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 50: Multi-Tenant Dynamic LoRA Adapter Swapping")
    print("=" * 70)

    base_url = f"{config.control_plane_url}/v1"
    api_key = config.api_key

    # 1. Verify LoRA Adapters List Endpoint
    print("\n1. Querying registered LoRA adapters from control plane...")
    req_lora = urllib.request.Request(
        f"{base_url}/lora",
        headers={"Authorization": f"Bearer {api_key}"}
    )
    with urllib.request.urlopen(req_lora, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        adapters = [a["adapter_id"] for a in data.get("adapters", [])]
        print(f"✔ Registered LoRA Adapters: {adapters}")
        assert "finance-lora-v1" in adapters
        assert "medical-lora-v2" in adapters

    # 2. Invoke Gateway with finance-lora-v1
    print("\n2. Invoking OpenAI gateway targeting base model with dynamic 'finance-lora-v1'...")
    req_body_fin = {
        "model": "meta-llama/Meta-Llama-3-8B-Instruct",
        "lora_adapter": "finance-lora-v1",
        "messages": [
            {"role": "user", "content": "Analyze quarterly EBITDA margin growth."}
        ],
        "stream": False
    }
    req_fin = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(req_body_fin).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req_fin, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        content = res["choices"][0]["message"]["content"]
        print(f"✔ Finance LoRA Response: {content}")
        assert "finance-lora-v1" in content

    # 3. Hot-Swap to medical-lora-v2 on same base model
    print("\n3. Hot-swapping to 'medical-lora-v2' (Zero base weight reloading)...")
    req_body_med = {
        "model": "meta-llama/Meta-Llama-3-8B-Instruct",
        "lora_adapter": "medical-lora-v2",
        "messages": [
            {"role": "user", "content": "Explain mechanisms of action for monoclonal antibodies."}
        ],
        "stream": False
    }
    req_med = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(req_body_med).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(req_med, timeout=30) as resp:
        res = json.loads(resp.read().decode("utf-8"))
        content = res["choices"][0]["message"]["content"]
        print(f"✔ Medical LoRA Response: {content}")
        assert "medical-lora-v2" in content

    # 4. Stream tokens with dynamic LoRA
    print("\n4. Streaming response tokens with dynamic LoRA adapter...")
    req_body_stream = {
        "model": "meta-llama/Meta-Llama-3-8B-Instruct",
        "lora_adapter": "finance-lora-v1",
        "messages": [{"role": "user", "content": "Stream market summary."}],
        "stream": True
    }
    req_stream = urllib.request.Request(
        f"{base_url}/chat/completions",
        data=json.dumps(req_body_stream).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST"
    )
    streamed = []
    with urllib.request.urlopen(req_stream, timeout=30) as resp:
        for line in resp:
            line_str = line.decode("utf-8").strip()
            if not line_str.startswith("data:") or line_str.endswith("[DONE]"):
                continue
            chunk = json.loads(line_str[len("data:"):].strip())
            tok = chunk["choices"][0].get("delta", {}).get("content", "")
            if tok:
                streamed.append(tok)
    assert len(streamed) >= 3
    print(f"✔ Streamed {len(streamed)} chunks with dynamic LoRA successfully!")

    print("=" * 70)
    print("🎉 Example 50 passed successfully!\n")

if __name__ == "__main__":
    main()

