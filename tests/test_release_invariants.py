"""Release invariants exercised against disposable stores and real processes."""
import asyncio
import json
import logging
import os
import shutil
import socket
import subprocess
import uuid
import sqlite3
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from control_plane import migrations
from control_plane.agent_platform import AgentPlatform, InferenceEngineAdapter, TemporalWorkflowAdapter
from control_plane.database import Database
from control_plane.db_backend import get_db, _translate_qmarks_to_pg
from control_plane.durable_scheduler import (
    DurableScheduler as Scheduler, PersistentWorkflowEngine as DAG,
    _parse_gpu_requirement, parse_memory_gb,
)
from control_plane.gpu_manager import GPUInventoryManager
from control_plane.ha_coordinator import HACoordinator as HA
from control_plane.hosting import HostingPlatform as Hosting
from control_plane.observability import JsonLogFormatter, UrlSecretRedactionFilter
from control_plane.security import (
    AuditLog, SlidingWindowRateLimiter, WorkerIdentityManager as Identity,
    decrypt_secret_payload, decrypt_task_env, decrypt_task_secrets, validate_outbound_url,
)
from tests._isolated_db import IsolatedDatabaseTestCase


class ReleaseInvariants(IsolatedDatabaseTestCase):
    def test_schema_roundtrip_and_downgrade_detection(self):
        latest = migrations.MIGRATIONS[-1].version
        self.assertFalse(migrations.rollback_migration(latest + 1))
        for version in range(latest, 1, -1):
            with self.subTest(version=version):
                self.assertEqual(migrations.get_schema_version(), version)
                self.assertTrue(migrations.rollback_migration(version))
        self.assertEqual(migrations.get_schema_version(), 1)
        migrations.run_migrations(target_version=3)
        self.assertEqual(migrations.get_schema_version(), 3)
        migrations.run_migrations()
        self.assertTrue(migrations.get_schema_status()["compatible"])
        with get_db() as db:
            db.execute("INSERT INTO schema_migrations VALUES (?, 'future', 'unknown', 1)", (latest + 1,))
        status = migrations.get_schema_status()
        self.assertFalse(status["compatible"])
        self.assertEqual(status["unknown"], [latest + 1])

    def test_changed_migration_stops_upgrade(self):
        with get_db() as db:
            db.execute("UPDATE schema_migrations SET checksum = 'changed' WHERE version = 1")
        with self.assertRaisesRegex(RuntimeError, "checksum"):
            migrations.run_migrations()

    def test_transaction_rollback_and_bound_parameters(self):
        with self.assertRaises(sqlite3.IntegrityError):
            with get_db() as db, db.cursor() as cur:
                cur.execute("INSERT INTO organizations VALUES ('a', 'A', 1)")
                self.assertIsNotNone(cur.lastrowid)
                cur.execute("INSERT INTO organizations VALUES ('a', 'duplicate', 2)")
        with get_db() as db, db.cursor() as cur:
            self.assertEqual(list(cur.execute("SELECT * FROM organizations WHERE org_id = 'a'")), [])
        query = """SELECT 'isn''t ?' AS "col?", ?"""
        self.assertEqual(_translate_qmarks_to_pg(query), """SELECT 'isn''t ?' AS "col?", %s""")

    def test_restore_rejects_missing_source_and_blank_target(self):
        path = Path(self._tmp.name) / "snapshot"
        with self.assertRaises(FileNotFoundError):
            Scheduler.restore_database(str(path))
        Scheduler.backup_database(str(path))
        with self.assertRaises(ValueError):
            Scheduler.restore_database(str(path), " ")

    def test_invitation_revocation_preserves_other_tenant_and_consumption(self):
        invite = Identity.mint_enrollment_token()
        self.assertFalse(Identity.revoke_invitation(invite["invitation_id"], "foreign"))
        self.assertTrue(Identity.revoke_invitation(invite["invitation_id"], "default-org"))
        self.assertIsNone(Identity.enroll_worker(invite["enrollment_token"], "worker"))
        token = Identity.mint_enrollment_token(max_uses=2)["enrollment_token"]
        self.assertIsNotNone(Identity.enroll_worker(token, "w"))
        self.assertIsNone(Identity.enroll_worker(token, "w"))
        self.assertIsNotNone(Identity.enroll_worker(token, "other"))
        self.assertTrue(Identity.revoke_worker("w"))
        self.enqueue("queued")
        self.assertIsNone(Scheduler.claim_next_task_for_worker("w"))
        self.assertEqual(Scheduler.claim_next_task_for_worker("other")["task_id"], "queued")

    def test_secret_metadata_and_corrupt_envelope(self):
        Database.save_secret("key", {"SECRET": "sensitive-value"})
        listed = Database.list_secrets()
        self.assertEqual(listed[0]["keys"], ["SECRET"])
        self.assertNotIn("sensitive-value", json.dumps(listed))
        self.assertEqual(Database.list_secrets("foreign"), [])
        self.assertEqual(decrypt_secret_payload(""), {})
        self.assertEqual(decrypt_task_env(None), {})
        self.assertEqual(decrypt_task_secrets(None), [])
        with self.assertRaises(ValueError):
            decrypt_secret_payload("enc_v1:incomplete")
        with self.assertRaises(ValueError):
            validate_outbound_url("https:///missing-host")

    def test_audit_chain_detects_broken_link(self):
        for action in ("create", "remove"):
            AuditLog.record(actor_id="operator", actor_role="admin", action=action, resource_type="job")
        rows = AuditLog.list_logs(None)
        self.assertGreaterEqual(len(rows), 2)
        self.assertTrue(AuditLog.verify_chain()["valid"])
        with get_db() as db:
            db.execute("UPDATE audit_logs SET prev_hash = 'wrong' WHERE id = ?", (rows[0]["id"],))
        self.assertEqual(AuditLog.verify_chain()["reason"], "prev_hash_mismatch")

    def test_log_filter_protects_mapping_arguments_and_structured_fields(self):
        try:
            raise ValueError("invalid document")
        except ValueError:
            import sys
            record = logging.LogRecord("service", logging.ERROR, __file__, 1, "%(url)s",
                                       ({"url": "/status?token=private-value"},), sys.exc_info())
        record.fields = {"password": "private-value"}
        self.assertTrue(UrlSecretRedactionFilter().filter(record))
        line = JsonLogFormatter().format(record)
        self.assertNotIn("private-value", line)
        self.assertIn("invalid document", json.loads(line)["exception"])

    def test_rate_window_expires(self):
        limiter = SlidingWindowRateLimiter(1, 0.05)
        self.assertTrue(limiter.allow("a")[0])
        self.assertFalse(limiter.allow("a")[0])
        time.sleep(0.08)
        self.assertTrue(limiter.allow("a")[0])

    def test_rejected_approval_and_expired_workspace(self):
        wid = AgentPlatform.create_workspace("tenant", ttl_seconds=-1)["workspace_id"]
        with self.assertRaises(ValueError):
            AgentPlatform.save_checkpoint(wid, "other", {})
        for tenant in ("tenant", "other"):
            with self.assertRaises(ValueError):
                AgentPlatform.resume_workspace(wid, tenant)
        gid = AgentPlatform.request_approval("tenant", "publish")["gate_id"]
        with self.assertRaises(ValueError):
            AgentPlatform.resolve_approval(gid, "other", True)
        with self.assertRaises(PermissionError):
            AgentPlatform.consume_approval(gid, "tenant", "publish", {}, "invalid")
        AgentPlatform.resolve_approval(gid, "tenant", True)
        with self.assertRaises(PermissionError):
            AgentPlatform.consume_approval(gid, "tenant", "publish", {}, "invalid")
        expired = AgentPlatform.request_approval("tenant", "remove", ttl_seconds=1)["gate_id"]
        time.sleep(1.02)
        with self.assertRaises(ValueError):
            AgentPlatform.resolve_approval(expired, "tenant", True)

    def test_temporal_rejects_incomplete_actions_offline(self):
        for step in ({}, {"action": "sleep"}, {"action": "run_task"}, {"action": "http_check"}):
            with self.subTest(step=step), self.assertRaises(ValueError):
                asyncio.run(TemporalWorkflowAdapter.execute_workflow(org_id="org", workflow_name="flow", steps=[step]))

    def test_invalid_workflows_leave_no_run(self):
        valid = {"step_id": "a", "action": "compute"}
        for steps in ([], [1], [valid, valid], [{"step_id": "a"}], [dict(valid, depends_on="a")],
                      [dict(valid, max_retries=True)], [dict(valid, depends_on=["unknown"])]):
            with self.subTest(steps=steps), self.assertRaises(ValueError):
                DAG.create_run("org", "flow", steps)
        self.assertIsNone(DAG.get_run("missing", "org"))
        with get_db() as db:
            self.assertEqual(db.execute("SELECT count(*) AS n FROM dag_workflow_runs").fetchone()["n"], 0)

    def test_transfer_can_be_withdrawn_before_renewal(self):
        self.assertFalse(HA.still_leader(1, lease_name="absent"))
        with self.assertRaises(ValueError):
            HA.request_lease_transfer("")
        HA.request_lease_transfer("new", now=100)
        self.assertEqual(HA.get_pending_transfer(now=101)["target_id"], "new")
        self.assertTrue(HA.cancel_lease_transfer())
        self.assertIsNone(HA.get_pending_transfer(now=102))

    def test_resource_units_and_reservation_limits(self):
        self.assertEqual(parse_memory_gb("1048576KiB"), 1)
        self.assertEqual(parse_memory_gb("1TiB"), 1024)
        self.assertEqual(parse_memory_gb(None), 0.25)
        for count in (2, "2"):
            self.assertEqual(_parse_gpu_requirement(count), (2, None))
        self.assertEqual(GPUInventoryManager.reserve_worker_gpus("worker", "job", False), [])
        self.assertEqual(GPUInventoryManager.reserve_worker_gpus("worker", "job", True), [])
        Scheduler.upsert_worker_state("worker", "host", gpus=[None, {"uuid": "g", "vram_total_mb": "N/A", "vram_free_mb": "N/A"}])
        self.assertEqual(GPUInventoryManager.list_devices("worker")[0]["vram_free_mb"], 0)

    def enqueue(self, tid, org_id='default-org', **kwargs):
        return Scheduler.enqueue_task(dict(task_id=tid, app_name="app", function_name="work", image="python",
                                           payload_b64="e30=", org_id=org_id, **kwargs))

    def test_quota_admission_and_each_resource_boundary(self):
        Scheduler.set_org_quota("default-org", max_queued_tasks=1)
        self.assertTrue(Scheduler.check_admission_control("default-org")[0])
        self.enqueue("first", cpu=1, memory="1GiB", gpu="A100")
        self.assertFalse(Scheduler.check_admission_control("default-org")[0])
        self.assertTrue(Scheduler.check_admission_control("another")[0])
        for key in ("max_concurrent_tasks", "max_cpu", "max_ram_gb", "max_gpus"):
            with self.subTest(quota=key):
                Scheduler.set_org_quota("default-org", **{key: 0})
                self.assertIsNone(Scheduler.claim_next_task_for_worker("w", worker_gpus=[{"name": "A100"}]))
        Scheduler.set_org_quota("default-org")
        self.assertIsNotNone(Scheduler.claim_next_task_for_worker("w", worker_gpus=[{"name": "A100"}]))

    def test_reconnect_keeps_only_fenced_live_attempts(self):
        Scheduler.upsert_worker_state("w", "host")
        HA.set_worker_owner_node("w")
        self.enqueue("a")
        self.enqueue("b")
        a, b = [Scheduler.claim_next_task_for_worker("w", cpu_count=4) for _ in range(2)]
        result = Scheduler.reclaim_expired_leases(worker_id="w", live_attempts={a["attempt_id"]: a["fencing_token"]})
        self.assertEqual(result["kept"], 1)
        self.assertEqual([t["task_id"] for t in result["requeued"]], [b["task_id"]])
        self.assertTrue(Scheduler.complete_task_attempt(a["task_id"], "w", "e30=", attempt_id=a["attempt_id"])["accepted"])
        self.assertFalse(Scheduler.complete_task_attempt(b["task_id"], "w", "e30=", attempt_id=b["attempt_id"])["accepted"])
        self.assertEqual(Scheduler.claim_next_task_for_worker("w")["attempt_count"], 2)
        HA.set_worker_owner_node("w", "other")
        self.assertEqual(Scheduler.reclaim_expired_leases(worker_id="w", live_attempts={}, disconnect=True)["requeued"], [])

    def test_restart_and_completion_race_never_resurrects_completed_task(self):
        self.enqueue("a")
        task = Scheduler.claim_next_task_for_worker("worker", lease_ttl=-1)
        with ThreadPoolExecutor(2) as pool:
            done = pool.submit(Scheduler.complete_task_attempt, "a", "worker", "e30=", attempt_id=task["attempt_id"])
            pool.submit(Database.prepare_startup_recovery).result()
        with get_db() as db:
            row = db.execute("SELECT status,attempt_count FROM tasks WHERE task_id='a'").fetchone()
            attempt = db.execute("SELECT status FROM task_attempts WHERE task_id='a'").fetchone()
        self.assertEqual(row["status"], "COMPLETED" if done.result()["accepted"] else "QUEUED")
        self.assertEqual(attempt["status"], "COMPLETED" if done.result()["accepted"] else "LEASE_EXPIRED")
        self.assertEqual(row["attempt_count"], 1)

    def test_replayed_workflow_reports_preserve_terminal_state(self):
        Database.save_workflow({"workflow_id": "flow", "status": "INTERRUPTED"})
        Database.update_workflow_step("flow", "compute", "a", "COMPLETED")
        self.assertEqual(Database.get_workflow("flow")["status"], "RUNNING")
        for _ in range(2):
            Database.finish_workflow("flow", "default-org", "COMPLETED", 123)
        with self.assertRaises(ValueError):
            Database.update_workflow_step("flow", "compute", "a", "FAILED")
        with self.assertRaises(ValueError):
            Database.finish_workflow("flow", "other", "COMPLETED", 123)
        self.assertEqual(Database.get_workflow("flow")["status"], "COMPLETED")

    def test_stale_worker_cannot_commit_either_terminal_outcome(self):
        self.enqueue("a", idempotency_key="job")
        duplicate = self.enqueue("b", idempotency_key="job")
        self.assertTrue(duplicate["deduplicated"])
        self.assertEqual(duplicate["task"]["task_id"], "a")
        a = Scheduler.claim_next_task_for_worker("w")
        for report in (Scheduler.complete_task_attempt, Scheduler.fail_task_attempt):
            for worker, fields, reason in [
                ("other", {}, "unauthorized_worker"),
                ("w", {"attempt_id": "previous"}, "attempt_id_mismatch"),
                ("w", {"fencing_token": a["fencing_token"] + 1}, "fencing_token_mismatch"),
            ]:
                self.assertEqual(report("a", worker, "e30=", **fields)["reason"], reason)
        self.assertTrue(Scheduler.complete_task_attempt("a", "w", "e30=", attempt_id=a["attempt_id"])["accepted"])
        self.assertEqual(Scheduler.fail_task_attempt("a", "w", "lost")["reason"], "stale_status_COMPLETED")
        self.assertIsNone(Scheduler.claim_next_task_for_worker("w"))

    def test_placement_and_function_limit_release_on_completion(self):
        self.enqueue("a", region="east", cpu=2, memory="2GiB", concurrency_limit=1)
        claim = Scheduler.claim_next_task_for_worker
        self.assertIsNone(claim("w", worker_region="west", cpu_count=4, ram_gb=4))
        self.assertIsNone(claim("w", worker_region="east", cpu_count=1, ram_gb=4))
        self.assertIsNone(claim("w", worker_region="east", cpu_count=4, ram_gb=1))
        a = claim("w", worker_region="east", cpu_count=4, ram_gb=4)
        self.enqueue("b", concurrency_limit=1)
        self.assertIsNone(claim("second"))
        self.assertIsNone(claim("w", max_containers=1))
        self.enqueue("other", org_id="another", concurrency_limit=1)
        self.assertEqual(claim("third")["task_id"], "other")
        self.assertTrue(Scheduler.complete_task_attempt("a", "w", "e30=", attempt_id=a["attempt_id"])["accepted"])
        self.assertEqual(claim("second")["task_id"], "b")
        with self.assertRaises(ValueError):
            Scheduler.reclaim_expired_leases(worker_id="second")

    def test_retention_keeps_tail_and_preserves_unreadable_logs(self):
        self.enqueue("a")
        self.enqueue("b")
        with get_db() as db:
            db.execute("UPDATE tasks SET logs = ? WHERE task_id='a'", (json.dumps(["a", "b", "c"]),))
            db.execute("UPDATE tasks SET logs = 'broken' WHERE task_id='b'")
            db.commit()
        self.assertEqual(Scheduler.purge_expired_tasks_and_logs(max_logs_per_task=2)["trimmed_logs"], 1)
        with get_db() as db:
            rows = {r["task_id"]: r["logs"] for r in db.execute("SELECT task_id, logs FROM tasks").fetchall()}
        self.assertEqual(json.loads(rows["a"]), ["b", "c"])
        self.assertEqual(rows["b"], "broken")

    def test_registry_port_survives_digest_pinning(self):
        digest = "sha256:" + "f" * 64
        pinned = "localhost:5000/org/image@" + digest
        self.assertEqual(Hosting._immutable_image_ref("localhost:5000/org/image:latest", digest), pinned)
        self.assertEqual(Hosting._immutable_image_ref("app", pinned), pinned)
        self.assertEqual(Hosting._immutable_image_ref("app:tag", ""), "app:tag")

    def test_reject_unowned_deployments(self):
        self.assertFalse(Hosting.verify_github_webhook(b"{}", "", "secret", "id", "push"))
        self.assertEqual(Hosting.trigger_webhook_deployments("push", {}), [])
        self.assertEqual(Hosting.trigger_webhook_deployments("pull_request", {
            "repository": {"html_url": "https://example.org/project"},
            "pull_request": {"base": {"ref": "main"}},
        }), [])
        self.assertEqual(Hosting.get_environment_variables("missing", "other"), {})
        self.assertIsNone(Hosting.select_target_worker())
        with self.assertRaises(ValueError):
            Hosting.execute_webhook_deploy_task({"app_id": "missing"}, "other")
        with self.assertRaises(ValueError):
            Hosting.provision_managed_service("org", "p", "e", "unknown", "svc")
        with self.assertRaises(RuntimeError):
            Hosting._assert_webhook_task_lease("missing", "owner", 1)
        with self.assertRaises(RuntimeError):
            Hosting._assert_lease_held("deploy", "owner", 1)

    def test_docker_health_and_network_lifecycle(self):
        if not shutil.which("docker") or subprocess.run(["docker", "info"], capture_output=True, timeout=20).returncode:
            if os.getenv("FERELD_REQUIRE_LIVE_DOCKER") == "1":
                self.fail("Docker required")
            self.skipTest("Docker unavailable")
        name = "fereld-check-" + uuid.uuid4().hex
        primary = name + "-net"
        for network in (primary, Hosting.org_network_name(name)):
            self.addCleanup(Hosting.remove_network_if_empty, network)
        self.addCleanup(subprocess.run, ["docker", "rm", "-f", name], capture_output=True, timeout=30)
        opts = {"command": ["python", "-m", "http.server", "8080"], "network": {"name": primary},
                "healthcheck": {"cmd": "python -c 'import urllib.request; urllib.request.urlopen(\"http://127.0.0.1:8080/\")'",
                                "interval": "1s", "timeout": "3s", "retries": 5}}
        result = Hosting._launch_and_check(name, "python:3.10-slim", {"org_id": name}, {}, opts, None)
        self.assertTrue(result["healthy"], result)
        self.assertTrue(Hosting._managed_service_ready(name, "http", result["host_port"], timeout=5))
        self.assertFalse(Hosting.remove_network_if_empty(primary))
        with self.assertRaises(RuntimeError):
            Hosting.connect_network(name, name + "-absent", [])
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=True, timeout=30)
        self.assertFalse(Hosting._wait_docker_health(name, 5))
        broken = Hosting._launch_and_check(name, "python:3.10-slim", {"org_id": name}, {},
                                           {**opts, "entrypoint": "/missing-executable"}, None)
        self.assertFalse(broken["ok"])
        self.assertFalse(broken["healthy"])
        self.assertNotEqual(subprocess.run(["docker", "container", "inspect", name],
                                           capture_output=True, timeout=15).returncode, 0)
        self.assertTrue(Hosting.remove_network_if_empty(primary))

    def test_inference_connection_refusal_does_not_fabricate_output(self):
        with socket.socket() as endpoint:
            endpoint.bind(("127.0.0.1", 0))
            key = "FERELD_VLLM_URL"
            previous = os.environ.get(key)
            os.environ[key] = f"http://127.0.0.1:{endpoint.getsockname()[1]}/v1"
            try:
                args = dict(engine="vllm", org_id="org", request_body={"messages": []},
                            api_key=uuid.uuid4().hex, timeout=2)
                with self.assertRaisesRegex(RuntimeError, "connection error"):
                    InferenceEngineAdapter.forward_chat_completion(**args)
                with self.assertRaisesRegex(RuntimeError, "connection error"):
                    list(InferenceEngineAdapter.stream_chat_completion(**args))
            finally:
                if previous is None:
                    del os.environ[key]
                else:
                    os.environ[key] = previous

    def test_csv_conversation_cases_preserve_ids_and_reject_duplicate_headers(self):
        from fereld.ai_reliability import load_ai_suite

        root = Path(self._tmp.name)
        suite = root / "suite.yaml"
        suite.write_text("endpoint: http://127.0.0.1/ask\nconversation_field: session\ncases_csv: cases.csv\n")
        cases = root / "cases.csv"
        cases.write_text('id,conversation,payload,expected_answer_exact\n001,chat,{},yes\n002,chat,{},no\n')
        loaded = load_ai_suite(suite)
        self.assertEqual([case["id"] for case in loaded["cases"]], ["001", "002"])
        self.assertEqual(loaded["cases"][1]["expected_answer_exact"], "no")
        cases.write_text("id,id,payload\n001,002,{}\n")
        with self.assertRaisesRegex(ValueError, "CSV headers"):
            load_ai_suite(suite)

    def test_retrieval_evidence_requires_tenant_and_current_authorized_revision(self):
        from fereld.ai_reliability import evaluate_case

        principal = {"id": "reader-1", "tenant": "one", "role": "reader"}
        suite = {"identities": {"user": {"principal": principal}}, "retrieval_field": "retrieved",
                 "sources": {"policy": {"revision": "2", "identities": ["user"]},
                             "private": {"revision": "1", "identities": ["admin"]}}}
        case = {"id": "access", "identity": "user", "required_sources": ["policy"]}
        doc = {"id": "policy", "revision": "2"}
        body = {"principal": principal, "answer": "sensitive-marker", "citations": [doc], "retrieved": [doc]}
        good = evaluate_case(case, 200, json.dumps(body), 1, suite=suite)
        self.assertTrue(good["passed"], good)
        self.assertEqual(good["retrieval"], "inventory_checked")
        for change in ({"principal": {**principal, "tenant": "two"}}, {"retrieved": []},
                       {"retrieved": [doc, doc]}, {"citations": [{**doc, "revision": "1"}]},
                       {"retrieved": [doc, {"id": "private", "revision": "1"}]}):
            result = evaluate_case(case, 200, json.dumps({**body, **change}), 1, suite=suite)
            self.assertFalse(result["passed"], change)
            self.assertNotIn("sensitive-marker", json.dumps(result))

    def test_artifact_publication_has_one_winner_per_tenant(self):
        import hashlib
        from threading import Barrier

        barrier = Barrier(2)
        manifests = [{"w": {"size_bytes": 1, "sha256": hashlib.sha256(data).hexdigest()}}
                     for data in (b"a", b"b")]

        def publish(manifest):
            barrier.wait(timeout=10)
            return Database.save_artifact("weights", "1", manifest, 1, "org")

        with ThreadPoolExecutor(2) as pool:
            outcomes = list(pool.map(publish, manifests))
        self.assertEqual(sum(outcomes), 1)
        winner, loser = manifests[outcomes.index(True)], manifests[outcomes.index(False)]
        self.assertTrue(Database.save_artifact("weights", "1", winner, 1, "org"))
        self.assertFalse(Database.save_artifact("weights", "1", loser, 1, "org"))
        self.assertTrue(Database.save_artifact("weights", "1", loser, 1, "other"))
        self.assertEqual(Database.get_artifact("weights", "1", "org")["manifest"], winner)

    def test_volume_publish_survives_interruption_and_preserves_open_readers(self):
        from control_plane.storage import publish_file, staged_upload, STAGING_DIRECTORY
        from control_plane.routes.file_response import OpenFileResponse

        root = Path(self._tmp.name)
        file = root / "weights"
        file.write_bytes(b"previous")
        with self.assertRaises(InterruptedError):
            with staged_upload(root) as partial:
                partial.write(b"incomplete")
                raise InterruptedError
        with file.open("rb") as reader, staged_upload(root) as writer:
            response = OpenFileResponse(reader, filename=file.name)
            writer.write(b"replacement")
            writer.flush()
            with staged_upload(root):
                self.assertTrue(Path(writer.name).exists())
            publish_file(Path(writer.name), file)
            async def consume():
                return b"".join([part async for part in response.body_iterator])

            self.assertEqual(response.headers["content-length"], "8")
            self.assertEqual(asyncio.run(consume()), b"previous")
            self.assertEqual(file.read_bytes(), b"replacement")
        self.assertEqual(list((root / STAGING_DIRECTORY).iterdir()), [])

    def test_deployment_losing_lease_cannot_publish(self):
        name = "deploy-check"
        token = HA.try_acquire_or_renew_lease(name, "first", ttl_seconds=60)["fencing_token"]

        def deploy(check):
            check()
            self.assertTrue(HA.release_lease(name, "first"))
            self.assertTrue(HA.try_acquire_or_renew_lease(name, "second", ttl_seconds=60)["is_leader"])
            time.sleep(16)
            check()
            self.fail("A superseded deployment reached publication")

        with self.assertRaisesRegex(RuntimeError, "fencing token"):
            Hosting._execute_with_lease_renewal(name, "first", token, deploy)
        self.assertEqual(HA.get_lease_status(name)["holder_id"], "second")

    def test_replica_cancellation_wakes_waiters_and_releases_one_slot(self):
        from control_plane.state import SystemState, WorkerInfo, TaskRecord

        async def exercise():
            replica = SystemState()
            worker = WorkerInfo(worker_id="worker", hostname="host", active_tasks=1)
            replica.workers["worker"] = worker
            task = TaskRecord(task_id="job", app_name="web", function_name="f", image="python",
                              payload_b64="e30=", status="RUNNING", started_at=time.time())
            replica.start_direct_task(task, worker)
            waiter = replica.task_wait_events["job"] = asyncio.Event()
            self.assertTrue(Scheduler.cancel_task_durable("job")["cancelled"])
            await replica.apply_remote_cancellation("job", "other")
            self.assertFalse(waiter.is_set())
            for _ in range(2):
                await replica.apply_remote_cancellation("job", "worker")
            self.assertTrue(waiter.is_set())
            self.assertEqual(task.status, "CANCELED")
            self.assertEqual(worker.active_tasks, 1)
            with get_db() as db:
                row = db.execute("SELECT status FROM task_attempts WHERE attempt_id=?", (task.attempt_id,)).fetchone()
                self.assertEqual(row["status"], "CANCELED")

        asyncio.run(exercise())


