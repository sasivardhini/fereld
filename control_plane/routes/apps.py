from fastapi import APIRouter, HTTPException, Header
from typing import Optional, List, Dict, Any
from ..state import state
from ..database import Database
from ..scheduler import scheduler

router = APIRouter()

API_KEY = "dev-secret-key"

def _verify_auth(authorization: Optional[str], require_admin: bool = False):
    token = ""
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ")[1]
    elif authorization:
        token = authorization
    key_info = Database.validate_token(token)
    if not key_info and token != API_KEY and token != "cluster-secret-token":
        raise HTTPException(status_code=401, detail="Unauthorized")
    if require_admin and key_info and key_info.get("role") not in ("admin", None):
        raise HTTPException(status_code=403, detail="Forbidden: Admin role required")

@router.get("/v1/apps")
async def list_apps(authorization: Optional[str] = Header(None)):
    _verify_auth(authorization, require_admin=False)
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
async def stop_app(app_name: str, authorization: Optional[str] = Header(None)):
    _verify_auth(authorization, require_admin=True)
    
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
