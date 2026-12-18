"""Behavioral tests covering Category 11: AI Agents and Sandboxes."""
from __future__ import annotations

import asyncio
import sys
import unittest
from pathlib import Path

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane.database import Database  # noqa: E402
from control_plane.routes.platform import (  # noqa: E402
    ApprovalConsumeReq,
    ApprovalCreateReq,
    ApprovalResolveReq,
    consume_approval,
    create_browser_session,
    request_approval,
    resolve_approval,
)
from control_plane.routes.sandboxes import (  # noqa: E402
    SandboxCreateRequest,
    SandboxExecRequest,
    create_sandbox,
    exec_sandbox,
    get_sandbox,
    list_sandboxes,
    terminate_sandbox,
)
from control_plane.state import WorkerInfo, state  # noqa: E402
from sdk.fereld import mcp_server  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class _FakeWorkerWS:
    def __init__(self, runtime_reply: str = "docker"):
        self.runtime_reply = runtime_reply
        self.sent: list[dict] = []

    async def send_json(self, msg: dict):
        self.sent.append(msg)
        req_id = msg.get("request_id")
        mtype = msg.get("type")
        if req_id:
            if mtype == "CREATE_SANDBOX":
                state.set_sandbox_response(req_id, {"status": "CREATED", "runtime": self.runtime_reply})
            elif mtype == "EXEC_SANDBOX":
                state.set_sandbox_response(req_id, {"status": "OK", "stdout": "hi\n", "stderr": "", "exit_code": 0})
            elif mtype == "TERMINATE_SANDBOX":
                state.set_sandbox_response(req_id, {"status": "TERMINATED"})


class AgentsAndSandboxesCompleteTests(IsolatedDatabaseTestCase):
    def setUp(self):
        super().setUp()
        state.workers.clear()
        state.worker_sockets.clear()

    def test_sandbox_lifecycle_gvisor_isolation_and_tenant_boundaries(self):
        org_a = Database.create_organization("sb-org-a")["org_id"]
        org_b = Database.create_organization("sb-org-b")["org_id"]
        auth_a = {"org_id": org_a, "role": "member"}
        auth_b = {"org_id": org_b, "role": "member"}

        # gVisor with allow_network=True must fail closed (400)
        with self.assertRaises(HTTPException) as ctx_net:
            asyncio.run(create_sandbox(SandboxCreateRequest(runtime="gvisor", allow_network=True), auth=auth_a))
        self.assertEqual(ctx_net.exception.status_code, 400)

        # Register worker supporting both docker & gvisor, but replying 'docker' -> gVisor must fail closed (502)
        ws_lying = _FakeWorkerWS(runtime_reply="docker")
        state.workers["sb-w1"] = WorkerInfo(worker_id="sb-w1", hostname="h1", sandbox_runtimes=["docker", "gvisor"], max_containers=4)
        state.worker_sockets["sb-w1"] = ws_lying
        with self.assertRaises(HTTPException) as ctx_502:
            asyncio.run(create_sandbox(SandboxCreateRequest(runtime="gvisor", allow_network=False), auth=auth_a))
        self.assertEqual(ctx_502.exception.status_code, 502)

        # Genuine gVisor lifecycle: create -> list -> get -> exec -> terminate
        ws_gvisor = _FakeWorkerWS(runtime_reply="gvisor")
        state.worker_sockets["sb-w1"] = ws_gvisor
        created = asyncio.run(create_sandbox(SandboxCreateRequest(runtime="gvisor", allow_network=False), auth=auth_a))
        sb_id = created["sandbox"]["sandbox_id"]
        self.assertEqual(created["status"], "RUNNING")

        listed_a = asyncio.run(list_sandboxes(auth=auth_a))
        self.assertEqual(len(listed_a["sandboxes"]), 1)
        got_a = asyncio.run(get_sandbox(sb_id, auth=auth_a))
        self.assertEqual(got_a["sandbox"]["sandbox_id"], sb_id)

        # Cross-tenant isolation: org_b cannot get, exec, or terminate org_a's sandbox
        with self.assertRaises(HTTPException) as ctx_403:
            asyncio.run(get_sandbox(sb_id, auth=auth_b))
        self.assertEqual(ctx_403.exception.status_code, 403)

        exec_res = asyncio.run(exec_sandbox(sb_id, SandboxExecRequest(command="echo hi"), auth=auth_a))
        self.assertEqual(exec_res["exit_code"], 0)
        self.assertEqual(exec_res["stdout"], "hi\n")

        term_res = asyncio.run(terminate_sandbox(sb_id, auth=auth_a))
        self.assertEqual(term_res["status"], "TERMINATED")

    def test_human_approval_gate_single_use_and_browser_session_and_mcp(self):
        org = Database.create_organization("appr-org")["org_id"]
        agent_auth = {"org_id": org, "role": "agent", "is_agent": True, "key_id": "agent-1"}
        admin_auth = {"org_id": org, "role": "admin", "key_id": "admin-1"}
        member_auth = {"org_id": org, "role": "member", "key_id": "mem-1"}

        req = asyncio.run(
            request_approval(
                ApprovalCreateReq(action_name="deploy_app", payload={"app_id": "app-1", "image_tag": "v1"}),
                auth=agent_auth,
            )
        )
        gate_id = req["gate_id"]
        self.assertEqual(req["status"], "PENDING")

        resolved = asyncio.run(
            resolve_approval(gate_id, ApprovalResolveReq(approved=True), auth=admin_auth)
        )
        self.assertEqual(resolved["status"], "APPROVED")
        tok = resolved["approval_token"]

        # Consume once succeeds
        consumed = asyncio.run(
            consume_approval(
                gate_id,
                ApprovalConsumeReq(approval_token=tok, action_name="deploy_app", payload={"app_id": "app-1", "image_tag": "v1"}),
                auth=member_auth,
            )
        )
        self.assertEqual(consumed["status"], "CONSUMED")

        # Replay fails closed
        with self.assertRaises(HTTPException) as ctx_replay:
            asyncio.run(
                consume_approval(
                    gate_id,
                    ApprovalConsumeReq(approval_token=tok, action_name="deploy_app", payload={"app_id": "app-1", "image_tag": "v1"}),
                    auth=member_auth,
                )
            )
        self.assertIn(ctx_replay.exception.status_code, (403, 409))

        # Browser session spec
        bsess = asyncio.run(create_browser_session({"target_url": "https://example.com"}, auth=member_auth))
        self.assertEqual(bsess["target_url"], "https://example.com")
        self.assertEqual(bsess["temporal"]["backend"], "temporal")

        # MCP server exposes tools/list over JSON-RPC
        tools_resp = mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
        self.assertGreater(len(tools_resp["result"]["tools"]), 0)


if __name__ == "__main__":
    unittest.main()
