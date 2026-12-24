import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane import config


from tests._isolated_db import IsolatedDatabaseTestCase


class TenancyAndApprovalTests(IsolatedDatabaseTestCase):
    def test_live_fastapi_rbac_tenant_isolation_and_audit_chain(self):
        import json
        import socket
        import subprocess
        import sys
        import tempfile
        import urllib.error
        import urllib.request
        import uuid
        from control_plane.database import Database

        repo_root = str(Path(__file__).resolve().parent.parent)
        runtime_python = sys.executable
        if subprocess.run([runtime_python, "-c", "import uvicorn, fastapi"], capture_output=True).returncode != 0:
            venv_py = os.path.join(repo_root, ".venv", "bin", "python")
            if os.path.exists(venv_py) and subprocess.run([venv_py, "-c", "import uvicorn, fastapi"], capture_output=True).returncode == 0:
                runtime_python = venv_py
            else:
                self.skipTest("uvicorn/fastapi unavailable")

        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = os.path.join(tmpdir, "rbac_e2e.db")
            with patch.object(config, "DB_PATH", Path(db_path)), patch.object(config, "DATABASE_URL", ""):
                from control_plane.database import init_db
                init_db()
                org_a = Database.create_organization("rbac-org-a")["org_id"]
                org_b = Database.create_organization("rbac-org-b")["org_id"]
                viewer_tok = Database.create_api_key("viewer-a", org_a, role="viewer")["token"]
                member_tok = Database.create_api_key("member-a", org_a, role="member")["token"]
                admin_a_tok = Database.create_api_key("admin-a", org_a, role="admin")["token"]
                admin_b_tok = Database.create_api_key("admin-b", org_b, role="admin")["token"]

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                port = int(s.getsockname()[1])

            env = {
                **os.environ,
                "PYTHONPATH": f"{repo_root}{os.pathsep}{os.path.join(repo_root, 'sdk')}",
                "FERELD_DB_PATH": db_path,
                "FERELD_DATABASE_URL": "",
                "FERELD_API_KEY": f"om_root_{uuid.uuid4().hex}",
                "FERELD_CLUSTER_TOKEN": f"fereld_cluster_{uuid.uuid4().hex}",
                "FERELD_HOST": "127.0.0.1",
                "FERELD_PORT": str(port),
                "no_proxy": "127.0.0.1,localhost",
                "NO_PROXY": "127.0.0.1,localhost",
            }
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            proc = subprocess.Popen(
                [runtime_python, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(port)],
                cwd=repo_root,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )

            def _req(method: str, path: str, token: str, body=None):
                data = json.dumps(body).encode("utf-8") if body is not None else None
                headers = {"Authorization": f"Bearer {token}"}
                if data is not None:
                    headers["Content-Type"] = "application/json"
                req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", data=data, headers=headers, method=method)
                try:
                    with opener.open(req, timeout=5) as r:
                        raw = r.read().decode("utf-8")
                        return r.status, (json.loads(raw) if raw else {})
                except urllib.error.HTTPError as exc:
                    raw = exc.read().decode("utf-8")
                    return exc.code, (json.loads(raw) if raw else {})

            try:
                deadline = time.monotonic() + 20.0
                while time.monotonic() < deadline:
                    if proc.poll() is not None:
                        self.fail(f"Control plane exited early:\n{proc.stdout.read()}")
                    try:
                        with opener.open(f"http://127.0.0.1:{port}/health/ready", timeout=2) as r:
                            if r.status == 200:
                                break
                    except Exception:
                        time.sleep(0.2)
                else:
                    self.fail("Control plane never became ready for RBAC E2E")

                # 1. Viewer cannot mutate hosting, workspaces, browser sessions, or enroll tokens
                self.assertEqual(_req("GET", "/v1/hosting/templates", viewer_tok)[0], 200)
                self.assertEqual(_req("GET", "/v1/gpus", viewer_tok)[0], 200)
                self.assertEqual(_req("POST", "/v1/hosting/projects", viewer_tok, {"name": "p1"})[0], 403)
                self.assertEqual(_req("POST", "/v1/agents/workspaces", viewer_tok, {"name": "ws1"})[0], 403)
                self.assertEqual(_req("POST", "/v1/security/workers/enroll-token", viewer_tok, {})[0], 403)
                self.assertEqual(_req("POST", "/v1/agents/browser/session", viewer_tok, {"target_url": "https://example.com"})[0], 403)

                # 2. Member can create workspaces & DAG workflows, but cannot call admin security endpoints
                self.assertEqual(_req("POST", "/v1/security/workers/enroll-token", member_tok, {})[0], 403)
                self.assertEqual(_req("GET", "/v1/security/audit-logs/verify", member_tok)[0], 403)
                self.assertEqual(_req("GET", "/v1/security/audit-logs", viewer_tok)[0], 200)
                self.assertEqual(_req("POST", "/v1/agents/workspaces", member_tok, {"name": "ws-mem"})[0], 200)

                st_dag, dag_body = _req(
                    "POST",
                    "/v1/workflows/dag",
                    member_tok,
                    {"workflow_name": "tenant-dag", "steps": [{"step_id": "s1", "action": "echo ok"}]},
                )
                self.assertEqual(st_dag, 200)
                run_id = dag_body["run_id"]

                # 3. Cross-tenant isolation: org_b admin cannot read org_a workflow run
                self.assertEqual(_req("GET", f"/v1/workflows/dag/{run_id}", admin_a_tok)[0], 200)
                self.assertEqual(_req("GET", f"/v1/workflows/dag/{run_id}", admin_b_tok)[0], 404)

                # 4. Only root can mint tokens for shared workers.
                endpoint = "/v1/security/workers/enroll-token"
                self.assertEqual(_req("POST", endpoint, admin_a_tok, {"max_uses": 1})[0], 403)
                self.assertEqual(_req("POST", endpoint, env["FERELD_API_KEY"], {"max_uses": 1})[0], 200)
                st_ver, ver_body = _req("GET", "/v1/security/audit-logs/verify", admin_a_tok)
                self.assertEqual(st_ver, 200)
                self.assertTrue(ver_body["valid"])
            finally:
                if proc.poll() is None:
                    proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                if proc.stdout:
                    proc.stdout.close()

    def test_agent_default_approval_expiry_concurrent_replay_and_cross_tenant(self):
        import asyncio
        import threading
        import time
        from fastapi import HTTPException
        from control_plane.agent_platform import AgentPlatform
        from control_plane.auth import verify_token
        from control_plane.database import Database
        from control_plane.hosting import HostingPlatform
        from control_plane.routes.hosting import DeployReq, RollbackReq, deploy_app, rollback_app

        org_a = Database.create_organization("agent-org-a")["org_id"]
        org_b = Database.create_organization("agent-org-b")["org_id"]
        agent_tok = Database.create_api_key("agent-ci-bot", org_id=org_a, role="agent")["token"]
        agent_auth = verify_token(f"Bearer {agent_tok}", "member")
        self.assertTrue(agent_auth["is_agent"])

        proj = HostingPlatform.create_project(org_a, "ag-proj")
        env = HostingPlatform.create_environment(org_a, proj["project_id"], "prod")
        app_rec = HostingPlatform.create_app(org_a, proj["project_id"], env["env_id"], "ag-app")

        # 1. Agent identity cannot bypass approval on deploy or rollback REST endpoints
        with self.assertRaises(HTTPException) as ctx_dep:
            asyncio.run(deploy_app(app_rec["app_id"], DeployReq(commit_sha="c1", image_tag="img:1"), auth=agent_auth))
        self.assertEqual(ctx_dep.exception.status_code, 403)
        with self.assertRaises(HTTPException) as ctx_rb:
            asyncio.run(rollback_app(app_rec["app_id"], RollbackReq(target_deployment_id="dep_1"), auth=agent_auth))
        self.assertEqual(ctx_rb.exception.status_code, 403)

        # 2. Full deployment argument binding (tampering branch/is_preview/pr_number/image_digest fails)
        payload = {
            "app_id": app_rec["app_id"],
            "commit_sha": "c1",
            "image_tag": "img:1",
            "image_digest": None,
            "branch": "main",
            "is_preview": False,
            "pr_number": None,
        }
        gate = AgentPlatform.request_approval(org_a, "hosting.deploy", payload)
        tok = AgentPlatform.resolve_approval(gate["gate_id"], org_a, True, actor_id="admin")["approval_token"]
        with self.assertRaises(HTTPException) as ctx_tamper:
            asyncio.run(
                deploy_app(
                    app_rec["app_id"],
                    DeployReq(
                        commit_sha="c1",
                        image_tag="img:1",
                        branch="rogue-branch",
                        approval_gate_id=gate["gate_id"],
                        approval_token=tok,
                    ),
                    auth=agent_auth,
                )
            )
        self.assertEqual(ctx_tamper.exception.status_code, 403)

        # 3. Cross-tenant consume blocked
        with self.assertRaises(PermissionError):
            AgentPlatform.consume_approval(gate["gate_id"], org_b, "hosting.deploy", payload, tok)

        # 4. Concurrent replay: 2 threads race to consume the same token; exactly 1 succeeds
        results = []
        lock = threading.Lock()

        def _try_consume():
            try:
                AgentPlatform.consume_approval(gate["gate_id"], org_a, "hosting.deploy", payload, tok)
                with lock:
                    results.append("ok")
            except PermissionError:
                with lock:
                    results.append("err")

        t1 = threading.Thread(target=_try_consume)
        t2 = threading.Thread(target=_try_consume)
        t1.start()
        t2.start()
        t1.join()
        t2.join()
        self.assertEqual(sorted(results), ["err", "ok"])

        # 5. Expired approval gate fails closed
        g_exp = AgentPlatform.request_approval(org_a, "hosting.deploy", payload, ttl_seconds=0.01)
        tok_exp = AgentPlatform.resolve_approval(g_exp["gate_id"], org_a, True, actor_id="admin", ttl_seconds=0.01)["approval_token"]
        # Force expires_at into the past cleanly
        from control_plane.db_backend import db_transaction
        import json as _json
        with db_transaction(immediate=True) as (_c, cur):
            cur.execute("SELECT payload_json FROM approval_gates WHERE gate_id = ?", (g_exp["gate_id"],))
            pj = _json.loads(cur.fetchone()["payload_json"])
            pj["_meta"]["expires_at"] = time.time() - 5.0
            cur.execute("UPDATE approval_gates SET payload_json = ? WHERE gate_id = ?", (_json.dumps(pj), g_exp["gate_id"]))
        with self.assertRaisesRegex(PermissionError, "expired"):
            AgentPlatform.consume_approval(g_exp["gate_id"], org_a, "hosting.deploy", payload, tok_exp)

    def test_enterprise_auth_gpu_and_build_runner_negative_branches(self):
        import base64
        import hashlib
        import hmac
        import time as _t
        from control_plane.build_runner import _terminate_process_group
        from control_plane.enterprise_auth import verify_oidc_jwt
        from control_plane.gpu_manager import GPUInventoryManager, build_skypilot_task_yaml

        def _make_jwt(hdr: dict, claims: dict, secret: str = "s") -> str:
            def b64(part: dict) -> str:
                return base64.urlsafe_b64encode(json.dumps(part).encode()).rstrip(b"=").decode()

            signing = f"{b64(hdr)}.{b64(claims)}"
            sig = base64.urlsafe_b64encode(hmac.new(secret.encode(), signing.encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
            return f"{signing}.{sig}"

        with self.assertRaises(ValueError):
            verify_oidc_jwt("bad", expected_issuer="iss", expected_audience="aud")
        with self.assertRaises(ValueError):
            verify_oidc_jwt(_make_jwt({"alg": "RS256"}, {"iss": "iss", "aud": "aud", "exp": _t.time() + 60}), expected_issuer="iss", expected_audience="aud", hs256_secret="s")
        with self.assertRaises(ValueError):
            verify_oidc_jwt(_make_jwt({"alg": "HS256"}, {"iss": "other", "aud": "aud", "exp": _t.time() + 60}), expected_issuer="iss", expected_audience="aud", hs256_secret="s")
        with self.assertRaises(ValueError):
            verify_oidc_jwt(_make_jwt({"alg": "HS256"}, {"iss": "iss", "aud": ["x"], "exp": _t.time() + 60}), expected_issuer="iss", expected_audience="aud", hs256_secret="s")
        with self.assertRaises(ValueError):
            verify_oidc_jwt(_make_jwt({"alg": "HS256"}, {"iss": "iss", "aud": "x", "exp": _t.time() + 60}), expected_issuer="iss", expected_audience="aud", hs256_secret="s")

        GPUInventoryManager.register_worker_gpus("gpu-cov-w1", [{"uuid": "GPU-COV-1", "name": "Tesla T4", "vram_total_mb": 15360, "vram_free_mb": 15360}])
        self.assertGreaterEqual(len(GPUInventoryManager.list_devices("gpu-cov-w1")), 1)
        self.assertGreaterEqual(len(GPUInventoryManager.list_devices()), 1)
        with self.assertRaises(ValueError):
            GPUInventoryManager.allocate_gpu("t1", count=0)
        with self.assertRaises(ValueError):
            GPUInventoryManager.allocate_gpu("t1", required_vram_mb=-1)
        for kw in (
            {"provider": "unknown", "gpu_type": "T4"},
            {"provider": "aws", "gpu_type": "BADGPU"},
            {"provider": "aws", "gpu_type": "T4", "count": 0},
            {"provider": "aws", "gpu_type": "T4", "max_hourly_usd": float("nan")},
        ):
            with self.assertRaises(ValueError):
                build_skypilot_task_yaml(**kw)

        fake_p = MagicMock(pid=999999)
        fake_p.wait.side_effect = [subprocess.TimeoutExpired("cmd", 2), 0]
        with patch("os.killpg", side_effect=OSError("no pg")):
            _terminate_process_group(fake_p)
        fake_p.terminate.assert_called_once()
        fake_p.kill.assert_called_once()

    def test_ai_templates_and_mcp_server_approval_gate(self):
        import asyncio
        import json as _json
        from fastapi import HTTPException
        from control_plane.database import Database
        from control_plane.hosting import HostingPlatform
        from control_plane.routes.hosting import DeployReq, deploy_app, list_service_templates
        from control_plane.routes.platform import ApprovalCreateReq, ApprovalResolveReq, request_approval, resolve_approval
        from control_plane.routes.security import require_role
        from sdk.fereld import mcp_server

        init_resp = mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "fereld-mcp")

        tools_resp = mcp_server.handle_jsonrpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertIn("fereld_plan_deploy", tool_names)
        self.assertIn("fereld_execute_deploy", tool_names)

        org_id = Database.create_organization("mcp-org")["org_id"]
        member_key = Database.create_api_key("mcp-member", org_id=org_id, role="member")["token"]
        member_auth = {"org_id": org_id, "role": "member", "key_id": "mcp-member"}
        admin_auth = {"org_id": org_id, "role": "admin", "key_id": "mcp-admin"}
        proj = HostingPlatform.create_project(org_id, "mcp-proj")
        env = HostingPlatform.create_environment(org_id, proj["project_id"], "prod")
        app_rec = HostingPlatform.create_app(org_id, proj["project_id"], env["env_id"], "mcp-app")

        def _fake_api_request(method: str, path: str, body=None, auth=member_auth):
            try:
                if method == "GET" and path == "/v1/hosting/templates":
                    return asyncio.run(list_service_templates(auth=auth))
                if method == "GET" and path == "/status":
                    return {"total_workers": 2}
                if method == "GET" and path == f"/v1/hosting/apps/{app_rec['app_id']}/deployments":
                    from control_plane.routes.hosting import list_app_deployments
                    return asyncio.run(list_app_deployments(app_rec["app_id"], auth=auth))
                if method == "POST" and path == "/v1/agents/approvals":
                    return asyncio.run(request_approval(ApprovalCreateReq(**body), auth=auth))
                if method == "POST" and path == f"/v1/hosting/apps/{app_rec['app_id']}/deploy":
                    return asyncio.run(deploy_app(app_rec["app_id"], DeployReq(**body), auth=auth))
                if method == "POST" and path == f"/v1/hosting/apps/{app_rec['app_id']}/rollback":
                    from control_plane.routes.hosting import RollbackReq, rollback_app
                    return asyncio.run(rollback_app(app_rec["app_id"], RollbackReq(**body), auth=auth))
                raise AssertionError(f"Unexpected MCP call: {method} {path}")
            except HTTPException as exc:
                raise RuntimeError(f"Fereld API HTTP {exc.status_code}: {exc.detail}") from exc

        with patch.object(mcp_server, "_api_request", side_effect=_fake_api_request):
            # 1. Live API-backed templates (zero control_plane import in mcp_server)
            tpl_resp = mcp_server.handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "fereld_list_templates", "arguments": {}}}
            )
            tpls = _json.loads(tpl_resp["result"]["content"][0]["text"])["templates"]
            for expected in ("ollama", "open-webui", "vllm", "sglang", "pgvector", "valkey", "mariadb", "fastapi", "nextjs", "qdrant", "postgres", "langfuse"):
                self.assertIn(expected, tpls)

            # 2. Dry-run plan creates server-side action-bound gate_id
            plan_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {
                        "name": "fereld_plan_deploy",
                        "arguments": {"app_id": app_rec["app_id"], "commit_sha": "abc123", "image_tag": "app:v1"},
                    },
                }
            )
            plan = _json.loads(plan_resp["result"]["content"][0]["text"])
            self.assertTrue(plan["dry_run"])
            gate_id = plan["approval_gate_id"]

            # 3. Caller cannot bypass with missing/forged token
            denied_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 5,
                    "method": "tools/call",
                    "params": {
                        "name": "fereld_execute_deploy",
                        "arguments": {
                            "app_id": app_rec["app_id"],
                            "commit_sha": "abc123",
                            "image_tag": "app:v1",
                            "approval_gate_id": gate_id,
                            "approval_token": "forged",
                        },
                    },
                }
            )
            self.assertIn("403", denied_resp["error"]["message"])

        # 4. Member cannot approve; admin approves and gets single-use token
        with self.assertRaises(HTTPException) as ctx_mem:
            asyncio.run(require_role("admin")(f"Bearer {member_key}"))
        self.assertEqual(ctx_mem.exception.status_code, 403)
        adm_res = asyncio.run(resolve_approval(gate_id, ApprovalResolveReq(approved=True), auth=admin_auth))
        approval_token = adm_res["approval_token"]

        # 5. Tampering with image_tag fails action_hash verification, exact match consumes once, replay fails
        with patch.object(mcp_server, "_api_request", side_effect=_fake_api_request):
            tamper_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 6,
                    "method": "tools/call",
                    "params": {
                        "name": "fereld_execute_deploy",
                        "arguments": {
                            "app_id": app_rec["app_id"],
                            "commit_sha": "abc123",
                            "image_tag": "evil:latest",
                            "approval_gate_id": gate_id,
                            "approval_token": approval_token,
                        },
                    },
                }
            )
            self.assertIn("hash mismatch", tamper_resp["error"]["message"])

            with patch.object(
                HostingPlatform,
                "deploy_app",
                return_value={"deployment_id": "dep_ok", "status": "ACTIVE"},
            ):
                ok_resp = mcp_server.handle_jsonrpc_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 7,
                        "method": "tools/call",
                        "params": {
                            "name": "fereld_execute_deploy",
                            "arguments": {
                                "app_id": app_rec["app_id"],
                                "commit_sha": "abc123",
                                "image_tag": "app:v1",
                                "approval_gate_id": gate_id,
                                "approval_token": approval_token,
                            },
                        },
                    }
                )
                self.assertEqual(_json.loads(ok_resp["result"]["content"][0]["text"])["status"], "ACTIVE")

            replay_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 8,
                    "method": "tools/call",
                    "params": {
                        "name": "fereld_execute_deploy",
                        "arguments": {
                            "app_id": app_rec["app_id"],
                            "commit_sha": "abc123",
                            "image_tag": "app:v1",
                            "approval_gate_id": gate_id,
                            "approval_token": approval_token,
                        },
                    },
                }
            )
            self.assertIn("CONSUMED", replay_resp["error"]["message"])

            # 6. Rollback plan + server-side action-bound approval
            rb_plan_resp = mcp_server.handle_jsonrpc_message(
                {
                    "jsonrpc": "2.0",
                    "id": 9,
                    "method": "tools/call",
                    "params": {
                        "name": "fereld_plan_rollback",
                        "arguments": {"app_id": app_rec["app_id"], "target_deployment_id": "dep_prev"},
                    },
                }
            )
            rb_gate_id = _json.loads(rb_plan_resp["result"]["content"][0]["text"])["approval_gate_id"]
            rb_tok = asyncio.run(resolve_approval(rb_gate_id, ApprovalResolveReq(approved=True), auth=admin_auth))["approval_token"]
            with patch.object(
                HostingPlatform,
                "rollback_app",
                return_value={"deployment_id": "dep_rb", "status": "ACTIVE"},
            ):
                rb_ok = mcp_server.handle_jsonrpc_message(
                    {
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "fereld_execute_rollback",
                            "arguments": {
                                "app_id": app_rec["app_id"],
                                "target_deployment_id": "dep_prev",
                                "approval_gate_id": rb_gate_id,
                                "approval_token": rb_tok,
                            },
                        },
                    }
                )
                self.assertEqual(_json.loads(rb_ok["result"]["content"][0]["text"])["deployment_id"], "dep_rb")

            diag_resp = mcp_server.handle_jsonrpc_message(
                {"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "fereld_diagnose_app", "arguments": {"app_id": app_rec["app_id"]}}}
            )
            diag_data = _json.loads(diag_resp["result"]["content"][0]["text"])
            self.assertEqual(diag_data["active_workers"], 2)


if __name__ == "__main__":
    unittest.main()
