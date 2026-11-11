from fastapi import APIRouter, Depends
from typing import Dict, Any
from ..state import state
from ..database import Database
from ..scheduler import scheduler
from ..auth import require_role

router = APIRouter()

@router.get("/v1/apps")
async def list_apps(auth: dict = Depends(require_role("read_only"))):
    apps_map: Dict[str, Dict[str, Any]] = {}

    # Scan web endpoints
    for key, ep in state.web_endpoints.items():
        name = ep.app_name
        if name not in apps_map:
            apps_map[name] = {"app_name": name, "endpoints": [], "crons": [], "total_invocations": 0}
        apps_map[name]["endpoints"].append(f"{ep.method} /web/{name}/{ep.function_name}")
        apps_map[name]["total_invocations"] += ep.total_invocations

    # Scan cron jobs
    all_crons = Database.load_cron_jobs()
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
    
    # 1. Remove active endpoints from memory
    removed_endpoints = []
    for key in list(state.web_endpoints.keys()):
        if state.web_endpoints[key].app_name == app_name:
            removed_endpoints.append(key)
            del state.web_endpoints[key]

    # 2. Delete from SQLite database (removes endpoints and cron jobs)
    Database.delete_app(app_name)

    return {
        "status": "stopped",
        "app_name": app_name,
        "removed_endpoints": removed_endpoints
    }
