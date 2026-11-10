"""
Example 33: Multi-Tenant Organizations & Role-Based Access Control (RBAC)

Demonstrates enterprise multi-tenancy:
1. Creating distinct Organizations (openmodal org create)
2. Creating scoped API Keys with roles: 'admin', 'member', 'read_only'
3. Enforcing RBAC permissions (Read-only token allowed for status, rejected with 403 on task dispatch)
"""

import json
import urllib.request
import urllib.error
import openmodal

def api_call(path: str, token: str, method: str = "GET", data: dict = None):
    url = f"{openmodal.config.control_plane_url}{path}"
    headers = {
        "Authorization": f"Bearer {token}",
        "Content-Type": "application/json"
    }
    body = json.dumps(data).encode("utf-8") if data else None
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=5) as res:
        return json.loads(res.read().decode())

if __name__ == "__main__":
    print("=" * 70)
    print("🏢 OpenModal: Multi-Tenant Organizations & RBAC Verification")
    print("=" * 70)

    admin_token = openmodal.config.api_key

    # 1. Create a new organization
    print("👉 [Step 1] Creating new organization 'Robotics-Division'...")
    org_res = api_call("/v1/orgs", admin_token, method="POST", data={"name": "Robotics-Division"})
    org_id = org_res["org_id"]
    print(f"✔ Organization created: {org_res['name']} ({org_id})")

    # 2. Create scoped API keys
    print("\n👉 [Step 2] Creating 'member' and 'read_only' API keys...")
    member_key = api_call("/v1/keys", admin_token, method="POST", data={
        "name": "dev-engineer",
        "org_id": org_id,
        "role": "member"
    })
    member_token = member_key["token"]
    print(f"✔ Member Key created: {member_key['name']} -> Role: {member_key['role']}")

    readonly_key = api_call("/v1/keys", admin_token, method="POST", data={
        "name": "auditor",
        "org_id": org_id,
        "role": "read_only"
    })
    readonly_token = readonly_key["token"]
    print(f"✔ Read-Only Key created: {readonly_key['name']} -> Role: {readonly_key['role']}")

    # 3. Test read-only token: allowed to inspect orgs & status
    print("\n👉 [Step 3] Verifying read-only token can inspect status...")
    status_res = api_call("/v1/orgs", readonly_token)
    assert any(o["org_id"] == org_id for o in status_res["organizations"])
    print(f"✔ Read-only token successfully read organizations list!")

    # 4. Test read-only token: rejected with HTTP 403 on creating tasks
    print("\n👉 [Step 4] Verifying read-only token is rejected (HTTP 403) on task execution...")
    try:
        api_call("/v1/tasks", readonly_token, method="POST", data={
            "app_name": "test",
            "function_name": "fn",
            "image": "python:3.10-slim",
            "payload_b64": ""
        })
        raise AssertionError("Read-only token should have been rejected with HTTP 403!")
    except urllib.error.HTTPError as e:
        print(f"✔ Properly blocked with HTTP {e.code}: {e.read().decode().strip()}")
        assert e.code == 403

    # 5. Clean up created keys
    print("\n👉 [Step 5] Revoking temporary API keys...")
    api_call(f"/v1/keys/{member_key['key_id']}", admin_token, method="DELETE")
    api_call(f"/v1/keys/{readonly_key['key_id']}", admin_token, method="DELETE")
    print("✔ Keys revoked cleanly.")

    print("\n🎉 Example 33 (Multi-Tenancy & RBAC) PASSED successfully!")
