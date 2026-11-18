"""
Example 46: Automated Metered Billing & Stripe Credit Wallet Engine.
Demonstrates multi-tenant cloud wallet balances, automated micro-metering deductions,
Stripe-compatible webhook credit recharging, and 402 Insufficient Quota enforcement.
"""
import time
import json
import uuid
import urllib.request
import urllib.error
import openmodal
from openmodal.config import config

app = openmodal.App(name="billing-demo-app")


@app.llm(model="openmodal-billing/test-llm", engine="custom", gpu=False)
def serve_billing_test(prompt: str):
    return f"Billed completion: {prompt}"


def api_call(path: str, method: str = "GET", data: dict = None, api_key: str = None):
    base_url = config.control_plane_url
    token = api_key or config.api_key
    url = f"{base_url}{path}"
    headers = {"Authorization": f"Bearer {token}"}
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=10) as resp:
        return json.loads(resp.read().decode("utf-8"))

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 46: Automated Metered Billing & Stripe Wallet")
    print("=" * 70)

    # 1. Fetch current default-org wallet
    print("\n1. Fetching wallet balance for default-org...")
    res = api_call("/v1/billing/wallet")
    initial_balance = res["wallet"]["balance_usd"]
    print(f"✔ Initial Balance: ${initial_balance:.4f} USD")

    # 2. Add credits via top-up
    print("\n2. Performing manual credit top-up (+$15.00 USD)...")
    topup_res = api_call("/v1/billing/topup", method="POST", data={"amount_usd": 15.0, "org_id": "default-org"})
    new_balance = topup_res["new_balance_usd"]
    print(f"✔ Topup Status: {topup_res['status']} | Added: ${topup_res['added_usd']:.2f} | Balance: ${new_balance:.4f}")
    assert round(new_balance - initial_balance, 2) == 15.0

    # 3. Test Stripe Webhook Recharging
    print("\n3. Testing Stripe Webhook (checkout.session.completed for $25.00)...")
    stripe_event = {
        "id": "evt_test_stripe_webhook_123",
        "type": "checkout.session.completed",
        "data": {
            "object": {
                "amount": 2500,  # 2500 cents = $25.00
                "currency": "usd",
                "customer_email": "developer@openmodal.com",
                "client_reference_id": "default-org"
            }
        }
    }
    stripe_res = api_call("/v1/billing/webhook/stripe", method="POST", data=stripe_event)
    print(f"✔ Stripe Webhook Response: {stripe_res}")
    assert stripe_res["credited_usd"] == 25.0

    # Check updated balance
    res_after_stripe = api_call("/v1/billing/wallet")
    balance_after_stripe = res_after_stripe["wallet"]["balance_usd"]
    print(f"✔ Balance after Stripe recharge: ${balance_after_stripe:.4f} USD")
    assert round(balance_after_stripe - new_balance, 2) == 25.0

    # 4. Check Transaction Ledger
    print("\n4. Checking transaction audit ledger...")
    txs = api_call("/v1/billing/transactions?limit=5")
    print(f"✔ Retrieved {len(txs['transactions'])} transactions:")
    for tx in txs["transactions"][:3]:
        print(f"   • [{tx['type']}] ${tx['amount_usd']:.4f} USD: {tx['description']}")
    assert len(txs["transactions"]) >= 2

    # 5. Test 402 Insufficient Balance Gate on Broke Tenant
    broke_org = f"tenant-zero-balance-{uuid.uuid4().hex[:8]}"
    print(f"\n5. Testing 402 Payment Required for tenant with zero balance ({broke_org})...")
    # Verify broke_org has 0 balance (new tenant starts at 0 unless initialized)
    # Let's ensure tenant-zero-balance has 0
    # Make request to chat completions as broke tenant
    # Create an API key for broke_org and register a tenant-owned test model
    key_res = api_call("/v1/keys", method="POST", data={"name": "broke-key", "org_id": broke_org, "role": "member"})
    broke_token = key_res["token"]
    print(f"✔ Generated API key for {broke_org}: {broke_token}")

    import base64
    import cloudpickle

    tenant_model = f"openmodal-billing/tenant-llm-{broke_org[-6:]}"

    def _tenant_llm(prompt: str):
        return f"Billed completion: {prompt}"

    tenant_payload = base64.b64encode(
        cloudpickle.dumps({"func": _tenant_llm, "args": (), "kwargs": {}, "name": "_tenant_llm"})
    ).decode("utf-8")
    api_call(
        "/v1/llm/register",
        method="POST",
        data={
            "model_id": tenant_model,
            "app_name": "billing-demo-app",
            "function_name": "_tenant_llm",
            "engine": "custom",
            "payload_b64": tenant_payload,
            "gpu": False,
        },
        api_key=broke_token,
    )

    req_body = {
        "model": tenant_model,
        "messages": [{"role": "user", "content": "Will this fail with 402?"}]
    }
    req_url = f"{config.control_plane_url}/v1/chat/completions"
    req = urllib.request.Request(
        req_url,
        data=json.dumps(req_body).encode("utf-8"),
        headers={"Authorization": f"Bearer {broke_token}", "Content-Type": "application/json"},
        method="POST"
    )

    caught_402 = False
    try:
        with urllib.request.urlopen(req, timeout=5) as r:
            pass
    except urllib.error.HTTPError as err:
        if err.code == 402:
            caught_402 = True
            err_data = json.loads(err.read().decode("utf-8"))
            print(f"✔ Successfully caught HTTP 402 Payment Required: {err_data['detail']['error']['message']}")
    assert caught_402, "Expected 402 Payment Required for tenant with $0 balance"

    # 6. Top up the broke tenant and verify it now succeeds
    print(f"\n6. Recharging {broke_org} with $5.00 USD and retrying...")
    api_call("/v1/billing/topup", method="POST", data={"amount_usd": 5.0, "org_id": broke_org}, api_key=broke_token)
    with urllib.request.urlopen(req, timeout=30) as r:
        assert r.status == 200
        success_data = json.loads(r.read().decode("utf-8"))
        print(f"✔ Completion succeeded post-topup! ID: {success_data['id']}")

    print("=" * 70)
    print("🎉 Example 46 passed successfully!\n")

if __name__ == "__main__":
    main()
