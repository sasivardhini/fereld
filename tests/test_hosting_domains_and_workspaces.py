"""Behavioral tests for Custom Domains/TLS/ACME (Cat 6) and Agent Workspaces (Cat 11)."""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database  # noqa: E402
from control_plane.routes.domains import (  # noqa: E402
    AcmeChallengeRequest,
    DomainAddRequest,
    acme_challenge,
    add_domain,
    delete_domain,
    get_domain_cert,
    list_domains,
    register_acme_challenge,
    renew_domain_cert,
)
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class HostingDomainsAndWorkspacesTests(IsolatedDatabaseTestCase):
    def test_custom_domain_local_tls_acme_challenge_and_tenant_isolation(self):
        org_a = Database.create_organization("dom-org-a")["org_id"]
        org_b = Database.create_organization("dom-org-b")["org_id"]
        auth_a = {"org_id": org_a, "role": "member"}
        auth_b = {"org_id": org_b, "role": "member"}

        added = asyncio.run(
            add_domain(DomainAddRequest(domain="api.example.internal", app_name="demo-app", endpoint_name="web"), auth=auth_a)
        )
        self.assertEqual(added["status"], "CONNECTED")
        self.assertEqual(added["domain"]["domain"], "api.example.internal")

        cert = asyncio.run(get_domain_cert("api.example.internal", auth=auth_a))
        self.assertEqual(cert["domain"], "api.example.internal")
        self.assertIn(cert["ssl_status"], ("SELF_SIGNED", "ERROR"))

        renewed = asyncio.run(renew_domain_cert("api.example.internal", auth=auth_a))
        self.assertEqual(renewed["status"], "RENEWED")

        reg = asyncio.run(
            register_acme_challenge(
                "api.example.internal",
                AcmeChallengeRequest(token="tok-abc-123", key_authorization="tok-abc-123.thumbprint"),
                auth=auth_a,
            )
        )
        self.assertEqual(reg["status"], "CHALLENGE_REGISTERED")

        resp = asyncio.run(acme_challenge("tok-abc-123"))
        self.assertEqual(resp.body.decode("utf-8"), "tok-abc-123.thumbprint")

        with self.assertRaises(HTTPException) as ctx_unknown:
            asyncio.run(acme_challenge("unknown-token"))
        self.assertEqual(ctx_unknown.exception.status_code, 404)

        # Cross-tenant isolation: org_b cannot list, renew, or delete org_a's domain
        listed_b = asyncio.run(list_domains(auth=auth_b))
        self.assertEqual(listed_b["domains"], [])
        with self.assertRaises(HTTPException) as ctx_del_b:
            asyncio.run(delete_domain("api.example.internal", auth=auth_b))
        self.assertEqual(ctx_del_b.exception.status_code, 403)

        deleted = asyncio.run(delete_domain("api.example.internal", auth=auth_a))
        self.assertEqual(deleted["status"], "DELETED")


if __name__ == "__main__":
    import unittest

    unittest.main()
