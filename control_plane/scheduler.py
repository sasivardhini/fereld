import asyncio
import time
import uuid
from typing import Dict, Any
from .database import Database
from .state import state, TaskRecord

class CronScheduler:
    def __init__(self):
        self.is_running = False
        self.task: Optional[asyncio.Task] = None

    def start(self):
        self.is_running = True
        self.task = asyncio.create_task(self._loop())
        print("⏰ [Cron Scheduler] Active and monitoring background jobs.")

    def stop(self):
        self.is_running = False
        if self.task:
            self.task.cancel()

    async def _loop(self):
        while self.is_running:
            try:
                now = time.time()
                # 1. Evict any dead workers with heartbeat timeouts
                await state.check_evict_dead_workers(timeout_seconds=30.0)

                # 2. Check and trigger scheduled cron jobs
                jobs = Database.load_cron_jobs()
                for job in jobs:
                    if not job.get("is_active", True):
                        continue

                    next_run = job.get("next_run_at", 0)
                    if now >= next_run:
                        # Time to trigger job!
                        await self._trigger_job(job)
            except Exception as e:
                print(f"Error in scheduler loop: {e}")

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
        else: # CRON
            # Simplified interval or standard 60s step
            next_run = now + 60

        Database.update_cron_run(job_key, last_run=now, next_run=next_run)

        # 2. Dispatch task to worker
        worker = state.find_available_worker(require_gpu=job.get("gpu", False))
        if not worker:
            print(f"⏰ [Cron Skipped] {job_key} - No worker available.")
            return

        task_id = str(uuid.uuid4())
        task = TaskRecord(
            task_id=task_id,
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
        state.tasks[task_id] = task
        Database.save_task(task.dict())
        worker.active_tasks += 1

        ws = state.worker_sockets.get(worker.worker_id)
        if ws:
            print(f"⏰ [Cron Dispatched] {job_key} -> Task {task_id[:8]} on worker {worker.worker_id[:8]}")
            await ws.send_json({
                "type": "RUN_TASK",
                "task_id": task_id,
                "app_name": app_name,
                "function_name": fn_name,
                "image": job["image"],
                "image_recipe": job.get("image_recipe"),
                "volumes": job.get("volumes", {}),
                "gpu": job.get("gpu", False),
                "timeout": job.get("timeout", 300),
                "payload_b64": job["payload_b64"]
            })

scheduler = CronScheduler()

