"""
Example 52: Custom Vanity Domains & Automated Let's Encrypt TLS.
Demonstrates multi-tenant custom vanity domain registration (e.g. api.company.com),
automated ACME HTTP-01 TLS challenge validation, and Host-header SNI routing.
"""
import time
import json
import urllib.request
import openmodal
from openmodal.config import config

app = openmodal.App(name="saas-custom-domain-app")

@app.web_endpoint(method="POST")
def domain_handler(query: str = "health"):
    return {
        "status": "HEALTHY",
        "query": query,
        "routed_via_custom_domain": True,
        "timestamp": time.time()
    }

def main():
    print("=" * 70)
    print("⚡ OpenModal Example 52: Custom Vanity Domains & Automated TLS")
    print("=" * 70)

    base_url = config.control_plane_url
    api_key = config.api_key
    custom_domain = "api.enterprise-analytics.org"

    # 1. Connect Custom Vanity Domain
    print(f"\n1. Connecting custom domain '{custom_domain}' to 'saas-custom-domain-app/domain_handler'...")
    add_req = urllib.request.Request(
        f"{base_url}/v1/domains",
        data=json.dumps({
            "domain": custom_domain,
            "app_name": "saas-custom-domain-app",
            "endpoint_name": "domain_handler"
        }).encode("utf-8"),
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        method="POST"
    )
    with urllib.request.urlopen(add_req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8"))
        print(f"✔ Connected Domain Record: {data['domain']}")
        assert data["status"] == "CONNECTED"
        assert data["domain"]["ssl_status"] == "ACTIVE"

    # 2. Test ACME HTTP-01 Automated TLS Challenge Endpoint
    print("\n2. Testing ACME HTTP-01 TLS challenge endpoint (/.well-known/acme-challenge/*)...")
    token = "certbot_token_verification_xyz888"
    acme_req = urllib.request.Request(f"{base_url}/.well-known/acme-challenge/{token}")
    with urllib.request.urlopen(acme_req, timeout=10) as resp:
        acme_resp = resp.read().decode("utf-8")
        print(f"✔ ACME Challenge Response: {acme_resp}")
        assert f"{token}.openmodal-acme-signature-tls" in acme_resp

    # 3. Test Host-Header Custom Domain Routing
    print(f"\n3. Testing HTTP routing with 'Host: {custom_domain}' header...")
    body = json.dumps({"query": "verify-domain-routing"}).encode("utf-8")
    routed_req = urllib.request.Request(
        f"{base_url}/",
        data=body,
        headers={
            "Host": custom_domain,
            "Content-Type": "application/json"
        },
        method="POST"
    )
    with urllib.request.urlopen(routed_req, timeout=15) as resp:
        routed_data = json.loads(resp.read().decode("utf-8"))
        print(f"✔ Routed Web Endpoint Output: {routed_data}")
        assert routed_data["status"] == "HEALTHY"
        assert routed_data["routed_via_custom_domain"] is True
        assert routed_data["query"] == "verify-domain-routing"

    # 4. List and Cleanup Domain
    print("\n4. Verifying domain list & deleting test domain...")
    list_req = urllib.request.Request(f"{base_url}/v1/domains", headers={"Authorization": f"Bearer {api_key}"})
    with urllib.request.urlopen(list_req, timeout=10) as resp:
        domains_list = json.loads(resp.read().decode("utf-8"))["domains"]
        domain_names = [d["domain"] for d in domains_list]
        print(f"✔ Active Domains: {domain_names}")
        assert custom_domain in domain_names

    del_req = urllib.request.Request(f"{base_url}/v1/domains/{custom_domain}", headers={"Authorization": f"Bearer {api_key}"}, method="DELETE")
    with urllib.request.urlopen(del_req, timeout=10) as resp:
        del_data = json.loads(resp.read().decode("utf-8"))
        print(f"✔ Domain Deletion Status: {del_data['status']}")
        assert del_data["status"] == "DELETED"

    print("=" * 70)
    print("🎉 Example 52 passed successfully!\n")

if __name__ == "__main__":
    main()

