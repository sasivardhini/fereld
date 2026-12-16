"""Talks to the stack's Ollama server directly: a smoke test for the inference service.

Usage:
    python chat.py "Say hello in five words."

Environment:
    OLLAMA_URL  default http://127.0.0.1:11434 (the port in fereld.yaml)
    CHAT_MODEL  default qwen2.5:0.5b
"""
import json
import os
import sys
import time
import urllib.error
import urllib.request

DEFAULT_OLLAMA_URL = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen2.5:0.5b"


def build_chat_payload(model: str, prompt: str, system: str = "You are a concise assistant.") -> dict:
    if not prompt.strip():
        raise ValueError("prompt must not be empty")
    return {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "stream": False,
        "options": {"temperature": 0},
    }


def parse_chat_response(data: dict) -> str:
    content = (data.get("message") or {}).get("content")
    if content is None:
        raise RuntimeError(f"unexpected Ollama response: {str(data)[:200]}")
    return content.strip()


def chat(base_url: str, model: str, prompt: str, timeout: float = 120.0) -> str:
    req = urllib.request.Request(
        f"{base_url.rstrip('/')}/api/chat",
        data=json.dumps(build_chat_payload(model, prompt)).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return parse_chat_response(json.loads(res.read().decode("utf-8")))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Ollama returned HTTP {exc.code}: {exc.read().decode(errors='replace')[:300]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Cannot reach Ollama at {base_url}: {exc.reason}") from exc


def main(argv=None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    prompt = " ".join(argv) or "Say hello in five words."
    base_url = os.getenv("OLLAMA_URL", DEFAULT_OLLAMA_URL)
    model = os.getenv("CHAT_MODEL", DEFAULT_MODEL)
    t0 = time.perf_counter()
    reply = chat(base_url, model, prompt)
    print(json.dumps({"ollama": base_url, "model": model, "reply": reply,
                      "seconds": round(time.perf_counter() - t0, 2)}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
