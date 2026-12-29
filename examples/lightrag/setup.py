"""Load the case study's shop documents into a running, empty LightRAG."""
import argparse
import json
import os
import time
import urllib.request
from pathlib import Path

DOCUMENTS = Path(__file__).resolve().parents[1] / "anythingllm" / "documents"


def call(path, payload=None):
    request = urllib.request.Request(
        os.environ.get("LIGHTRAG_URL", "http://127.0.0.1:9621") + path, json.dumps(payload).encode() if payload else None,
        {"Content-Type": "application/json", "X-API-Key": os.environ["LIGHTRAG_API_KEY"]})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--release", type=int, choices=(1, 2), default=1, help="2 also loads the outdated returns policy")
    names = ["returns-2026", "shipping", "warranty"] + (["returns-2024"] if parser.parse_args().release == 2 else [])
    for name in names:
        track = call("/documents/text", {"text": (DOCUMENTS / f"{name}.md").read_text(encoding="utf-8"), "file_source": f"{name}.md"})["track_id"]
        for _ in range(600):
            states = {str(d["status"]).lower() for d in call(f"/documents/track_status/{track}")["documents"]}
            if states and states <= {"processed", "failed"}:
                break
            time.sleep(1)
        if states != {"processed"}:
            raise SystemExit(f"LightRAG did not finish {name}: {states}")
        print(f"Loaded {name}", flush=True)


if __name__ == "__main__":
    main()
