import hmac
import math
import os
import time
from typing import Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from ..state import state
from ..database import Database

router = APIRouter(tags=["metrics"])


def _label(value):
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _percentile(sorted_values, fraction):
    if not sorted_values:
        return float("nan")
    return sorted_values[max(0, math.ceil(len(sorted_values) * fraction) - 1)]


def _check_metrics_token(authorization: Optional[str] = Header(None)) -> None:
    expected = os.getenv("FERELD_METRICS_TOKEN", "").strip()
    supplied = (authorization or "").removeprefix("Bearer ").strip()
    if expected and not hmac.compare_digest(supplied.encode(), expected.encode()):
        raise HTTPException(status_code=401, detail="Metrics token required")


@router.get("/metrics", dependencies=[Depends(_check_metrics_token)])
async def get_prometheus_metrics():
    """Prometheus metrics for the whole cluster. Set FERELD_METRICS_TOKEN to require it as a bearer token."""
    lines = []

    # 1. Tasks by Status
    lines.append("# HELP fereld_tasks_total Current in-memory task records by status")
    lines.append("# TYPE fereld_tasks_total gauge")
    status_counts = {"COMPLETED": 0, "FAILED": 0, "RUNNING": 0, "QUEUED": 0}
    durations = []
    for t in state.tasks.values():
        status_counts[t.status] = status_counts.get(t.status, 0) + 1
        if t.status == "COMPLETED" and t.started_at and t.completed_at:
            duration = t.completed_at - t.started_at
            if math.isfinite(duration) and duration >= 0:
                durations.append(duration)

    for st, cnt in sorted(status_counts.items()):
        lines.append(f'fereld_tasks_total{{status="{st}"}} {cnt}')

    # 2. Task Duration Percentiles
    lines.append("\n# HELP fereld_task_duration_seconds Task execution latency percentiles")
    lines.append("# TYPE fereld_task_duration_seconds gauge")
    durations.sort()
    lines.append("# HELP fereld_task_duration_samples Completed tasks with valid duration measurements")
    lines.append("# TYPE fereld_task_duration_samples gauge")
    lines.append(f"fereld_task_duration_samples {len(durations)}")
    for fraction in (0.5, 0.95, 0.99):
        value = _percentile(durations, fraction)
        rendered = f"{value:.3f}" if math.isfinite(value) else "NaN"
        lines.append(f'fereld_task_duration_seconds{{quantile="{fraction}"}} {rendered}')

    # 3. Active Workers by Region
    lines.append("\n# HELP fereld_workers_active Number of active connected worker nodes by region")
    lines.append("# TYPE fereld_workers_active gauge")
    region_counts = {}
    for w in state.workers.values():
        region_counts[w.region] = region_counts.get(w.region, 0) + 1
    for reg, cnt in sorted(region_counts.items()):
        lines.append(f'fereld_workers_active{{region="{_label(reg)}"}} {cnt}')
    if not region_counts:
        lines.append('fereld_workers_active{region="none"} 0')

    # 4. Worker Hardware & Load Gauges
    lines.append("\n# HELP fereld_worker_active_containers Number of active tasks recorded for worker")
    lines.append("# TYPE fereld_worker_active_containers gauge")
    for w in state.workers.values():
        lines.append(f'fereld_worker_active_containers{{worker="{_label(w.worker_id)}",region="{_label(w.region)}"}} {w.active_tasks}')

    lines.append("\n# HELP fereld_worker_max_containers Concurrency container ceiling on worker")
    lines.append("# TYPE fereld_worker_max_containers gauge")
    for w in state.workers.values():
        lines.append(f'fereld_worker_max_containers{{worker="{_label(w.worker_id)}",region="{_label(w.region)}"}} {w.max_containers}')

    lines.append("\n# HELP fereld_worker_heartbeat_age_seconds Time since the control plane last observed a worker heartbeat or registration")
    lines.append("# TYPE fereld_worker_heartbeat_age_seconds gauge")
    now = time.time()
    for w in state.workers.values():
        age = max(0.0, now - w.last_heartbeat)
        lines.append(f'fereld_worker_heartbeat_age_seconds{{worker="{_label(w.worker_id)}",region="{_label(w.region)}"}} {age:.3f}')

    lines.append("\n# HELP fereld_worker_gpu_vram_mb Dedicated GPU VRAM in megabytes")
    lines.append("# TYPE fereld_worker_gpu_vram_mb gauge")
    for w in state.workers.values():
        for index, gpu in enumerate(w.gpus):
            gname = _label(gpu.get("name", "GPU"))
            vram = gpu.get("memory_mb")
            if isinstance(vram, (int, float)) and math.isfinite(vram) and vram >= 0:
                lines.append(f'fereld_worker_gpu_vram_mb{{worker="{_label(w.worker_id)}",gpu="{gname}",device="{index}"}} {vram}')

    # 5. Core runtime counters
    summary = Database.get_compute_summary()
    lines.append("\n# HELP fereld_cpu_seconds_total Total CPU core-seconds consumed")
    lines.append("# TYPE fereld_cpu_seconds_total counter")
    lines.append(f"fereld_cpu_seconds_total {summary.get('total_cpu_seconds', 0.0):.2f}")

    lines.append("\n# HELP fereld_gpu_seconds_total Total GPU accelerator runtime seconds consumed")
    lines.append("# TYPE fereld_gpu_seconds_total counter")
    lines.append(f"fereld_gpu_seconds_total {summary.get('total_gpu_seconds', 0.0):.2f}")


    # 6. Workflows by Status
    wfs = Database.list_workflows(limit=100)
    wf_counts = {"COMPLETED": 0, "FAILED": 0, "RUNNING": 0}
    for wf in wfs:
        st = wf.get("status", "COMPLETED")
        wf_counts[st] = wf_counts.get(st, 0) + 1
    lines.append("\n# HELP fereld_workflows_total Status of up to 100 most recent workflow records")
    lines.append("# TYPE fereld_workflows_total gauge")
    for st, cnt in sorted(wf_counts.items()):
        lines.append(f'fereld_workflows_total{{status="{st}"}} {cnt}')

    lines.append("")
    payload = "\n".join(lines)
    return Response(content=payload, media_type="text/plain; version=0.0.4; charset=utf-8")
