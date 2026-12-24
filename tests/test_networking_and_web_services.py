"""Gateway configuration and web endpoint isolation tests."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database  # noqa: E402
from control_plane.gpu_manager import GPUInventoryManager  # noqa: E402
from control_plane.main import CustomDomainMiddleware  # noqa: E402
from control_plane.networking import (  # noqa: E402
    compute_domain_verification_token,
    generate_caddyfile,
    generate_traefik_dynamic_config,
)
from control_plane.routes.apps import stop_app  # noqa: E402
from control_plane.routes.dashboard import get_system_status  # noqa: E402
from control_plane.routes.platform import list_gpus  # noqa: E402
from control_plane.routes.web_endpoints import (  # noqa: E402
    WebEndpointRegisterRequest,
    handle_asgi_websocket,
    list_web_endpoints,
    register_web_endpoint,
)
from control_plane.state import WebEndpointRecord, WorkerInfo, state  # noqa: E402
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
        self.assertEqual(f"/web/@{org_a}/web-svc/api", reg_http["endpoint_url"])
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

    def test_organizations_can_use_the_same_endpoint_names(self):
        org_a, org_b = (Database.create_organization(name)["org_id"] for name in ("same-a", "same-b"))

        def register(org, image):
            body = WebEndpointRegisterRequest(app_name="api", function_name="run", image=image, payload_b64="eA==")
            return asyncio.run(register_web_endpoint(body, auth={"org_id": org, "role": "member"}))["endpoint_url"]

        def image_at(*path):
            endpoint, rest = state.find_web_endpoint(*path)
            return endpoint and endpoint.image, rest

        self.assertEqual(register(org_a, "a1"), f"/web/@{org_a}/api/run")
        self.assertEqual(register(org_b, "b1"), f"/web/@{org_b}/api/run")
        register(org_a, "a2")
        for reloaded in (False, True):
            if reloaded:
                state.web_endpoints.clear()
                for row in Database.load_endpoints():
                    endpoint = WebEndpointRecord(**row)
                    state.web_endpoints[endpoint.key] = endpoint
            self.assertEqual(image_at(f"@{org_a}", "api", "run/v1/x"), ("a2", "v1/x"))
            self.assertEqual(image_at(f"@{org_b}", "api", "run"), ("b1", ""))
            # A link from before paths named the organization stays with whoever registered first.
            self.assertEqual(image_at("api", "run", "v1/x"), ("a2", "v1/x"))
            self.assertIsNone(image_at("@org-none", "api", "run")[0])

        self.assertEqual(register("default-org", "d1"), "/web/api/run")
        self.assertEqual(image_at("api", "run"), ("d1", ""))

        Database.increment_endpoint_invocations(f"{org_b}/api/run")
        counts = {row["org_id"]: row["total_invocations"] for row in Database.load_endpoints()}
        self.assertEqual(counts, {org_a: 0, org_b: 1, "default-org": 0})

        stopped = asyncio.run(stop_app("api", auth={"org_id": org_a, "role": "admin"}))
        self.assertEqual(stopped["removed_endpoints"], ["api/run"])
        self.assertIsNone(image_at(f"@{org_a}", "api", "run")[0])
        self.assertEqual(image_at(f"@{org_b}", "api", "run"), ("b1", ""))
        with self.assertRaises(HTTPException) as raised:
            asyncio.run(register_web_endpoint(
                WebEndpointRegisterRequest(app_name=f"@{org_b}", function_name="api", image="x", payload_b64="eA=="),
                auth={"org_id": org_a, "role": "member"},
            ))
        self.assertEqual(raised.exception.status_code, 400)

    def test_custom_domain_reaches_only_its_own_organization(self):
        seen = []

        async def inner(scope, receive, send):
            seen.append(scope["path"])

        domain = {"org_id": "org-1", "app_name": "api", "endpoint_name": "run"}
        with patch("control_plane.main.Database.get_custom_domain", return_value=domain):
            scope = {"type": "http", "path": "/v1/x", "headers": [(b"host", b"api.example.com")]}
            asyncio.run(CustomDomainMiddleware(inner)(scope, None, None))
        self.assertEqual(seen, ["/web/@org-1/api/run/v1/x"])

    def test_shared_worker_details_are_for_the_operator(self):
        gpu = {"uuid": "GPU-1", "name": "A100", "memory_mb": 1000}
        GPUInventoryManager.register_worker_gpus("w1", [gpu, {**gpu, "uuid": "GPU-2"}])
        worker = WorkerInfo(worker_id="w1", hostname="host-1", gpus=[gpu])
        with patch.dict(state.workers, {"w1": worker}, clear=True):
            for root in (True, False):
                auth = {"org_id": "default-org" if root else "org-1", "role": "admin", "is_root_admin": root}
                status = asyncio.run(get_system_status(auth=auth))
                devices = asyncio.run(list_gpus(worker_id=None, auth=auth))["devices"]
                self.assertEqual("host-1" in str(status), root)
                self.assertEqual("GPU-1" in str(status) + str(devices), root)
                self.assertEqual(status["workers"][0]["gpus"][0]["name"], "A100")
                self.assertEqual(len(devices), 2 if root else 1)


if __name__ == "__main__":
    import unittest

    unittest.main()
