"""Behavioral tests for cross-replica worker coordination, Volume commit/reload, and OIDC SSO."""
from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import fereld  # noqa: E402
from control_plane.auth import verify_token  # noqa: E402
from control_plane.durable_scheduler import DurableScheduler  # noqa: E402
from control_plane.ha_coordinator import HACoordinator  # noqa: E402
from control_plane.oidc import mint_hs256_jwt, verify_oidc_jwt  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class CrossReplicaVolumeAndOidcTests(IsolatedDatabaseTestCase):
    def test_cross_replica_worker_routing_ack_nack_and_dead_replica_reroute(self):
        now = time.time()
        DurableScheduler.upsert_worker_state(
            worker_id="worker-1", hostname="w1.local", gpus=[], cpu_count=2.0, ram_gb=4.0, max_containers=4, region="local",
        )

        HACoordinator.set_worker_owner_node("worker-1", node_id="cp-a")
        self.assertEqual(HACoordinator.get_worker_owner_node("worker-1"), "cp-a")

        msg_id = HACoordinator.enqueue_replica_message("cp-a", "worker-1", {"type": "dispatch", "task_id": "t-99"})
        self.assertGreater(msg_id, 0)

        # cp-b fetches its own queue (empty), then cp-a fetches, nacks, and dead-replica reroute moves message
        self.assertEqual(HACoordinator.fetch_pending_replica_messages(node_id="cp-b", now=now), [])
        msgs_a = HACoordinator.fetch_pending_replica_messages(node_id="cp-a", now=now)
        self.assertEqual(len(msgs_a), 1)
        self.assertTrue(HACoordinator.nack_replica_message(msgs_a[0]["id"]))

        # Reassign worker-1 to live cp-b and reroute dead cp-a's messages
        HACoordinator.set_worker_owner_node("worker-1", node_id="cp-b")
        rerouted = HACoordinator.reroute_dead_replica_messages()
        self.assertGreaterEqual(rerouted, 1)

        msgs_b = HACoordinator.fetch_pending_replica_messages(node_id="cp-b", now=time.time())
        self.assertEqual(len(msgs_b), 1)
        self.assertEqual(msgs_b[0]["payload"]["task_id"], "t-99")
        self.assertTrue(HACoordinator.ack_replica_message(msgs_b[0]["id"]))
        self.assertEqual(HACoordinator.fetch_pending_replica_messages(node_id="cp-b", now=time.time()), [])

    def test_manual_volume_commit_and_reload_local_and_s3(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            vdir = Path(tmpdir) / "weights"
            vdir.mkdir()
            (vdir / "model.bin").write_bytes(b"weights")

            vol_local = fereld.Volume.persisted("weights")
            res_commit = vol_local.commit(local_dir=str(vdir))
            self.assertTrue(res_commit["ok"])
            self.assertEqual(res_commit["mode"], "local")
            self.assertEqual(res_commit["synced_files"], 1)

            res_reload = vol_local.reload(local_dir=str(vdir))
            self.assertTrue(res_reload["ok"])
            self.assertEqual(res_reload["synced_files"], 1)

            with self.assertRaisesRegex(RuntimeError, "no s3_bucket configured"):
                vol_local.commit(local_dir=str(vdir), require_s3=True)

            vol_s3 = fereld.Volume.persisted("weights", s3_bucket="fereld-bucket", s3_prefix="models/qwen")
            with (
                patch("agent.s3_sync.sync_volume_up", return_value=3) as m_up,
                patch("agent.s3_sync.sync_volume_down", return_value=4) as m_down,
            ):
                up_res = vol_s3.commit(local_dir=str(vdir))
                down_res = vol_s3.reload(local_dir=str(vdir))
                self.assertEqual(up_res["mode"], "s3")
                self.assertEqual(up_res["synced_files"], 3)
                self.assertEqual(down_res["synced_files"], 4)
                m_up.assert_called_once()
                m_down.assert_called_once()

    def test_oidc_jwt_verification_rbac_and_fail_closed_rejections(self):
        secret = "oidc-test-hs256-secret-value-12345"
        env = {
            "FERELD_OIDC_ISSUER": "https://idp.example.com",
            "FERELD_OIDC_AUDIENCE": "fereld-api",
            "FERELD_OIDC_HS256_SECRET": secret,
        }
        now = time.time()
        valid_claims = {
            "iss": "https://idp.example.com",
            "aud": "fereld-api",
            "sub": "user-42",
            "email": "alice@example.com",
            "org_id": "org-sso",
            "role": "read_only",
            "exp": now + 300,
        }
        tok = mint_hs256_jwt(valid_claims, secret)

        # Unconfigured OIDC must fail closed (return None -> 401)
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FERELD_OIDC_ISSUER", None)
            self.assertIsNone(verify_oidc_jwt(tok, now=now))

        with patch.dict(os.environ, env):
            auth_ro = verify_token(f"Bearer {tok}", required_role="read_only")
            self.assertEqual(auth_ro["org_id"], "org-sso")
            self.assertEqual(auth_ro["auth_type"], "oidc")
            self.assertEqual(auth_ro["name"], "alice@example.com")

            # read_only OIDC user cannot access member-level endpoints
            with self.assertRaises(HTTPException) as ctx_403:
                verify_token(f"Bearer {tok}", required_role="member")
            self.assertEqual(ctx_403.exception.status_code, 403)

            # Admin OIDC user passes admin check
            admin_tok = mint_hs256_jwt({**valid_claims, "role": "admin"}, secret)
            auth_admin = verify_token(f"Bearer {admin_tok}", required_role="admin")
            self.assertEqual(auth_admin["role"], "admin")

            # Expired, wrong issuer, wrong audience, and tampered signature all fail closed with 401
            for bad_claims in (
                {**valid_claims, "exp": now - 10},
                {**valid_claims, "iss": "https://evil.example.com"},
                {**valid_claims, "aud": "other-app"},
            ):
                bad_tok = mint_hs256_jwt(bad_claims, secret)
                with self.assertRaises(HTTPException) as ctx_401:
                    verify_token(f"Bearer {bad_tok}", required_role="read_only")
                self.assertEqual(ctx_401.exception.status_code, 401)

            tampered = tok[:-4] + "AAAA"
            with self.assertRaises(HTTPException) as ctx_tamper:
                verify_token(f"Bearer {tampered}", required_role="read_only")
            self.assertEqual(ctx_tamper.exception.status_code, 401)


if __name__ == "__main__":
    unittest.main()
