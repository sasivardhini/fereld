import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from control_plane import config


from tests._isolated_db import IsolatedDatabaseTestCase


class HAAndDatabaseRecoveryTests(IsolatedDatabaseTestCase):
    def test_drained_replica_stays_live_but_is_not_ready(self):
        import asyncio
        import control_plane.config as cp_config
        from control_plane.ha_coordinator import HACoordinator
        from control_plane.main import app
        from tests.test_recovery_and_trust import _asgi_request

        admin = {"Authorization": f"Bearer {cp_config.ADMIN_API_KEY}"}
        self.addCleanup(HACoordinator.set_draining, False)
        self.assertEqual(asyncio.run(_asgi_request(app, "GET", "/health/ready"))[0], 200)
        status, _ = asyncio.run(_asgi_request(app, "POST", "/v1/cluster/ha/drain", headers=admin))
        self.assertEqual(status, 200)
        status, body = asyncio.run(_asgi_request(app, "GET", "/health/ready"))
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["status"], "draining")
        self.assertEqual(asyncio.run(_asgi_request(app, "GET", "/health/live"))[0], 200)

    def test_ha_replica_ack_nack_and_stripe_reconciliation(self):
        import asyncio
        import hmac
        import hashlib
        import control_plane.config as cp_config
        from control_plane.database import Database
        from control_plane.ha_coordinator import HACoordinator
        from control_plane.main import app
        from tests.test_recovery_and_trust import _asgi_request

        # HA replica message: stale IN_FLIGHT recovery after replica crash + fenced ack/nack
        mid = HACoordinator.enqueue_replica_message("node-r2", "w-99", {"cmd": "CANCEL"})
        msgs = HACoordinator.fetch_pending_replica_messages("node-r2", now=1000.0)
        self.assertEqual(len(msgs), 1)
        stale_ts = msgs[0]["in_flight_ts"]
        # Reclaim stale IN_FLIGHT after TTL expires (simulating crashed replica)
        reclaimed_msgs = HACoordinator.reclaim_stale_in_flight_messages(ttl_seconds=30.0, now=1035.0)
        self.assertEqual(reclaimed_msgs, 1)
        msgs_retry = HACoordinator.fetch_pending_replica_messages("node-r2", now=1036.0)
        self.assertEqual(len(msgs_retry), 1)
        # Stale delivery attempt MUST NOT ack or nack newer attempt
        self.assertFalse(HACoordinator.ack_replica_message(mid, in_flight_ts=stale_ts))
        self.assertFalse(HACoordinator.nack_replica_message(mid, in_flight_ts=stale_ts))
        self.assertTrue(HACoordinator.nack_replica_message(mid, in_flight_ts=msgs_retry[0]["in_flight_ts"]))
        msgs_retry2 = HACoordinator.fetch_pending_replica_messages("node-r2", now=1037.0)
        self.assertEqual(len(msgs_retry2), 1)
        self.assertTrue(HACoordinator.ack_replica_message(mid, in_flight_ts=msgs_retry2[0]["in_flight_ts"]))
        self.assertEqual(HACoordinator.fetch_pending_replica_messages("node-r2"), [])

        # Monotonic leadership fencing across release & reacquisition (even same node)
        l1 = HACoordinator.try_acquire_or_renew_lease("leader-mono", holder_id="cp-1", ttl_seconds=10.0, now=2000.0)
        self.assertTrue(l1["is_leader"])
        self.assertEqual(l1["fencing_token"], 1)
        self.assertTrue(HACoordinator.release_lease("leader-mono", holder_id="cp-1"))
        l2 = HACoordinator.try_acquire_or_renew_lease("leader-mono", holder_id="cp-1", ttl_seconds=10.0, now=2001.0)
        self.assertTrue(l2["is_leader"])
        self.assertEqual(l2["fencing_token"], 2)

        # Real multi-process leadership fencing verification (two OS processes)
        proc_code = (
            "import sys, json; "
            "from pathlib import Path; "
            "from control_plane import config; "
            "from control_plane.ha_coordinator import HACoordinator; "
            "config.DB_PATH = Path(sys.argv[1]); "
            "res = HACoordinator.try_acquire_or_renew_lease('mp-leader', holder_id=sys.argv[2], ttl_seconds=15.0, now=5000.0); "
            "print(json.dumps(res))"
        )
        p1 = subprocess.check_output([sys.executable, "-c", proc_code, str(config.DB_PATH), "proc-a"], text=True)
        p2 = subprocess.check_output([sys.executable, "-c", proc_code, str(config.DB_PATH), "proc-b"], text=True)
        r1, r2 = json.loads(p1), json.loads(p2)
        self.assertTrue(r1["is_leader"])
        self.assertFalse(r2["is_leader"])
        self.assertEqual(r1["holder_id"], "proc-a")
        self.assertEqual(r2["holder_id"], "proc-a")

        # Reroute messages addressed to a dead replica once worker reconnects to a live replica
        from control_plane.db_backend import db_transaction
        with db_transaction(immediate=True) as (_conn, cur):
            cur.execute(
                """
                INSERT INTO workers_state (worker_id, hostname, region, status, connected_at, last_heartbeat, control_plane_node_id)
                VALUES ('w-reroute', 'h-rr', 'local', 'ONLINE', ?, ?, 'node-live')
                ON CONFLICT (worker_id) DO UPDATE SET status = 'ONLINE', control_plane_node_id = 'node-live'
                """,
                (time.time(), time.time()),
            )
        HACoordinator.enqueue_replica_message("node-dead", "w-reroute", {"cmd": "PING"})
        self.assertEqual(HACoordinator.reroute_dead_replica_messages(), 1)
        self.assertEqual(len(HACoordinator.fetch_pending_replica_messages("node-live")), 1)

        # Multi-replica startup recovery must NOT hijack tasks with active unexpired leases
        from control_plane.durable_scheduler import DurableScheduler
        DurableScheduler.enqueue_task({
            "task_id": "t-replica-live",
            "org_id": "org-ha",
            "app_name": "ha",
            "function_name": "fn",
            "payload_b64": "e30=",
        })
        live_claim = DurableScheduler.claim_next_task_for_worker("w-replica-a", lease_ttl=60.0)
        self.assertIsNotNone(live_claim)
        rec_summary = Database.prepare_startup_recovery()
        self.assertGreaterEqual(rec_summary["skipped_active_leases"], 1)
        from control_plane.db_backend import get_db
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT status FROM tasks WHERE task_id = 't-replica-live'")
            still_running = dict(cur.fetchone())
        finally:
            cur.close()
            conn.close()
        self.assertEqual(still_running["status"], "RUNNING")

        # Server-created Stripe payment binding, idempotency, and cumulative refund delta accounting
        org_info = Database.create_organization("Stripe Org")
        stripe_org_id = org_info["org_id"]
        binding = Database.create_payment_binding(stripe_org_id, 25.00, currency="usd")
        secret = "whsec_test_audit_123"
        ts = str(int(time.time()))

        def _post_stripe(payload_dict):
            raw = json.dumps(payload_dict).encode("utf-8")
            sig = hmac.new(secret.encode("utf-8"), f"{ts}.".encode("utf-8") + raw, hashlib.sha256).hexdigest()
            return asyncio.run(
                _asgi_request(
                    app,
                    "POST",
                    "/v1/billing/webhook/stripe",
                    headers={"Content-Type": "application/json", "Stripe-Signature": f"t={ts},v1={sig}"},
                    body=raw,
                )
            )

        with patch.object(cp_config, "STRIPE_WEBHOOK_SECRET", secret):
            # Unknown binding must fail 404 (cannot credit from metadata alone)
            st_unk, _ = _post_stripe({
                "id": "evt_unk",
                "type": "checkout.session.completed",
                "data": {"object": {"id": "cs_forged", "payment_status": "paid", "currency": "usd", "amount_total": 2500}},
            })
            self.assertEqual(st_unk, 404)

            # Valid server-created binding credit (with payment_intent_id recorded)
            evt = {
                "id": "evt_100",
                "type": "checkout.session.completed",
                "data": {
                    "object": {
                        "id": binding["binding_id"],
                        "payment_intent": "pi_test_100",
                        "charge": "ch_test_100",
                        "payment_status": "paid",
                        "currency": "usd",
                        "amount_total": 2500,
                    }
                },
            }
            st1, body1 = _post_stripe(evt)
            self.assertEqual(st1, 200)
            self.assertEqual(json.loads(body1.decode())["wallet"]["balance_cents"], 2500)

            # Duplicate event must NOT double-credit
            st2, body2 = _post_stripe(evt)
            self.assertEqual(st2, 200)
            self.assertEqual(json.loads(body2.decode())["wallet"]["balance_cents"], 2500)

            # Payment-level deduplication: a DIFFERENT event ID for the SAME binding_id must NOT double-credit!
            evt_diff_id = {**evt, "id": "evt_100_different_event_id"}
            st3, body3 = _post_stripe(evt_diff_id)
            self.assertEqual(st3, 200)
            self.assertEqual(json.loads(body3.decode())["status"], "ALREADY_SETTLED")
            self.assertEqual(json.loads(body3.decode())["wallet"]["balance_cents"], 2500)

            # Cumulative refund via payment_intent (without binding_id): first $10, then cumulative $15
            st_r1, body_r1 = _post_stripe({
                "id": "evt_ref_1",
                "type": "charge.refunded",
                "data": {"object": {"id": "ch_test_100", "payment_intent": "pi_test_100", "currency": "usd", "amount_refunded": 1000}},
            })
            self.assertEqual(st_r1, 200)
            self.assertEqual(json.loads(body_r1.decode())["wallet"]["balance_cents"], 1500)

            st_r2, body_r2 = _post_stripe({
                "id": "evt_ref_2",
                "type": "charge.refunded",
                "data": {"object": {"id": "ch_test_100", "payment_intent": "pi_test_100", "currency": "usd", "amount_refunded": 1500}},
            })
            self.assertEqual(st_r2, 200)
            self.assertEqual(json.loads(body_r2.decode())["wallet"]["balance_cents"], 1000)

    def test_live_multiprocess_control_plane_failover_and_worker_execution(self):
        import json
        import shutil
        import socket
        import subprocess
        import sys
        import urllib.request
        import uuid

        pg_url = (
            os.getenv("FERELD_TEST_POSTGRES_URL")
            or os.getenv("FERELD_POSTGRES_TEST_URL")
            or os.getenv("FERELD_TEST_DATABASE_URL")
            or os.getenv("FERELD_DATABASE_URL")
            or ""
        ).strip()
        if not pg_url.startswith("postgres"):
            if os.getenv("FERELD_REQUIRE_POSTGRES") == "1":
                self.fail("PostgreSQL URL missing while FERELD_REQUIRE_POSTGRES=1")
            self.skipTest("PostgreSQL URL not configured for multi-process control-plane failover test")
        require_live = os.getenv("FERELD_REQUIRE_LIVE_DOCKER") == "1"
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True).returncode != 0:
            if require_live:
                self.fail("Docker daemon unavailable while FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest("Docker daemon unavailable")
        def _free_port() -> int:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", 0))
                return int(s.getsockname()[1])

        p1 = _free_port()
        p2 = _free_port()
        api_key = f"om_live_{uuid.uuid4().hex}"
        cluster_token = f"fereld_cluster_{uuid.uuid4().hex}"
        repo_root = str(Path(__file__).resolve().parent.parent)
        runtime_python = sys.executable
        if subprocess.run(
            [runtime_python, "-c", "import uvicorn, websockets, docker, fereld"],
            cwd=repo_root,
            env={**os.environ, "PYTHONPATH": f"{repo_root}{os.pathsep}{os.path.join(repo_root, 'sdk')}"},
            capture_output=True,
        ).returncode != 0:
            venv_py = os.path.join(repo_root, ".venv", "bin", "python")
            if os.path.exists(venv_py) and subprocess.run(
                [venv_py, "-c", "import uvicorn, websockets, docker, fereld"],
                cwd=repo_root,
                env={**os.environ, "PYTHONPATH": f"{repo_root}{os.pathsep}{os.path.join(repo_root, 'sdk')}"},
                capture_output=True,
            ).returncode == 0:
                runtime_python = venv_py
            else:
                if require_live:
                    self.fail("uvicorn/websockets/docker/fereld unavailable while FERELD_REQUIRE_LIVE_DOCKER=1")
                self.skipTest("uvicorn/websockets/docker/fereld not installed in active Python or .venv")

        # Cloudpickle payloads must be produced and executed with the same Python minor version.
        smoke_image = subprocess.check_output(
            [runtime_python, "-c", "import sys; print(f'python:{sys.version_info.major}.{sys.version_info.minor}-slim')"],
            text=True,
        ).strip()
        if subprocess.run(["docker", "image", "inspect", smoke_image], capture_output=True).returncode != 0:
            if require_live:
                self.fail(f"{smoke_image} missing while FERELD_REQUIRE_LIVE_DOCKER=1")
            self.skipTest(f"{smoke_image} not cached locally")

        base_env = {
            **os.environ,
            "PYTHONPATH": f"{repo_root}{os.pathsep}{os.path.join(repo_root, 'sdk')}",
            "FERELD_DATABASE_URL": pg_url,
            "FERELD_API_KEY": api_key,
            "FERELD_CLUSTER_TOKEN": cluster_token,
            "FERELD_HOST": "127.0.0.1",
            "no_proxy": "127.0.0.1,localhost",
            "NO_PROXY": "127.0.0.1,localhost",
        }
        procs = []

        def _urlopen(req_or_url, timeout: float = 2.0):
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            return opener.open(req_or_url, timeout=timeout)

        def _wait_ready(proc, port: int, timeout: float = 25.0):
            deadline = time.monotonic() + timeout
            while time.monotonic() < timeout + (deadline - timeout):
                if proc.poll() is not None:
                    out = proc.stdout.read() if proc.stdout else ""
                    self.fail(f"Control plane on port {port} exited early ({proc.returncode}):\n{out}")
                try:
                    with _urlopen(f"http://127.0.0.1:{port}/health/ready", timeout=2) as r:
                        if r.status == 200:
                            return
                except Exception:
                    time.sleep(0.25)
            out = ""
            if proc.poll() is None:
                proc.terminate()
                try:
                    out = proc.communicate(timeout=3)[0] or ""
                except Exception:
                    pass
            elif proc.stdout:
                out = proc.stdout.read() or ""
            self.fail(f"Control plane on port {port} never became ready:\n{out}")

        def _wait_workers(port: int, min_count: int, region: str, timeout: float = 25.0):
            deadline = time.monotonic() + timeout
            req = urllib.request.Request(
                f"http://127.0.0.1:{port}/api/status",
                headers={"Authorization": f"Bearer {api_key}"},
            )
            while time.monotonic() < deadline:
                try:
                    with _urlopen(req, timeout=2) as r:
                        if r.status == 200:
                            data = json.loads(r.read().decode("utf-8"))
                            matched = [w for w in data.get("workers", []) if w.get("region") == region]
                            if len(matched) >= min_count:
                                return
                except Exception:
                    pass
                time.sleep(0.25)
            self.fail(f"Expected >= {min_count} workers in region '{region}' on port {port}")

        def _run_sdk_task(port: int, region: str, value: int) -> dict:
            code = (
                "import os, fereld\n"
                "app = fereld.App('mp-failover-e2e')\n"
                f"@app.function(image='{smoke_image}', region='{region}', timeout=45)\n"
                "def square(v):\n"
                "    return {'answer': v * v, 'docker': os.path.exists('/.dockerenv')}\n"
                f"res = square.remote({value})\n"
                f"assert res == {{'answer': {value * value}, 'docker': True}}, res\n"
                "print(res['answer'])\n"
            )
            env = {**base_env, "FERELD_CONTROL_PLANE_URL": f"http://127.0.0.1:{port}"}
            out = subprocess.run(
                [runtime_python, "-c", code],
                cwd=repo_root,
                env=env,
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(out.returncode, 0, f"SDK task failed:\nSTDOUT:\n{out.stdout}\nSTDERR:\n{out.stderr}")
            return {"answer": int(out.stdout.strip().splitlines()[-1])}

        try:
            cp1 = subprocess.Popen(
                [runtime_python, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(p1)],
                cwd=repo_root,
                env={**base_env, "FERELD_PORT": str(p1)},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            procs.append(cp1)
            _wait_ready(cp1, p1)

            for _ in range(2):
                w = subprocess.Popen(
                    [runtime_python, "-u", "agent/worker.py", "--server", f"http://127.0.0.1:{p1}", "--region", "mp-e2e-1", "--max-containers", "1"],
                    cwd=repo_root,
                    env=base_env,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                )
                procs.append(w)
            _wait_workers(p1, 2, "mp-e2e-1")

            res1 = _run_sdk_task(p1, "mp-e2e-1", 9)
            self.assertEqual(res1["answer"], 81)

            # Simulate control-plane 1 failure & failover to control-plane 2 sharing the same PostgreSQL DB
            cp1.terminate()
            cp1.wait(timeout=10)

            cp2 = subprocess.Popen(
                [runtime_python, "-m", "uvicorn", "control_plane.main:app", "--host", "127.0.0.1", "--port", str(p2)],
                cwd=repo_root,
                env={**base_env, "FERELD_PORT": str(p2)},
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            procs.append(cp2)
            _wait_ready(cp2, p2)

            w3 = subprocess.Popen(
                [runtime_python, "-u", "agent/worker.py", "--server", f"http://127.0.0.1:{p2}", "--region", "mp-e2e-2", "--max-containers", "1"],
                cwd=repo_root,
                env=base_env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
            procs.append(w3)
            _wait_workers(p2, 1, "mp-e2e-2")

            res2 = _run_sdk_task(p2, "mp-e2e-2", 12)
            self.assertEqual(res2["answer"], 144)
        finally:
            for p in procs:
                if p.poll() is None:
                    p.terminate()
            for p in procs:
                try:
                    p.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    p.kill()
                if p.stdout:
                    p.stdout.close()

    def test_live_postgres_backup_and_disaster_recovery(self):
        import shutil
        import subprocess
        import tempfile
        import uuid
        from urllib.parse import urlparse, urlunparse

        pg_url = (
            os.getenv("FERELD_TEST_POSTGRES_URL")
            or os.getenv("FERELD_POSTGRES_TEST_URL")
            or os.getenv("FERELD_TEST_DATABASE_URL")
            or ""
        ).strip()
        if not pg_url.startswith("postgres"):
            if os.getenv("FERELD_REQUIRE_POSTGRES") == "1":
                self.fail("PostgreSQL URL missing while FERELD_REQUIRE_POSTGRES=1")
            self.skipTest("PostgreSQL URL not configured")
        if not shutil.which("pg_dump") or not shutil.which("psql"):
            self.skipTest("pg_dump / psql CLI not installed")

        import psycopg
        parsed = urlparse(pg_url)
        admin_url = urlunparse(parsed._replace(path="/postgres"))
        dr_db = f"fereld_dr_{uuid.uuid4().hex[:10]}"
        dr_url = urlunparse(parsed._replace(path=f"/{dr_db}"))

        with psycopg.connect(admin_url, autocommit=True) as conn:
            conn.execute(f"CREATE DATABASE {dr_db}")
        try:
            with patch.object(config, "DATABASE_URL", dr_url):
                from control_plane.database import Database, init_db
                init_db()
                org_id = Database.create_organization("dr-org")["org_id"]
                key_tok = Database.create_api_key("dr-key", org_id=org_id, role="member")["token"]
                Database.topup_wallet(org_id, 25.0)

            with tempfile.TemporaryDirectory() as tmpdir:
                dump_file = os.path.join(tmpdir, "dr_backup.sql")
                subprocess.run(
                    ["pg_dump", "--no-owner", "--no-privileges", "-f", dump_file, dr_url],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )
                with psycopg.connect(admin_url, autocommit=True) as conn:
                    conn.execute(f"DROP DATABASE {dr_db} WITH (FORCE)")
                    conn.execute(f"CREATE DATABASE {dr_db}")
                subprocess.run(
                    ["psql", "-v", "ON_ERROR_STOP=1", "-f", dump_file, dr_url],
                    check=True,
                    capture_output=True,
                    text=True,
                    timeout=30,
                )

            with patch.object(config, "DATABASE_URL", dr_url):
                from control_plane.database import Database
                self.assertEqual(Database.validate_token(key_tok)["org_id"], org_id)
                self.assertEqual(Database.get_wallet(org_id)["balance_usd"], 25.0)
        finally:
            with psycopg.connect(admin_url, autocommit=True) as conn:
                conn.execute(f"DROP DATABASE IF EXISTS {dr_db} WITH (FORCE)")

    def test_postgres_connection_pool_reconnect_recovery_and_gitlab_webhook(self):
        import asyncio
        import json
        from starlette.requests import Request
        from control_plane.routes.hosting import gitlab_webhook
        from fastapi import HTTPException

        # 1. GitLab webhook validation + replay deduplication + Merge Request normalization
        async def _call_gitlab(tok: str, body: dict, *, event: str = "Push Hook", uuid_hdr: str = "gl-1"):
            raw = json.dumps(body).encode("utf-8")

            async def _recv():
                return {"type": "http.request", "body": raw, "more_body": False}

            req = Request({"type": "http", "method": "POST", "path": "/v1/hosting/webhooks/gitlab", "headers": []}, _recv)
            return await gitlab_webhook(req, x_gitlab_token=tok, x_gitlab_event=event, x_gitlab_event_uuid=uuid_hdr)

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("FERELD_GITLAB_WEBHOOK_SECRET", None)
            with self.assertRaises(HTTPException) as ctx503:
                asyncio.run(_call_gitlab("tok", {}))
            self.assertEqual(ctx503.exception.status_code, 503)

        with patch.dict(os.environ, {"FERELD_GITLAB_WEBHOOK_SECRET": "gl-secret"}):
            with self.assertRaises(HTTPException) as ctx401:
                asyncio.run(_call_gitlab("wrong", {}))
            self.assertEqual(ctx401.exception.status_code, 401)
            # Missing delivery UUID rejected
            with self.assertRaises(HTTPException) as ctx_empty:
                asyncio.run(_call_gitlab("gl-secret", {}, uuid_hdr=""))
            self.assertEqual(ctx_empty.exception.status_code, 401)
            # First delivery accepted
            res = asyncio.run(
                _call_gitlab(
                    "gl-secret",
                    {"project": {"git_http_url": "https://gitlab.example.com/a/b.git"}, "ref": "refs/heads/main", "checkout_sha": "abc123"},
                    uuid_hdr="gl-uuid-1",
                )
            )
            self.assertEqual(res["status"], "ACCEPTED")
            self.assertEqual(res["delivery_id"], "gl-uuid-1")
            # Replay of same UUID rejected with 401
            with self.assertRaises(HTTPException) as ctx_replay:
                asyncio.run(
                    _call_gitlab(
                        "gl-secret",
                        {"project": {"git_http_url": "https://gitlab.example.com/a/b.git"}, "ref": "refs/heads/main", "checkout_sha": "abc123"},
                        uuid_hdr="gl-uuid-1",
                    )
                )
            self.assertEqual(ctx_replay.exception.status_code, 401)
            # Closed MR ignored cleanly
            res_mr_close = asyncio.run(
                _call_gitlab(
                    "gl-secret",
                    {"object_attributes": {"iid": 42, "action": "close", "target_branch": "main"}},
                    event="Merge Request Hook",
                    uuid_hdr="gl-uuid-mr-close",
                )
            )
            self.assertEqual(res_mr_close["status"], "IGNORED")
            # Open MR normalized with pr_number & head sha
            with patch("control_plane.hosting.HostingPlatform.trigger_webhook_deployments", return_value=[{"task_id": "t-mr"}]) as m_trig:
                res_mr_open = asyncio.run(
                    _call_gitlab(
                        "gl-secret",
                        {
                            "project": {"git_http_url": "https://gitlab.example.com/a/b.git"},
                            "object_attributes": {
                                "iid": 42,
                                "action": "open",
                                "target_branch": "main",
                                "source_branch": "feat-x",
                                "last_commit": {"id": "deadbeef"},
                            },
                        },
                        event="Merge Request Hook",
                        uuid_hdr="gl-uuid-mr-open",
                    )
                )
                self.assertEqual(res_mr_open["status"], "ACCEPTED")
                ev, norm_payload = m_trig.call_args[0]
                self.assertEqual(ev, "pull_request")
                self.assertEqual(norm_payload["pull_request"]["number"], 42)
                self.assertEqual(norm_payload["pull_request"]["head"]["sha"], "deadbeef")

        # 2. Live PostgreSQL connection pool recovery after connection close/drop
        pg_url = (
            os.getenv("FERELD_TEST_POSTGRES_URL")
            or os.getenv("FERELD_POSTGRES_TEST_URL")
            or os.getenv("FERELD_TEST_DATABASE_URL")
            or ""
        ).strip()
        if not pg_url.startswith("postgres"):
            if os.getenv("FERELD_REQUIRE_POSTGRES") == "1":
                self.fail("PostgreSQL URL missing while FERELD_REQUIRE_POSTGRES=1")
            self.skipTest("PostgreSQL URL not configured")

        with patch.object(config, "DATABASE_URL", pg_url):
            from control_plane.db_backend import get_db

            c1 = get_db()
            c1.close()
            # Next connection from pool must succeed transparently
            c2 = get_db()
            try:
                row = c2.execute("SELECT 1 AS ok").fetchone()
                self.assertEqual(row["ok"], 1)
            finally:
                c2.close()

    def test_db_connection_context_manager_propagates_commit_failure(self):
        from unittest.mock import MagicMock
        from control_plane.db_backend import UnifiedConnection

        raw = MagicMock()
        raw.commit.side_effect = RuntimeError("disk full / serialization failure")
        conn = UnifiedConnection(raw, pg=False, pool=None)
        with self.assertRaisesRegex(RuntimeError, "serialization failure"):
            with conn:
                pass
        raw.rollback.assert_called_once()
        raw.close.assert_called_once()


if __name__ == "__main__":
    unittest.main()
