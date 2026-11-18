from fastapi import APIRouter, Depends
from typing import Dict, Any
from ..state import state
from ..database import Database
from ..scheduler import scheduler
from ..auth import require_role

router = APIRouter()

@router.get("/v1/apps")
async def list_apps(auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    apps_map: Dict[str, Dict[str, Any]] = {}

    # Scan web endpoints belonging to org
    for key, ep in state.web_endpoints.items():
        if (ep.org_id or "default-org") != org_id:
            continue
        name = ep.app_name
        if name not in apps_map:
            apps_map[name] = {"app_name": name, "endpoints": [], "crons": [], "total_invocations": 0}
        apps_map[name]["endpoints"].append(f"{ep.method} /web/{name}/{ep.function_name}")
        apps_map[name]["total_invocations"] += ep.total_invocations

    # Scan cron jobs belonging to org
    all_crons = Database.load_cron_jobs(org_id=org_id)
    for c in all_crons:
        name = c["app_name"]
        if name not in apps_map:
            apps_map[name] = {"app_name": name, "endpoints": [], "crons": [], "total_invocations": 0}
        desc = f"every {c['schedule_expr']}s" if c["schedule_type"] == "PERIOD" else f"cron({c['schedule_expr']})"
        apps_map[name]["crons"].append(f"{c['function_name']} ({desc})")

    return {"apps": list(apps_map.values())}

@router.post("/v1/apps/{app_name}/stop")
@router.delete("/v1/apps/{app_name}")
async def stop_app(app_name: str, auth: dict = Depends(require_role("admin"))):
    org_id = auth.get("org_id", "default-org")

    # 1. Remove active endpoints from memory (scoped to org)
    removed_endpoints = []
    for key in list(state.web_endpoints.keys()):
        ep = state.web_endpoints[key]
        if ep.app_name == app_name and (ep.org_id or "default-org") == org_id:
            removed_endpoints.append(key)
            del state.web_endpoints[key]

    # 2. Delete from SQLite database (removes endpoints and cron jobs for this org)
    Database.delete_app(app_name, org_id=org_id)

    return {
        "status": "stopped",
        "app_name": app_name,
        "removed_endpoints": removed_endpoints
    }
