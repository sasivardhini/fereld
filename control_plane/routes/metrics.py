from fastapi import APIRouter, Response
import time
from ..state import state
from ..database import Database

router = APIRouter(tags=["metrics"])

@router.get("/metrics")
async def get_prometheus_metrics():
    """Exports Prometheus and OpenTelemetry-compatible metrics in standard exposition format."""
    lines = []

    # 1. Tasks by Status
    lines.append("# HELP openmodal_tasks_total Total count of tasks processed by status")
    lines.append("# TYPE openmodal_tasks_total counter")
    status_counts = {"COMPLETED": 0, "FAILED": 0, "RUNNING": 0, "QUEUED": 0}
    durations = []
    for t in state.tasks.values():
        status_counts[t.status] = status_counts.get(t.status, 0) + 1
        if t.status == "COMPLETED" and t.started_at and t.completed_at:
            durations.append(t.completed_at - t.started_at)

    for st, cnt in sorted(status_counts.items()):
        lines.append(f'openmodal_tasks_total{{status="{st}"}} {cnt}')

    # 2. Task Duration Percentiles
    lines.append("\n# HELP openmodal_task_duration_seconds Task execution latency percentiles")
    lines.append("# TYPE openmodal_task_duration_seconds gauge")
    if durations:
        durations.sort()
        n = len(durations)
        p50 = durations[int(n * 0.50)]
        p95 = durations[min(int(n * 0.95), n - 1)]
        p99 = durations[min(int(n * 0.99), n - 1)]
    else:
        p50, p95, p99 = 0.0, 0.0, 0.0
    lines.append(f'openmodal_task_duration_seconds{{quantile="0.5"}} {p50:.3f}')
    lines.append(f'openmodal_task_duration_seconds{{quantile="0.95"}} {p95:.3f}')
    lines.append(f'openmodal_task_duration_seconds{{quantile="0.99"}} {p99:.3f}')

    # 3. Active Workers by Region
    lines.append("\n# HELP openmodal_workers_active Number of active connected worker nodes by region")
    lines.append("# TYPE openmodal_workers_active gauge")
    region_counts = {}
    for w in state.workers.values():
        region_counts[w.region] = region_counts.get(w.region, 0) + 1
    for reg, cnt in sorted(region_counts.items()):
        lines.append(f'openmodal_workers_active{{region="{reg}"}} {cnt}')
    if not region_counts:
        lines.append('openmodal_workers_active{region="none"} 0')

    # 4. Worker Hardware & Load Gauges
    lines.append("\n# HELP openmodal_worker_active_containers Number of active containers running on worker")
    lines.append("# TYPE openmodal_worker_active_containers gauge")
    for w in state.workers.values():
        lines.append(f'openmodal_worker_active_containers{{worker="{w.worker_id[:8]}",region="{w.region}"}} {w.active_tasks}')

    lines.append("\n# HELP openmodal_worker_max_containers Concurrency container ceiling on worker")
    lines.append("# TYPE openmodal_worker_max_containers gauge")
    for w in state.workers.values():
        lines.append(f'openmodal_worker_max_containers{{worker="{w.worker_id[:8]}",region="{w.region}"}} {w.max_containers}')

    lines.append("\n# HELP openmodal_worker_ping_ms Live WebSocket heartbeat round-trip latency in milliseconds")
    lines.append("# TYPE openmodal_worker_ping_ms gauge")
    for w in state.workers.values():
        lines.append(f'openmodal_worker_ping_ms{{worker="{w.worker_id[:8]}",region="{w.region}"}} {w.ping_ms:.2f}')

    lines.append("\n# HELP openmodal_worker_gpu_vram_mb Dedicated GPU VRAM in megabytes")
    lines.append("# TYPE openmodal_worker_gpu_vram_mb gauge")
    for w in state.workers.values():
        for gpu in w.gpus:
            gname = gpu.get("name", "GPU").replace('"', '')
            vram = gpu.get("memory_mb", 0)
            lines.append(f'openmodal_worker_gpu_vram_mb{{worker="{w.worker_id[:8]}",gpu="{gname}"}} {vram}')

    # 5. Compute Cost Savings & Core Runtime Counters
    summary = Database.get_compute_summary()
    lines.append("\n# HELP openmodal_cpu_seconds_total Total CPU core-seconds consumed")
    lines.append("# TYPE openmodal_cpu_seconds_total counter")
    lines.append(f"openmodal_cpu_seconds_total {summary.get('total_cpu_seconds', 0.0):.2f}")

    lines.append("\n# HELP openmodal_gpu_seconds_total Total GPU accelerator runtime seconds consumed")
    lines.append("# TYPE openmodal_gpu_seconds_total counter")
    lines.append(f"openmodal_gpu_seconds_total {summary.get('total_gpu_seconds', 0.0):.2f}")

    lines.append("\n# HELP openmodal_cost_savings_dollars_total Total estimated cloud cost savings in USD")
    lines.append("# TYPE openmodal_cost_savings_dollars_total counter")
    lines.append(f"openmodal_cost_savings_dollars_total {summary.get('estimated_cloud_savings_usd', 0.0):.4f}")

    # 6. Workflows by Status
    wfs = Database.list_workflows(limit=100)
    wf_counts = {"COMPLETED": 0, "FAILED": 0, "RUNNING": 0}
    for wf in wfs:
        st = wf.get("status", "COMPLETED")
        wf_counts[st] = wf_counts.get(st, 0) + 1
    lines.append("\n# HELP openmodal_workflows_total Total count of DAG pipeline workflows executed")
    lines.append("# TYPE openmodal_workflows_total counter")
    for st, cnt in sorted(wf_counts.items()):
        lines.append(f'openmodal_workflows_total{{status="{st}"}} {cnt}')

    lines.append("")
    payload = "\n".join(lines)
    return Response(content=payload, media_type="text/plain; version=0.0.4; charset=utf-8")
