import logging
import asyncio
import os
import time
import uuid
from datetime import datetime, timedelta
from typing import Dict, Optional, Set
from fastapi import HTTPException
from .database import Database
from .gpu_manager import GPUInventoryManager
from .volume_access import authorize_volume_mounts
from .durable_scheduler import DurableScheduler
from .ha_coordinator import HACoordinator
from .state import state, TaskRecord

log = logging.getLogger("fereld.scheduler")

_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DOW_NAMES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}
_CRON_MACROS = {
    "@yearly": "0 0 1 1 *",
    "@annually": "0 0 1 1 *",
    "@monthly": "0 0 1 * *",
    "@weekly": "0 0 * * 0",
    "@daily": "0 0 * * *",
    "@midnight": "0 0 * * *",
    "@hourly": "0 * * * *",
}


def _parse_cron_token(val: str, min_v: int, max_v: int, names: Optional[Dict[str, int]] = None) -> int:
    low = val.strip().lower()
    if names and low in names:
        return names[low]
    num = int(low)
    if max_v == 6 and num == 7:  # POSIX 7 == Sunday == 0
        return 0
    if num < min_v or num > max_v:
        raise ValueError(f"Cron value {num} out of bounds [{min_v}, {max_v}]")
    return num


def _parse_cron_field(field: str, min_v: int, max_v: int, names: Optional[Dict[str, int]] = None) -> Set[int]:
    result: Set[int] = set()
    for part in field.split(","):
        part = part.strip()
        if not part:
            raise ValueError(f"Empty cron field segment in '{field}'")
        if "/" in part:
            base, step_str = part.split("/", 1)
            step = int(step_str)
            if step <= 0:
                raise ValueError(f"Invalid cron step '{step}'")
        else:
            base, step = part, 1

        if base == "*":
            start, end = min_v, max_v
            for v in range(start, end + 1, step):
                result.add(0 if (max_v == 6 and v == 7) else v)
        elif "-" in base:
            a_str, b_str = base.split("-", 1)
            start = _parse_cron_token(a_str, min_v, max_v, names)
            end = _parse_cron_token(b_str, min_v, max_v, names)
            if start > end:
                raise ValueError(f"Cron range {start}-{end} inverted")
            for v in range(start, end + 1, step):
                result.add(0 if (max_v == 6 and v == 7) else v)
        else:
            v = _parse_cron_token(base, min_v, max_v, names)
            if "/" in part:
                for x in range(v, max_v + 1, step):
                    result.add(0 if (max_v == 6 and x == 7) else x)
            else:
                result.add(v)
    return result


def next_cron_time(expr: str, after_ts: Optional[float] = None) -> float:
    """Computes the next UTC/local timestamp matching a standard 5-field POSIX cron expression."""
    cleaned = (expr or "").strip()
    cleaned = _CRON_MACROS.get(cleaned.lower(), cleaned)
    parts = cleaned.split()
    if len(parts) != 5:
        raise ValueError(f"Expected 5 cron fields (min hour dom mon dow), got {len(parts)}: '{expr}'")

    min_f, hour_f, dom_f, mon_f, dow_f = parts
    minutes = _parse_cron_field(min_f, 0, 59)
    hours = _parse_cron_field(hour_f, 0, 23)
    doms = _parse_cron_field(dom_f, 1, 31)
    months = _parse_cron_field(mon_f, 1, 12, _MONTH_NAMES)
    dows = _parse_cron_field(dow_f, 0, 6, _DOW_NAMES)

    dom_wild = dom_f.strip() == "*"
    dow_wild = dow_f.strip() == "*"

    base_ts = time.time() if after_ts is None else after_ts
    # Advance to start of the next whole minute
    dt = datetime.fromtimestamp(base_ts).replace(second=0, microsecond=0) + timedelta(minutes=1)
    limit = dt + timedelta(days=366)

    while dt <= limit:
        if dt.month not in months:
            # Fast-forward to 1st of next month
            if dt.month == 12:
                dt = dt.replace(year=dt.year + 1, month=1, day=1, hour=0, minute=0)
            else:
                dt = dt.replace(month=dt.month + 1, day=1, hour=0, minute=0)
            continue

        # Convert Python weekday() (Mon=0..Sun=6) -> POSIX (Sun=0..Sat=6)
        posix_dow = (dt.weekday() + 1) % 7
        dom_match = dt.day in doms
        dow_match = posix_dow in dows
        if not dom_wild and not dow_wild:
            day_ok = dom_match or dow_match
        else:
            day_ok = dom_match and dow_match

        if not day_ok:
            dt = (dt + timedelta(days=1)).replace(hour=0, minute=0)
            continue

        if dt.hour not in hours:
            dt = (dt + timedelta(hours=1)).replace(minute=0)
            continue

        if dt.minute in minutes:
            return dt.timestamp()

        dt += timedelta(minutes=1)

    raise ValueError(f"No matching cron execution within 366 days for '{expr}'")


