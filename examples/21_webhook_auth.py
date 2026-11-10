"""
Example 21: Scale-to-Zero Webhook Authentication (auth=True)

Demonstrates securing serverless HTTP webhooks with Bearer token authentication:
1. Public endpoint (@app.web_endpoint(auth=False)) allows unrestricted access.
2. Protected endpoint (@app.web_endpoint(auth=True)) enforces Bearer token validation.
"""

import json
import urllib.request
import urllib.error
import openmodal

app = openmodal.App(name="auth-demo")

@app.web_endpoint(method="POST", auth=False)
def public_api(data: dict) -> dict:
    return {"message": "Welcome! This is a public webhook.", "data": data}

@app.web_endpoint(method="POST", auth=True)
def protected_api(data: dict) -> dict:
    return {"message": "Authenticated! Access granted to protected resource.", "data": data}

def main():
    print("=" * 60)
    print("🔐 OpenModal: Webhook Authentication & Bearer Protection")
    print("=" * 60)

    base_url = openmodal.config.control_plane_url
    public_url = f"{base_url}/web/auth-demo/public_api"
    protected_url = f"{base_url}/web/auth-demo/protected_api"

    # 1. Test public endpoint
    print(f"\n[Test 1] Calling public endpoint: {public_url}...")
    req = urllib.request.Request(
        public_url,
        data=json.dumps({"user": "guest"}).encode(),
        headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(req, timeout=10) as res:
        pub_res = json.loads(res.read().decode())
        print(f"✔ Public endpoint response: {pub_res['message']}")
        assert pub_res["data"]["user"] == "guest"

    # 2. Test protected endpoint without auth header (Expect 401)
    print(f"\n[Test 2] Calling protected endpoint WITHOUT auth header (Expect 401)...")
    req = urllib.request.Request(
        protected_url,
        data=json.dumps({"action": "secret_task"}).encode(),
        headers={"Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as res:
            raise AssertionError("Protected endpoint should have rejected unauthorized request!")
    except urllib.error.HTTPError as e:
        print(f"✔ Successfully rejected with HTTP {e.code}: {e.read().decode().strip()}")
        assert e.code == 401

    # 3. Test protected endpoint WITH valid Bearer token (Expect 200)
    print(f"\n[Test 3] Calling protected endpoint WITH Bearer token (Expect 200)...")
    req = urllib.request.Request(
        protected_url,
        data=json.dumps({"action": "secret_task"}).encode(),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {openmodal.config.api_key}"
        }
    )
    with urllib.request.urlopen(req, timeout=10) as res:
        prot_res = json.loads(res.read().decode())
        print(f"✔ Protected endpoint response: {prot_res['message']}")
        assert prot_res["data"]["action"] == "secret_task"

    print("\n🎉 Webhook Authentication verified successfully!")

if __name__ == "__main__":
    main()

