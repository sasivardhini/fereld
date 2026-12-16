"""
Fereld Example 12: Secret Management (fereld.Secret)
Demonstrates securely injecting environment variables from named control plane secrets
and inline secrets directly into remote containers.
"""

import os
import secrets
import urllib.request
import json
import fereld

# Demo-only placeholder values. Nothing here is a real credential: set FERELD_DEMO_SECRET_VALUE to
# inject your own value, otherwise a random throwaway value is generated for this run.
DEMO_SECRET_VALUE = os.getenv("FERELD_DEMO_SECRET_VALUE") or f"demo-placeholder-{secrets.token_hex(4)}"

# 1. Register a named secret with the Control Plane
def setup_secret_in_control_plane():
    url = f"{fereld.config.control_plane_url}/v1/secrets"
    headers = {
        "Authorization": f"Bearer {fereld.config.api_key}",
        "Content-Type": "application/json"
    }
    body = {
        "name": "production-credentials",
        "env_vars": {
            "DATABASE_URL": "postgresql://demo-user:demo-password@db.example.invalid:5432/demo",
            "HF_API_KEY": "placeholder-not-a-real-token"
        }
    }
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    with urllib.request.urlopen(req) as res:
        print("Registered named secret 'production-credentials' in Control Plane.")

setup_secret_in_control_plane()

# 2. Define App and Remote Function with fereld.Secret
app = fereld.App(name="secrets-demo")

@app.function(
    image="python:3.10-slim",
    secrets=[
        fereld.Secret.from_name("production-credentials"),
        fereld.Secret.from_dict({"DYNAMIC_API_KEY": DEMO_SECRET_VALUE})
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
        "dynamic_key_masked": dyn_key[:5] + "..." + dyn_key[-2:],
        "is_authenticated": True
    }

if __name__ == "__main__":
    print("=" * 65)
    print("[Fereld] Testing Secret Management (fereld.Secret)")
    print("=" * 65)

    print("\nCalling inspect_container_secrets.remote()...")
    res = inspect_container_secrets.remote()
    print("\nReturn value from remote container:")
    print(json.dumps(res, indent=2))
    print("\n" + "=" * 65)
    print("Secrets securely injected into container without hardcoding in git!")
    print("=" * 65)

