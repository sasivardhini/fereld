"""Create the case study's knowledge bases and a support user in a new Open WebUI, and print the suite's settings."""
import argparse
import json
import os
import secrets
import time
import urllib.request
from pathlib import Path

DOCUMENTS = Path(__file__).resolve().parents[1] / "anythingllm" / "documents"
SHOP = ["returns-2026", "shipping", "warranty"]
URL = os.environ.get("OPEN_WEBUI_URL", "http://127.0.0.1:3000")


def call(path, payload=None, token="", body=None, content_type="application/json"):
    data = body if body is not None else json.dumps(payload).encode() if payload is not None else None
    request = urllib.request.Request(URL + path, data, {"Content-Type": content_type, "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=120) as response:
        return json.load(response)


def upload(name, token):
    boundary = secrets.token_hex(16)
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}.md"\r\n'
            f"Content-Type: text/markdown\r\n\r\n{(DOCUMENTS / f'{name}.md').read_text(encoding='utf-8')}\r\n--{boundary}--\r\n")
    file_id = call("/api/v1/files/", token=token, body=body.encode(), content_type=f"multipart/form-data; boundary={boundary}")["id"]
    for _ in range(120):
        status = call(f"/api/v1/files/{file_id}/process/status", token=token)["status"]
        if status == "completed":
            return file_id
        if status == "failed":
            break
        time.sleep(1)
    raise SystemExit(f"Open WebUI could not process {name}")


def main():
    argparse.ArgumentParser(description=__doc__).parse_args()
    password = os.environ["OPEN_WEBUI_PASSWORD"]
    # The first account of a new Open WebUI becomes its administrator.
    admin = call("/api/v1/auths/signup", {"name": "Admin", "email": "admin@example.com", "password": password})["token"]
    support = call("/api/v1/auths/add", {"name": "Support", "email": "support@example.com", "password": password, "role": "user"}, admin)
    read = [{"principal_type": "user", "principal_id": support["id"], "permission": "read"}]
    for variable, documents, grants in (("SHOP_1", SHOP, read), ("SHOP_2", [*SHOP, "returns-2024"], read), ("HR", ["salary-bands"], [])):
        base = call("/api/v1/knowledge/create", {"name": variable, "description": variable, "access_grants": grants}, admin)["id"]
        for name in documents:
            call(f"/api/v1/knowledge/{base}/file/add", {"file_id": upload(name, admin)}, admin)
        print(f"export {variable}={base}")
    # A sign-in ends after a few minutes, an API key does not.
    signed_in = call("/api/v1/auths/signin", {"email": "support@example.com", "password": password})
    print(f"export SUPPORT_TOKEN={call('/api/v1/auths/api_key', {}, signed_in['token'])['api_key']}")


if __name__ == "__main__":
    main()
