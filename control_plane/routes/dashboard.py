from fastapi import APIRouter, Depends
from fastapi.responses import HTMLResponse
import os
from ..auth import require_role
from ..state import state
from ..database import Database

router = APIRouter()

# Status is polled frequently and must not contain execution inputs, resolved
# secrets, serialized results, or debug locals. Use the dedicated task APIs
# for result retrieval and logs.
_TASK_SUMMARY_FIELDS = {
    "task_id", "org_id", "app_name", "function_name", "image", "gpu", "cpu", "memory",
    "status", "worker_id", "region", "sandbox", "retry_count", "attempt_count",
    "worker_recovery_count", "max_worker_recoveries", "concurrency_limit", "created_at",
    "started_at", "completed_at", "fencing_token", "dead_lettered",
}
_ENDPOINT_SUMMARY_FIELDS = {
    "org_id", "app_name", "function_name", "method", "image", "gpu", "auth",
    "is_asgi", "stream", "registered_at", "total_invocations", "timeout",
}
_CRON_SUMMARY_FIELDS = {
    "job_key", "org_id", "app_name", "function_name", "schedule_type", "schedule_expr",
    "image", "gpu", "timeout", "last_run_at", "next_run_at", "total_runs", "is_active",
}

@router.get("/api/status")
async def get_system_status(auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    is_root = bool(auth.get("is_root_admin"))
    cron_jobs = Database.load_cron_jobs(org_id=org_id)
    secrets = Database.list_secrets(org_id=org_id)

    org_endpoints = [
        ep for ep in state.web_endpoints.values()
        if (ep.org_id or "default-org") == org_id
    ]
    org_tasks = [
        t for t in state.tasks.values()
        if (t.org_id or "default-org") == org_id
    ]
    recent_tasks = sorted(org_tasks, key=lambda task: (task.created_at, task.task_id))[-50:]

    apps_map = {}
    for ep in org_endpoints:
        name = ep.app_name
        if name not in apps_map:
            apps_map[name] = {"app_name": name, "endpoints": [], "crons": [], "total_invocations": 0}
        apps_map[name]["endpoints"].append(f"{ep.method} {ep.path}")
        apps_map[name]["total_invocations"] += ep.total_invocations

    for c in cron_jobs:
        name = c["app_name"]
        if name not in apps_map:
            apps_map[name] = {"app_name": name, "endpoints": [], "crons": [], "total_invocations": 0}
        desc = f"every {c['schedule_expr']}s" if c["schedule_type"] == "PERIOD" else f"cron({c['schedule_expr']})"
        apps_map[name]["crons"].append(f"{c['function_name']} ({desc})")

    vol_base = "/tmp/fereld_volumes"
    volumes_list = []
    if os.path.exists(vol_base):
        for vname in os.listdir(vol_base):
            vpath = os.path.join(vol_base, vname)
            if os.path.isdir(vpath):
                owner = Database.get_volume_owner(vname) or "default-org"
                if owner != org_id:
                    continue
                file_count = sum(len(files) for _, _, files in os.walk(vpath))
                volumes_list.append({"name": vname, "file_count": file_count, "path": vpath, "org_id": owner})

    orgs = Database.list_organizations()
    if not is_root:
        orgs = [o for o in orgs if o.get("org_id") == org_id]
    api_keys = Database.list_api_keys(org_id=org_id)
    compute_summary = Database.get_compute_summary(org_id=org_id)
    artifacts = Database.list_artifacts(org_id=org_id)
    workflows = Database.list_workflows(limit=25, org_id=org_id)
    ha_nodes = Database.list_ha_nodes() if is_root else []
    wallet = Database.get_wallet(org_id)
    llms = Database.list_registered_llms(org_id=org_id)
    sandboxes = Database.list_sandboxes(org_id=org_id)
    loras = Database.list_lora_adapters(org_id=org_id)
    domains = Database.list_custom_domains(org_id=org_id)

    return {
        "workers": [w.model_dump() if is_root else w.public_view() for w in state.workers.values()],
        "tasks": [task.model_dump(include=_TASK_SUMMARY_FIELDS) for task in recent_tasks],
        "endpoints": [ep.model_dump(include=_ENDPOINT_SUMMARY_FIELDS) for ep in org_endpoints],
        "cron_jobs": [{key: value for key, value in job.items() if key in _CRON_SUMMARY_FIELDS} for job in cron_jobs],
        "secrets": secrets,
        "apps": list(apps_map.values()),
        "volumes": volumes_list,
        "organizations": orgs,
        "api_keys": api_keys,
        "telemetry": compute_summary,
        "artifacts": artifacts,
        "workflows": workflows,
        "ha_nodes": ha_nodes,
        "wallet": wallet,
        "llms": llms,
        "sandboxes": sandboxes,
        "loras": loras,
        "domains": domains,
        "total_workers": len(state.workers),
        "total_tasks": len(org_tasks),
        "total_endpoints": len(org_endpoints),
        "total_cron": len(cron_jobs),
        "total_secrets": len(secrets),
        "total_apps": len(apps_map),
        "total_volumes": len(volumes_list),
        "total_keys": len(api_keys),
        "total_artifacts": len(artifacts),
        "total_workflows": len(workflows),
        "total_llms": len(llms),
        "total_sandboxes": len(sandboxes),
        "total_loras": len(loras),
        "total_domains": len(domains)
    }

UI_DIST = os.path.join(os.path.dirname(os.path.dirname(__file__)), "dist")


@router.get("/", response_class=HTMLResponse)
@router.get("/dashboard", response_class=HTMLResponse)
@router.get("/app", response_class=HTMLResponse)
async def dashboard_ui():
    from pathlib import Path
    from fastapi import HTTPException

    index = Path(UI_DIST) / "index.html"
    if not index.is_file():
        raise HTTPException(503, "Build dashboard-ui with npm ci and npm run build before starting Fereld.")
    return HTMLResponse(index.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})