class CronScheduler:
    def __init__(self):
        self.is_running = False
        self.task: Optional[asyncio.Task] = None
        self._last_backup_at: float = 0.0

    def start(self):
        try:
            from .hosting import HostingPlatform
            HostingPlatform._shutdown_event.clear()
        except Exception:
            pass
        self.is_running = True
        self.task = asyncio.create_task(self._loop())
        log.info("Cron scheduler started")

    def stop(self):
        self.is_running = False
        try:
            HACoordinator.release_lease("scheduler_leader")
        except Exception:
            log.warning("Could not release the scheduler leader lease", exc_info=True)
        if self.task:
            self.task.cancel()

    async def drain(self, timeout: float = 10.0):
        """Gracefully drains active background webhook deployment tasks on shutdown."""
        self.is_running = False
        try:
            from .hosting import HostingPlatform
            HostingPlatform._shutdown_event.set()
        except Exception:
            pass
        wh = getattr(self, "_webhook_task", None)
        if wh and not wh.done():
            try:
                await asyncio.wait_for(wh, timeout=timeout)
            except Exception:
                pass
        if self.task and not self.task.done():
            self.task.cancel()
        try:
            HACoordinator.release_lease("scheduler_leader")
        except Exception:
            log.warning("Could not release the scheduler leader lease", exc_info=True)

    async def _reap_expired_sandboxes(self, now: float):
        expired = Database.list_expired_running_sandboxes(now=now)
        for sb in expired:
            sb_id = sb["sandbox_id"]
            worker_id = sb.get("worker_id")
            ws = state.worker_sockets.get(worker_id) if worker_id else None
            if ws:
                try:
                    await ws.send_json({
                        "type": "TERMINATE_SANDBOX",
                        "request_id": f"ttl-{uuid.uuid4().hex[:8]}",
                        "sandbox_id": sb_id,
                    })
                except Exception:
                    log.warning("Could not send TERMINATE_SANDBOX for sandbox %s to worker %s", sb_id[:8], worker_id, exc_info=True)
            Database.update_sandbox_status(sb_id, "TERMINATED", terminated=True)
            log.info("Terminated sandbox %s after its %ss timeout", sb_id[:8], sb.get("timeout"))

    async def _loop(self):
        while self.is_running:
            try:
                now = time.time()
                # 0. Reclaim any stale IN_FLIGHT messages from crashed replicas, then deliver pending messages
                HACoordinator.reclaim_stale_in_flight_messages(ttl_seconds=30.0, now=now)
                for msg in HACoordinator.fetch_pending_replica_messages(now=now):
                    ws = state.worker_sockets.get(msg["worker_id"])
                    if ws:
                        try:
                            await ws.send_json(msg["payload"])
                            if (msg["payload"] or {}).get("type") == "CANCEL_TASK":
                                # Cancelled on another replica: free this replica's slot for the task too.
                                await state.note_remote_cancel(msg["payload"].get("task_id"), msg["worker_id"])
                            HACoordinator.ack_replica_message(msg["id"], in_flight_ts=msg.get("in_flight_ts"))
                        except Exception:
                            HACoordinator.nack_replica_message(msg["id"], in_flight_ts=msg.get("in_flight_ts"))
                    else:
                        HACoordinator.nack_replica_message(msg["id"], in_flight_ts=msg.get("in_flight_ts"))

                # 1. Evict locally connected dead workers
                await state.check_evict_dead_workers(timeout_seconds=90.0)

                # 2. Acquire/renew scheduler leadership lease (only leader runs global scheduling & cron)
                if HACoordinator.is_draining():
                    await asyncio.sleep(2)
                    continue
                lease = HACoordinator.try_acquire_or_renew_lease("scheduler_leader", ttl_seconds=15.0, now=now)
                if not lease["is_leader"]:
                    await asyncio.sleep(2)
                    continue
                fence = lease["fencing_token"]

                def fenced() -> bool:
                    # Re-checked before each leader-only step: a leader paused past its lease TTL and
                    # replaced must not carry on. Row-level guards (task fencing tokens, the cron
                    # compare-and-set, atomic task claims) still protect each individual write.
                    if HACoordinator.still_leader(fence):
                        return True
                    log.warning("Scheduler lost the leader lease (token %s) mid-iteration; stopping leader work", fence)
                    return False

                # 2b. Reclaim expired durable task leases, reroute dead-replica messages, & enforce deadlines
                HACoordinator.reroute_dead_replica_messages()
                reclaimed = DurableScheduler.reclaim_expired_leases(now=now)
                for rt in reclaimed.get("requeued", []):
                    tid = rt["task_id"]
                    if tid in state.tasks:
                        state.tasks[tid].status = "QUEUED"
                        state.tasks[tid].worker_id = None
                        state.tasks[tid].lease_owner = None
                        state.tasks[tid].attempt_id = None
                    if tid not in state.pending_queue:
                        state.pending_queue.append(tid)
                for ft in reclaimed.get("failed", []):
                    tid = ft["task_id"]
                    if tid in state.tasks:
                        state.tasks[tid].status = "FAILED"
                        state.tasks[tid].error = ft.get("error")
                        await state._emit_terminal_failure(state.tasks[tid], ft.get("error") or "Lease expired")

                for dt in DurableScheduler.enforce_task_deadlines(now=now):
                    tid = dt["task_id"]
                    prev_worker = dt.get("previous_worker_id")
                    if dt.get("previous_status") == "RUNNING" and prev_worker:
                        # Stop the container (and every process in it) and give the slot back.
                        if prev_worker in state.workers:
                            state.workers[prev_worker].active_tasks = max(0, state.workers[prev_worker].active_tasks - 1)
                        await state.send_to_worker(prev_worker, {"type": "CANCEL_TASK", "task_id": tid})
                    if tid in state.tasks:
                        state.tasks[tid].status = "FAILED"
                        state.tasks[tid].error = dt.get("error")
                        await state._emit_terminal_failure(state.tasks[tid], dt.get("error") or "Deadline exceeded")

                # 1c. Dispatch any queued or retry-ready tasks
                if not fenced():
                    await asyncio.sleep(2)
                    continue
                await state.dispatch_next_pending()

                # 2. Enforce Sandbox TTL expirations
                await self._reap_expired_sandboxes(now)

                # 3. Enforce HA control-plane lease expirations & auto-failover
                Database.expire_stale_ha_nodes(ttl_seconds=15.0)

                # 3b. Execute queued GitHub webhook deployment jobs non-blockingly in background thread executor
                if not fenced():
                    await asyncio.sleep(2)
                    continue
                if os.getenv("FERELD_HOSTING_RUNTIME", "").strip().lower() == "docker":
                    from .hosting import HostingPlatform
                    if not getattr(self, "_webhook_task", None) or self._webhook_task.done():
                        self._webhook_task = asyncio.create_task(
                            asyncio.to_thread(HostingPlatform.process_pending_webhook_deployments, 3)
                        )

                # 4. Check and trigger scheduled cron jobs
                jobs = Database.load_cron_jobs()
                for job in jobs:
                    if not job.get("is_active", True):
                        continue

                    next_run = job.get("next_run_at", 0)
                    if now >= next_run:
                        if not fenced():
                            break
                        await self._trigger_job(job)

                # 5. Scheduled backups when FERELD_BACKUP_DIR is configured
                bkp_dir = os.getenv("FERELD_BACKUP_DIR", "").strip()
                if bkp_dir and fenced():
                    interval = float(os.getenv("FERELD_BACKUP_INTERVAL_SECONDS", "3600"))
                    if (now - self._last_backup_at) >= interval:
                        self._last_backup_at = now
                        ext = "dump" if os.getenv("FERELD_DATABASE_URL", "").startswith("postgres") else "db"
                        DurableScheduler.backup_database(os.path.join(bkp_dir, f"fereld_{int(now)}.{ext}"))
            except Exception as e:
                log.exception("Scheduler loop iteration failed: %s", e)

            await asyncio.sleep(2)  # Check every 2 seconds

    async def _trigger_job(self, job: dict):
        job_key = job["job_key"]
        app_name = job["app_name"]
        fn_name = job["function_name"]

        # 1. Calculate next run time
        sched_type = job["schedule_type"]
        sched_expr = job["schedule_expr"]
        now = time.time()

        if sched_type == "PERIOD":
            period_seconds = float(sched_expr)
            next_run = now + period_seconds
        else:  # CRON
            try:
                next_run = next_cron_time(sched_expr, after_ts=now)
            except Exception:
                next_run = now + 60

        if not Database.update_cron_run(job_key, last_run=now, next_run=next_run,
                                        expected_next_run=job.get("next_run_at")):
            log.info("Cron job %s run already claimed by another scheduler; skipping", job_key)
            return

        # 2. Dispatch task to worker
        task_id = str(uuid.uuid4())
        worker, gpu_uuids = state.find_worker_and_reserve_gpus(job.get("gpu", False), task_id)
        if not worker:
            log.warning("Skipped cron job %s: no worker available", job_key)
            return

        task = TaskRecord(
            task_id=task_id,
            org_id=job.get("org_id") or "default-org",
            app_name=app_name,
            function_name=fn_name,
            image=job["image"],
            image_recipe=job.get("image_recipe"),
            volumes=job.get("volumes", {}),
            gpu=job.get("gpu", False),
            timeout=job.get("timeout", 300),
            payload_b64=job["payload_b64"],
            status="RUNNING",
            worker_id=worker.worker_id,
            started_at=now
        )
        try:
            authorize_volume_mounts(task.volumes, task.org_id)
        except HTTPException as exc:
            GPUInventoryManager.release_gpu(task_id)
            log.warning("Skipped cron job %s: %s", job_key, exc.detail)
            return
        state.tasks[task_id] = task
        Database.save_task(task.dict())
        worker.active_tasks += 1

        ws = state.worker_sockets.get(worker.worker_id)
        if ws:
            try:
                log.info("Cron job %s started task %s on worker %s", job_key, task_id[:8], worker.worker_id[:8])
                await ws.send_json({
                    "type": "RUN_TASK",
                    "task_id": task_id,
                    "org_id": task.org_id,
                    "app_name": app_name,
                    "function_name": fn_name,
                    "image": job["image"],
                    "image_recipe": job.get("image_recipe"),
                    "volumes": job.get("volumes", {}),
                    "gpu": job.get("gpu", False),
                    "allocated_gpu_uuids": gpu_uuids,
                    "timeout": job.get("timeout", 300),
                    "payload_b64": job["payload_b64"]
                })
            except Exception as e:
                worker.active_tasks = max(0, worker.active_tasks - 1)
                task.status = "FAILED"
                task.error = f"Failed to dispatch cron task: {e}"
                Database.save_task(task.dict())
                GPUInventoryManager.release_gpu(task_id)
        else:
            worker.active_tasks = max(0, worker.active_tasks - 1)
            GPUInventoryManager.release_gpu(task_id)

scheduler = CronScheduler()

