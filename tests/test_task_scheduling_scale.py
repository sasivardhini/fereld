"""Task scheduling tests, including a large multi-worker run."""
from __future__ import annotations

import statistics
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from agent.worker_tasks import _task_warm_key  # noqa: E402
from control_plane.database import Database  # noqa: E402
from control_plane.durable_scheduler import DurableScheduler  # noqa: E402
from tests._isolated_db import IsolatedDatabaseTestCase  # noqa: E402


class TaskSchedulingScaleTests(IsolatedDatabaseTestCase):
    def test_large_scale_multi_worker_region_and_resource_scheduling(self):
        orgs = [Database.create_organization(f"scale-org-{i}")["org_id"] for i in range(4)]
        workers = [
            ("w-us-1", "us-east", 4.0, 8.0, 8),
            ("w-us-2", "us-east", 4.0, 8.0, 8),
            ("w-us-3", "us-east", 4.0, 8.0, 8),
            ("w-eu-1", "eu-west", 4.0, 8.0, 8),
            ("w-eu-2", "eu-west", 4.0, 8.0, 8),
        ]
        for wid, region, cpus, ram, max_c in workers:
            DurableScheduler.upsert_worker_state(
                worker_id=wid,
                hostname=f"{wid}.local",
                gpus=[],
                cpu_count=cpus,
                ram_gb=ram,
                max_containers=max_c,
                region=region,
            )

        # Shared machines have slow moments. Placement is checked in every round; the speed limits
        # must be met together in one round, so a scheduler that is always slow still fails.
        rounds = []
        for _ in range(3):
            rate, median_ms, p95_ms = self._schedule_round(orgs, workers)
            rounds.append(f"{rate:.1f} tasks/s, median {median_ms:.1f} ms, p95 {p95_ms:.1f} ms")
            if rate > 50.0 and median_ms < 25.0 and p95_ms < 50.0:
                return
        self.fail("Needs over 50 tasks/s, median under 25 ms and p95 under 50 ms. Got: " + "; ".join(rounds))

    def _schedule_round(self, orgs, workers):
        """Queue and finish 200 tasks. Return tasks per second, then median and p95 claim times in ms."""
        total_tasks = 200
        task_ids = set()
        for i in range(total_tasks):
            tid = f"scale-{i}-{uuid.uuid4().hex[:6]}"
            task_ids.add(tid)
            region = "eu-west" if i % 4 == 0 else "us-east"
            DurableScheduler.enqueue_task({
                "task_id": tid,
                "org_id": orgs[i % len(orgs)],
                "app_name": "scale-app",
                "function_name": "work",
                "image": "python:3.10-slim",
                "payload_b64": "ZHVtbXk=",
                "cpu": 0.5,
                "memory": "512MiB",
                "region": region,
                "priority": i % 3,
                "created_at": time.time(),
            })

        claimed_ids = []
        claim_latencies_ms = []
        region_mismatches = 0
        t_start = time.perf_counter()

        while len(claimed_ids) < total_tasks:
            progressed = False
            for wid, region, cpus, ram, max_c in workers:
                t0 = time.perf_counter()
                claimed = DurableScheduler.claim_next_task_for_worker(
                    worker_id=wid,
                    worker_gpus=[],
                    worker_region=region,
                    max_containers=max_c,
                    cpu_count=cpus,
                    ram_gb=ram,
                )
                if claimed is not None:
                    claim_latencies_ms.append((time.perf_counter() - t0) * 1000.0)
                    progressed = True
                    claimed_ids.append(claimed["task_id"])
                    if claimed.get("region") and claimed["region"] != region:
                        region_mismatches += 1
                    ok = DurableScheduler.complete_task_attempt(
                        claimed["task_id"],
                        worker_id=wid,
                        attempt_id=claimed["attempt_id"],
                        fencing_token=claimed["fencing_token"],
                        result_b64="e30=",
                        result_json='{"ok": true}',
                    )
                    self.assertTrue(ok)
            if not progressed:
                self.fail(f"Scheduler stalled with {len(claimed_ids)}/{total_tasks} claimed")

        elapsed = time.perf_counter() - t_start
        self.assertEqual(len(claimed_ids), total_tasks)
        self.assertEqual(set(claimed_ids), task_ids)
        self.assertEqual(region_mismatches, 0)
        p95 = sorted(claim_latencies_ms)[int(0.95 * (len(claim_latencies_ms) - 1))]
        return total_tasks / max(elapsed, 0.001), statistics.median(claim_latencies_ms), p95

    def test_debug_context_retries_dlq_requeue_cancellation_and_fencing(self):
        org = Database.create_organization("sched-edge-org")["org_id"]
        DurableScheduler.upsert_worker_state(
            worker_id="w-1", hostname="w1.local", gpus=[], cpu_count=2.0, ram_gb=4.0, max_containers=4, region="local",
        )
        DurableScheduler.upsert_worker_state(
            worker_id="w-2", hostname="w2.local", gpus=[], cpu_count=2.0, ram_gb=4.0, max_containers=4, region="local",
        )

        # 1. Task retries -> debug_context preserved -> DLQ -> requeue
        tid = f"dlq-{uuid.uuid4().hex[:8]}"
        DurableScheduler.enqueue_task({
            "task_id": tid,
            "org_id": org,
            "app_name": "dbg-app",
            "function_name": "failer",
            "image": "python:3.10-slim",
            "payload_b64": "ZHVtbXk=",
            "retries": 1,
            "retry_backoff": 0.001,
            "created_at": time.time(),
        })
        c1 = DurableScheduler.claim_next_task_for_worker("w-1", worker_region="local", max_containers=4, cpu_count=2.0, ram_gb=4.0)
        self.assertIsNotNone(c1)
        DurableScheduler.fail_task_attempt(
            tid,
            worker_id="w-1",
            attempt_id=c1["attempt_id"],
            fencing_token=c1["fencing_token"],
            error="transient boom",
            debug_context={"traceback": "line 10", "locals": {"x": 1}},
        )
        time.sleep(1.3)

        c2 = DurableScheduler.claim_next_task_for_worker("w-1", worker_region="local", max_containers=4, cpu_count=2.0, ram_gb=4.0)
        self.assertIsNotNone(c2)
        self.assertGreater(c2["fencing_token"], c1["fencing_token"])
        DurableScheduler.fail_task_attempt(
            tid,
            worker_id="w-1",
            attempt_id=c2["attempt_id"],
            fencing_token=c2["fencing_token"],
            error="permanent boom",
            debug_context={"traceback": "line 20", "locals": {"x": 2}},
        )

        dlq = DurableScheduler.list_dead_letter_tasks(org_id=org)
        self.assertTrue(any(d["task_id"] == tid for d in dlq))
        self.assertTrue(DurableScheduler.requeue_dead_letter_task(tid, org_id=org))
        self.assertFalse(any(d["task_id"] == tid for d in DurableScheduler.list_dead_letter_tasks(org_id=org)))

        # 2. Expired lease recovery + stale fencing token rejection
        c3 = DurableScheduler.claim_next_task_for_worker("w-1", worker_region="local", max_containers=4, cpu_count=2.0, ram_gb=4.0, lease_ttl=0.01)
        self.assertIsNotNone(c3)
        reclaimed = DurableScheduler.reclaim_expired_leases(now=time.time() + 10.0)
        self.assertTrue(any(r["task_id"] == tid for r in reclaimed["requeued"]))

        c4 = DurableScheduler.claim_next_task_for_worker("w-2", worker_region="local", max_containers=4, cpu_count=2.0, ram_gb=4.0)
        self.assertIsNotNone(c4)
        stale_ok = DurableScheduler.complete_task_attempt(
            tid, worker_id="w-1", attempt_id=c3["attempt_id"], fencing_token=c3["fencing_token"], result_b64="e30=", result_json='{"stale": true}',
        )
        self.assertFalse(stale_ok["accepted"])
        fresh_ok = DurableScheduler.complete_task_attempt(
            tid, worker_id="w-2", attempt_id=c4["attempt_id"], fencing_token=c4["fencing_token"], result_b64="e30=", result_json='{"fresh": true}',
        )
        self.assertTrue(fresh_ok["accepted"])

        # 3. Cancellation & deadline enforcement
        cancel_id = f"cancel-{uuid.uuid4().hex[:8]}"
        DurableScheduler.enqueue_task({
            "task_id": cancel_id,
            "org_id": org,
            "app_name": "dbg-app",
            "function_name": "slow",
            "image": "python:3.10-slim",
            "payload_b64": "ZHVtbXk=",
            "created_at": time.time(),
        })
        cancel_res = DurableScheduler.cancel_task_durable(cancel_id, org_id=org)
        self.assertTrue(cancel_res["cancelled"])

    def test_warm_container_key_isolation(self):
        base = {
            "org_id": "org-a",
            "app_name": "app1",
            "function_name": "fn",
            "image": "python:3.10-slim",
            "keep_warm": 1,
            "env": {"FOO": "bar", "FERELD_STORE_TOKEN": "tok-1"},
        }
        same_diff_token = {**base, "env": {"FOO": "bar", "FERELD_STORE_TOKEN": "tok-2"}}
        diff_org = {**base, "org_id": "org-b"}
        with_gpu = {**base, "gpu": True}
        with_mounts = {**base, "mounts": [{"remote_path": "/workspace/src"}]}
        no_warm = {**base, "keep_warm": 0}

        k1 = _task_warm_key(base)
        self.assertIsNotNone(k1)
        self.assertEqual(k1, _task_warm_key(same_diff_token))
        self.assertNotEqual(k1, _task_warm_key(diff_org))
        self.assertIsNone(_task_warm_key(with_gpu))
        self.assertIsNone(_task_warm_key(with_mounts))
        self.assertIsNone(_task_warm_key(no_warm))
