"""Create the case study's workspaces in a running AnythingLLM and load its documents."""
import argparse
import json
import os
import urllib.request
from pathlib import Path

DOCUMENTS = Path(__file__).resolve().parent / "documents"
SHOP = ["returns-2026", "shipping", "warranty"]
WORKSPACES = {
    "shop-release-1": SHOP,
    "shop-release-2": [*SHOP, "returns-2024"],
    "hr": ["salary-bands"],
}


def call(path, payload):
    request = urllib.request.Request(
        os.environ.get("ANYTHINGLLM_URL", "http://127.0.0.1:3001") + path, json.dumps(payload).encode(),
        {"Content-Type": "application/json", "Authorization": "Bearer " + os.environ["ANYTHINGLLM_API_KEY"]})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    for workspace, documents in WORKSPACES.items():
        call("/api/v1/workspace/new", {"name": workspace, "chatMode": "query", "openAiTemp": 0})
        for name in documents:
            result = call("/api/v1/document/raw-text", {
                "textContent": (DOCUMENTS / f"{name}.md").read_text(encoding="utf-8"),
                "metadata": {"title": name}, "addToWorkspaces": workspace})
            if not result.get("success"):
                raise SystemExit(f"Could not load {name}: {result.get('error')}")
        print(f"{workspace}: {', '.join(documents)}")


if __name__ == "__main__":
    main()
