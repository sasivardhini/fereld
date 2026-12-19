"""Behavioral tests for Category 3: Worker Management."""
from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path
from unittest.mock import patch

from fastapi import WebSocketDisconnect

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane import config as cp_config  # noqa: E402
from control_plane.routes.workers import worker_websocket  # noqa: E402
from control_plane.security import WorkerIdentityManager  # noqa: E402
from control_plane.state import state  # noqa: E402
from sdk.fereld.doctor import collect_diagnostics  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class _FakeWebSocket:
    def __init__(self, incoming: list[dict]):
        self._incoming = [json.dumps(m) for m in incoming]
        self.accepted = False
        self.closed: list[tuple[int, str]] = []
        self.sent: list[dict] = []

    async def accept(self, subprotocol=None):
        self.accepted = True

    async def close(self, code: int = 1000, reason: str = ""):
        self.closed.append((code, reason))

    async def receive_text(self) -> str:
        if not self._incoming:
            raise WebSocketDisconnect(code=1000)
        return self._incoming.pop(0)

    async def send_json(self, data: dict):
        self.sent.append(data)


class WorkerManagementTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        state.workers.clear()
        state.worker_sockets.clear()

    def test_worker_ws_registration_heartbeat_and_invalid_handshake_rejection(self):
        with patch.object(cp_config, "CLUSTER_TOKEN", "test-cluster-tok"):
            # Unauthorized token closes with 4001
            ws_bad = _FakeWebSocket([])
            asyncio.run(worker_websocket(ws_bad, token="wrong-token"))
            self.assertFalse(ws_bad.accepted)
            self.assertEqual(ws_bad.closed[0][0], 4001)

            # Missing worker_id closes with 4002
            ws_noid = _FakeWebSocket([{"type": "REGISTER"}])
            asyncio.run(worker_websocket(ws_noid, token="test-cluster-tok"))
            self.assertTrue(ws_noid.accepted)
            self.assertEqual(ws_noid.closed[0][0], 4002)

            # Valid registration + heartbeat
            ws_ok = _FakeWebSocket([
                {
                    "type": "REGISTER",
                    "worker_id": "node-ws-1",
                    "hostname": "gpu-box-1",
                    "cpu_count": 8,
                    "ram_gb": 32.0,
                    "max_containers": 4,
                    "region": "us-west",
                    "sandbox_runtimes": ["docker"],
                },
                {"type": "HEARTBEAT", "timestamp": time.time() - 0.01},
            ])
            asyncio.run(worker_websocket(ws_ok, token="test-cluster-tok"))
            self.assertTrue(ws_ok.accepted)
            self.assertEqual(ws_ok.sent[0]["type"], "REGISTERED")
            self.assertEqual(ws_ok.sent[0]["worker_id"], "node-ws-1")
            self.assertEqual(ws_ok.sent[0]["region"], "us-west")

    def test_worker_enrollment_invitation_single_use_and_revocation(self):
        invite = WorkerIdentityManager.mint_enrollment_token(org_id="org-w", created_by="root-admin", max_uses=1)
        invite_tok = invite["enrollment_token"]
        enrolled = WorkerIdentityManager.enroll_worker(enrollment_token=invite_tok, worker_id="node-enrolled-1")
        self.assertIsNotNone(enrolled)
        worker_tok = enrolled["worker_credential"]
        self.assertEqual(enrolled["worker_id"], "node-enrolled-1")

        # Invite token is single-use
        second = WorkerIdentityManager.enroll_worker(enrollment_token=invite_tok, worker_id="node-enrolled-2")
        self.assertIsNone(second)

        # Credential mismatch (different worker_id) closes with 4003
        ws_mismatch = _FakeWebSocket([{"type": "REGISTER", "worker_id": "other-node"}])
        asyncio.run(worker_websocket(ws_mismatch, token=worker_tok))
        self.assertEqual(ws_mismatch.closed[0][0], 4003)

        # Enrolled worker connects cleanly with its own credential
        ws_enrolled = _FakeWebSocket([
            {"type": "REGISTER", "worker_id": "node-enrolled-1", "hostname": "edge-box-1", "region": "eu-central"},
        ])
        asyncio.run(worker_websocket(ws_enrolled, token=worker_tok))
        self.assertEqual(ws_enrolled.sent[0]["type"], "REGISTERED")

        # Revoking worker blocks its enrolled credential (4001) and shared cluster token (4003)
        self.assertTrue(WorkerIdentityManager.revoke_worker("node-enrolled-1"))
        self.assertTrue(WorkerIdentityManager.is_worker_revoked("node-enrolled-1"))
        ws_revoked = _FakeWebSocket([{"type": "REGISTER", "worker_id": "node-enrolled-1"}])
        asyncio.run(worker_websocket(ws_revoked, token=worker_tok))
        self.assertEqual(ws_revoked.closed[0][0], 4001)

        with patch.object(cp_config, "CLUSTER_TOKEN", "test-cluster-tok"):
            ws_revoked_cluster = _FakeWebSocket([{"type": "REGISTER", "worker_id": "node-enrolled-1"}])
            asyncio.run(worker_websocket(ws_revoked_cluster, token="test-cluster-tok"))
            self.assertEqual(ws_revoked_cluster.closed[0][0], 4003)

    def test_revoked_enrollment_invitation_is_rejected(self):
        invite = WorkerIdentityManager.mint_enrollment_token(org_id="org-w", created_by="root-admin", max_uses=5)
        self.assertTrue(WorkerIdentityManager.revoke_enrollment_token(invite["token_id"]))
        self.assertIsNone(WorkerIdentityManager.enroll_worker(enrollment_token=invite["enrollment_token"], worker_id="node-x"))
        self.assertFalse(WorkerIdentityManager.revoke_enrollment_token("no-such-token"))

    def test_revocation_committed_elsewhere_closes_local_worker_socket(self):
        """A revocation written by another replica (directly in the shared DB) closes this replica's socket."""
        from control_plane.routes.workers import close_revoked_workers
        from control_plane.state import WorkerInfo

        invite = WorkerIdentityManager.mint_enrollment_token(created_by="root-admin")
        WorkerIdentityManager.enroll_worker(enrollment_token=invite["enrollment_token"], worker_id="node-remote-revoke")
        ws = _FakeWebSocket([])
        ok = asyncio.run(state.register_worker(WorkerInfo(worker_id="node-remote-revoke", hostname="h"), ws))
        self.assertTrue(ok)
        self.assertEqual(asyncio.run(close_revoked_workers()), [])
        self.assertTrue(WorkerIdentityManager.revoke_worker("node-remote-revoke"))
        self.assertEqual(asyncio.run(close_revoked_workers()), ["node-remote-revoke"])
        self.assertEqual(ws.closed[0][0], 4003)
        self.assertNotIn("node-remote-revoke", state.worker_sockets)

    def test_worker_verification_diagnostics(self):
        diag = collect_diagnostics()
        self.assertIn("os", diag)
        self.assertIn("python", diag)
        self.assertIn("docker_installed", diag)


if __name__ == "__main__":
    import unittest

    unittest.main()