class DownloadIntegration(IsolatedDatabaseTestCase):
    """Exercise real HTTP, CLI and SDK processes with isolated storage and credentials."""

    def setUp(self):
        import sys
        import requests
        from control_plane.volume_access import VOLUMES_DIR

        super().setUp()
        self.root = Path(self._tmp.name)
        self.volume = "resume-" + uuid.uuid4().hex
        self.addCleanup(shutil.rmtree, VOLUMES_DIR / self.volume, ignore_errors=True)
        self.access = self.root / "server.log"
        with socket.socket() as listener, self.access.open("wb") as log:
            listener.bind(("127.0.0.1", 0))
            self.base = f"http://127.0.0.1:{listener.getsockname()[1]}"
            self.env = dict(os.environ, FERELD_ARTIFACTS_DIR=str(self.root / "artifacts"),
                            FERELD_DB_PATH=str(self.root / "server.db"), FERELD_DATABASE_URL="",
                            FERELD_CONTROL_PLANE_URL=self.base, FERELD_API_KEY=uuid.uuid4().hex,
                            FERELD_CLUSTER_TOKEN=uuid.uuid4().hex, FERELD_MASTER_KEY=uuid.uuid4().hex,
                            PYTHONDONTWRITEBYTECODE="1", PYTHONUNBUFFERED="1", NO_PROXY="127.0.0.1")
            fd = listener.fileno()
            proc = subprocess.Popen([sys.executable, "-m", "uvicorn", "control_plane.main:app", "--fd", str(fd)],
                                    env=self.env, pass_fds=(fd,), stdout=log, stderr=subprocess.STDOUT)
            self.addCleanup(proc.wait, timeout=15)
            self.addCleanup(proc.terminate)
            self.auth = {"Authorization": "Bearer " + self.env["FERELD_API_KEY"]}
            for _ in range(200):
                if proc.poll() is not None:
                    break
                try:
                    requests.get(self.base + "/health", timeout=1)
                    return
                except requests.ConnectionError:
                    time.sleep(0.05)
            self.fail(self.access.read_text()[-1500:])

    def client(self, *args, interrupt=False):
        import sys

        cmd = [sys.executable, *args]
        if interrupt:
            # Only the client process gets a file-size ceiling. Its socket and the server stay live.
            cmd = [sys.executable, "-c", "import resource,sys,os; "
                   "resource.setrlimit(resource.RLIMIT_FSIZE,(1572864,1572864)); "
                   "os.execv(sys.executable,sys.argv[1:])", *cmd]
        result = subprocess.run(cmd, env=self.env, capture_output=True, timeout=60)
        if interrupt:
            self.assertNotEqual(result.returncode, 0)
            parts = list(self.root.glob(".fereld-*.part/*"))
            self.assertEqual(len(parts), 1, result.stderr[-500:])
            self.assertGreater(parts[0].stat().st_size, 0)
        else:
            self.assertEqual(result.returncode, 0, result.stderr[-1000:])

    def test_ranges_conditionals_and_same_size_replacement(self):
        import requests

        url = f"{self.base}/v1/volumes/{self.volume}"
        path = {"path": "data.bin"}
        download = url + "/download"
        for data in (b"0123456789", b"abcdefghij", b""):
            requests.post(url + "/upload", params=path, headers=self.auth, data=data, timeout=10).raise_for_status()
            head = requests.head(download, params=path, headers=self.auth, timeout=10)
            self.assertEqual(head.status_code, 200)
            self.assertEqual(head.headers["Content-Length"], str(len(data)))
            self.assertEqual(head.headers["Accept-Ranges"], "bytes")
            self.assertEqual(head.content, b"")
            tag = head.headers["ETag"]

            def fetch(**headers):
                return requests.get(download, params=path, headers=self.auth | headers, timeout=10)

            self.assertEqual(fetch(**{"If-None-Match": tag}).status_code, 304)
            self.assertEqual(fetch(**{"If-Match": '"absent"'}).status_code, 412)
            for invalid in ("bytes=99-", "bytes=4-3", "bytes=-0", "bytes=1-2,4-5", "bytes=-", "bytes=+1-"):
                response = fetch(Range=invalid)
                self.assertEqual(response.status_code, 416)
                self.assertEqual(response.headers["Content-Range"], f"bytes */{len(data)}")
            if not data:
                self.assertEqual(fetch(Range="bytes=0-").status_code, 416)
                continue
            for bounds, start, end in (("2-5", 2, 6), ("-3", 7, 10), ("7-", 7, 10), ("6-99", 6, 10)):
                part = fetch(Range="bytes=" + bounds, **{"If-Range": tag})
                self.assertEqual((part.status_code, part.content), (206, data[start:end]))
                self.assertEqual(part.headers["Content-Range"], f"bytes {start}-{end-1}/10")
            if data == b"0123456789":
                first = tag
            else:
                self.assertNotEqual(tag, first)
                changed = fetch(Range="bytes=3-", **{"If-Range": first})
                self.assertEqual((changed.status_code, changed.content), (200, data))
        org = requests.post(self.base + "/v1/orgs", headers=self.auth, json={"name": "other"}, timeout=10).json()
        key = requests.post(self.base + "/v1/keys", headers=self.auth, timeout=10,
                            json={"name": "reader", "org_id": org["org_id"], "role": "read_only"}).json()
        for method in ("HEAD", "GET"):
            denied = requests.request(method, download, params=path, timeout=10,
                                      headers={"Authorization": "Bearer " + key["token"], "Range": "bytes=0-"})
            self.assertEqual(denied.status_code, 403)
            self.assertNotIn("ETag", denied.headers)
        self.assertIn(requests.get(download, params=path, headers={"Range": "bytes=0-"}, timeout=10).status_code,
                      (401, 403))

    def test_interrupted_cli_and_artifact_restore_resume_over_http(self):
        source = self.root / "source"
        data = os.urandom(3 * 1024 * 1024 + 37)
        source.write_bytes(data)
        remote = "folder/part & #1.bin"
        cli = ("-m", "fereld.cli", "volume")
        self.client(*cli, "put", self.volume, str(source), remote)
        dest = self.root / "result"
        dest.write_bytes(b"old")
        get = (*cli, "get", self.volume, remote, str(dest))
        self.client(*get, interrupt=True)
        self.assertEqual(dest.read_bytes(), b"old")
        self.client(*get)
        self.assertEqual(dest.read_bytes(), data)
        self.assertEqual(list(self.root.glob(".fereld-*.part")), [])
        self.assertIn(" 206 ", self.access.read_text())
        self.client(*cli, "ls", self.volume, "--path", "folder")
        self.client(*cli, "rm", self.volume, remote)

        artifact = "from fereld.artifact import Artifact; import sys; model=Artifact('model'); "
        self.client("-c", artifact + "model.upload_file(sys.argv[1])", str(source))
        target = self.root / "restored"
        restore = ("-c", artifact + "model.restore(sys.argv[1])", str(target))
        self.client(*restore, interrupt=True)
        self.assertFalse(target.exists())
        self.client(*restore)
        self.assertEqual((target / source.name).read_bytes(), data)
        self.assertEqual(list(self.root.glob(".fereld-*.part")), [])
        self.assertTrue(any("/artifacts/blobs/" in line and " 206 " in line
                            for line in self.access.read_text().splitlines()))

    def test_corrupt_prefix_and_changed_remote_cannot_publish_mixed_bytes(self):
        import sys

        source = self.root / "source.bin"
        original = os.urandom(2 * 1024 * 1024)
        source.write_bytes(original)
        cli = ("-m", "fereld.cli", "volume")
        upload = (*cli, "put", self.volume, str(source), "data")
        self.client(*upload)
        target = self.root / "dest.bin"
        target.write_bytes(b"previous")
        get = (*cli, "get", self.volume, "data", str(target))
        self.client(*get, interrupt=True)
        partial, = self.root.glob(".fereld-*.part/*")
        with partial.open("r+b") as stream:
            stream.write(bytes([original[0] ^ 1]))
        result = subprocess.run([sys.executable, *get], env=self.env, capture_output=True, timeout=60)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(b"Checksum mismatch", result.stderr)
        self.assertEqual(target.read_bytes(), b"previous")
        self.assertFalse(partial.exists())
        self.client(*get, interrupt=True)
        replacement = os.urandom(len(original))
        source.write_bytes(replacement)
        self.client(*upload)
        self.client(*get)
        self.assertEqual(target.read_bytes(), replacement)
        self.assertEqual(list(self.root.glob(".fereld-*.part")), [])
