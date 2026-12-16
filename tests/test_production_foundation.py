"""Regression tests for production foundation security boundaries.

Run from repository root: python -m unittest discover -s tests -p test_production_foundation.py
"""
import asyncio
import unittest
from unittest.mock import patch

from fastapi import HTTPException
from control_plane.auth import enforce_org_ownership
from control_plane.routes import billing, cluster_ha, domains


class ProductionFoundationTests(unittest.TestCase):
    def test_org_admin_cannot_access_other_org(self):
        with self.assertRaises(HTTPException) as ctx:
            enforce_org_ownership("other", {"role": "admin", "org_id": "mine"})
        self.assertEqual(ctx.exception.status_code, 403)

    def test_root_and_same_org_access(self):
        enforce_org_ownership("other", {"role": "admin", "is_root_admin": True})
        enforce_org_ownership("mine", {"role": "member", "org_id": "mine"})

    def test_manual_credits_require_root(self):
        req = billing.TopupRequest(amount_usd=10)
        with patch.object(billing.Database, "topup_wallet") as topup:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(billing.topup_wallet(req, {"role": "admin", "org_id": "mine"}))
            self.assertEqual(ctx.exception.status_code, 403)
            topup.assert_not_called()

    def test_election_requires_root(self):
        with patch.object(cluster_ha.HACoordinator, "request_lease_transfer") as elect:
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(cluster_ha.elect_leader(cluster_ha.ElectLeaderRequest(node_id="node"), {"role": "admin"}))
            self.assertEqual(ctx.exception.status_code, 403)
            elect.assert_not_called()

    def test_ha_reports_actual_backend(self):
        with patch.object(cluster_ha.Database, "list_ha_nodes", return_value=[]), \
             patch.object(cluster_ha.HACoordinator, "get_lease_status", return_value=None), \
             patch.object(cluster_ha.HACoordinator, "get_pending_transfer", return_value=None):
            result = asyncio.run(cluster_ha.get_ha_status({}))
        self.assertEqual(result["backend"], "sqlite")
        self.assertFalse(result["automatic_failover"])

    def test_unknown_acme_token_is_not_fabricated(self):
        with patch.object(domains.Database, "get_acme_challenge", return_value=None):
            with self.assertRaises(HTTPException) as ctx:
                asyncio.run(domains.acme_challenge("unknown"))
        self.assertEqual(ctx.exception.status_code, 404)

    def test_failed_certificate_not_marked_active(self):
        cert = dict(cert_path=None, key_path=None, cert_fingerprint=None, cert_expires_at=None)
        with patch.object(domains.Database, "get_custom_domain", return_value=None), \
             patch.object(domains, "_issue_local_tls_cert", return_value=cert), \
             patch.object(domains.Database, "add_custom_domain") as save:
            asyncio.run(domains.add_domain(domains.DomainAddRequest(domain="example.com", app_name="app", endpoint_name="endpoint"), {"org_id": "mine"}))
            self.assertEqual(save.call_args.kwargs["ssl_status"], "ERROR")


if __name__ == "__main__":
    unittest.main()
