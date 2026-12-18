"""Behavioral tests covering Category 6: Networking and Web Services."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database  # noqa: E402
from control_plane.networking import (  # noqa: E402
    compute_domain_verification_token,
    generate_caddyfile,
    generate_traefik_dynamic_config,
)
from control_plane.routes.web_endpoints import (  # noqa: E402
    WebEndpointRegisterRequest,
    handle_asgi_websocket,
    list_web_endpoints,
    register_web_endpoint,
)
from control_plane.state import state  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class _FakeEndpointWS:
    def __init__(self):
        self.closed: list[tuple[int, str]] = []

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))


class NetworkingAndWebServicesTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        state.web_endpoints.clear()

    def test_ha_caddy_and_traefik_multi_upstream_and_acme_config(self):
        routes = [
            {
                "domain": "ai.example.com",
                "upstreams": ["10.0.1.10:8080", "10.0.1.11:8080"],
                "health_uri": "/health/ready",
            }
        ]
        caddy = generate_caddyfile(routes, acme_email="ops@example.com")
        self.assertIn("email ops@example.com", caddy)
        self.assertIn("reverse_proxy 10.0.1.10:8080 10.0.1.11:8080", caddy)
        self.assertIn("health_uri /health/ready", caddy)
        self.assertIn("lb_policy least_conn", caddy)
        self.assertIn("flush_interval -1", caddy)

        traefik = generate_traefik_dynamic_config(routes)
        servers = traefik["http"]["services"]["app-0"]["loadBalancer"]["servers"]
        self.assertEqual(servers, [{"url": "http://10.0.1.10:8080"}, {"url": "http://10.0.1.11:8080"}])
        self.assertEqual(traefik["http"]["routers"]["app-0"]["tls"]["certResolver"], "letsencrypt")

        t1 = compute_domain_verification_token("org-1", "AI.Example.com")
        t2 = compute_domain_verification_token("org-1", "ai.example.com")
        self.assertEqual(t1, t2)
        self.assertTrue(t1.startswith("fereld-domain-verification="))

    def test_http_asgi_and_websocket_endpoint_registration_and_isolation(self):
        org_a = Database.create_organization("net-org-a")["org_id"]
        org_b = Database.create_organization("net-org-b")["org_id"]
        auth_a = {"org_id": org_a, "role": "member"}
        auth_b = {"org_id": org_b, "role": "member"}

        reg_http = asyncio.run(
            register_web_endpoint(
                WebEndpointRegisterRequest(
                    app_name="web-svc",
                    function_name="api",
                    method="POST",
                    is_asgi=True,
                    image="python:3.10-slim",
                    payload_b64="ZHVtbXk=",
                    ports=[8080],
                ),
                auth=auth_a,
            )
        )
        self.assertEqual(reg_http["status"], "REGISTERED")
        self.assertIn("/web/web-svc/api", reg_http["endpoint_url"])
        self.assertTrue(reg_http["is_asgi"])

        listed_a = asyncio.run(list_web_endpoints(auth=auth_a))
        listed_b = asyncio.run(list_web_endpoints(auth=auth_b))
        self.assertEqual(len(listed_a["endpoints"]), 1)
        self.assertTrue(listed_a["endpoints"][0]["is_asgi"])
        self.assertEqual(listed_b["endpoints"], [])

        # Unknown WS endpoint fails closed with 4004
        ws = _FakeEndpointWS()
        asyncio.run(handle_asgi_websocket(ws, "web-svc", "missing-ws"))
        self.assertEqual(ws.closed[0][0], 4004)


if __name__ == "__main__":
    import unittest

    unittest.main()
