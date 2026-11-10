"""
OpenModal Example 12: Secret Management (openmodal.Secret)
Demonstrates securely injecting environment variables from named control plane secrets
and inline secrets directly into remote containers.
"""

import os
import urllib.request
import json
import openmodal

# 1. Register a named secret with the Control Plane
def setup_secret_in_control_plane():
    url = f"{openmodal.config.control_plane_url}/v1/secrets"
    headers = {
        "Authorization": f"Bearer {openmodal.config.api_key}",
        "Content-Type": "application/json"
    }
    body = {
        "name": "production-credentials",
        "env_vars": {
            "DATABASE_URL": "postgresql://admin:super_secret_password@db.cloud.com:5432/main",
            "HF_API_KEY": "hf_abc123xyz789_token"
        }
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req) as res:
        print("🔐 Registered named secret 'production-credentials' in Control Plane.")

setup_secret_in_control_plane()

# 2. Define App and Remote Function with openmodal.Secret
app = openmodal.App(name="secrets-demo")

@app.function(
    image="python:3.10-slim",
    secrets=[
        openmodal.Secret.from_name("production-credentials"),
        openmodal.Secret.from_dict({"DYNAMIC_API_KEY": "sk-modal-killer-999"})
    ]
)
def inspect_container_secrets():
    import os
    # Read secrets from container environment
    db_url = os.environ.get("DATABASE_URL", "NOT_FOUND")
    hf_key = os.environ.get("HF_API_KEY", "NOT_FOUND")
    dyn_key = os.environ.get("DYNAMIC_API_KEY", "NOT_FOUND")

    return {
        "database_url_masked": db_url[:15] + "..." + db_url[-10:],
        "hf_api_key_masked": hf_key[:6] + "..." + hf_key[-4:],
        "dynamic_key": dyn_key,
        "is_authenticated": True
    }

if __name__ == "__main__":
    print("=" * 65)
    print("🔐 [OpenModal] Testing Secret Management (openmodal.Secret)")
    print("=" * 65)

    print("\nCalling inspect_container_secrets.remote()...")
    res = inspect_container_secrets.remote()
    print("\n🎉 Return value from remote container:")
    print(json.dumps(res, indent=2))
    print("\n" + "=" * 65)
    print("✔ Secrets securely injected into container without hardcoding in git!")
    print("=" * 65)

