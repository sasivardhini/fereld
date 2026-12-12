import os
import time
import socket
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from typing import Optional, List, Dict, Any
from ..database import Database
from ..auth import verify_api_key, require_role

router = APIRouter(prefix="/v1/cluster/ha", tags=["cluster-ha"])

CURRENT_NODE_ID = os.getenv("OPENMODAL_NODE_ID", f"cp-{socket.gethostname()[:8]}-{os.getpid()}")
DB_BACKEND = "sqlite"  # The active database driver is SQLite.

# Auto-register this control plane instance as leader or follower
try:
    existing_nodes = Database.list_ha_nodes()
    has_leader = any(n["role"] == "LEADER" and n["is_active"] == 1 for n in existing_nodes)
    my_role = "FOLLOWER" if has_leader else "LEADER"
    Database.register_ha_node(CURRENT_NODE_ID, "127.0.0.1", 8080, role=my_role)
except Exception:
    pass

class NodeHeartbeatRequest(BaseModel):
    node_id: str
    host: str = "127.0.0.1"
    port: int = 8080
    role: str = "FOLLOWER"

class ElectLeaderRequest(BaseModel):
    node_id: str

@router.get("/status")
async def get_ha_status(auth: dict = Depends(require_role("read_only"))):
    nodes = Database.list_ha_nodes(ttl_seconds=15.0)
    leader = next((n for n in nodes if n["role"] == "LEADER" and n["is_active"] == 1), None)
    return {
        "status": "SINGLE_CONTROL_PLANE",
        "automatic_failover": False,
        "backend": DB_BACKEND,
        "lease_ttl_seconds": 15.0,
        "current_node_id": CURRENT_NODE_ID,
        "is_leader": leader["node_id"] == CURRENT_NODE_ID if leader else False,
        "active_nodes_count": len([n for n in nodes if n["is_active"] == 1]),
        "leader": leader,
        "nodes": nodes
    }

@router.post("/heartbeat")
async def node_heartbeat(req: NodeHeartbeatRequest, auth=Depends(require_role("admin"))):
    if not auth.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required")
    Database.register_ha_node(req.node_id, req.host, req.port, req.role)
    return {
        "status": "ACK",
        "node_id": req.node_id,
        "timestamp": time.time()
    }

@router.post("/elect")
async def elect_leader(req: ElectLeaderRequest, auth=Depends(require_role("admin"))):
    if not auth.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required")
    Database.elect_ha_leader(req.node_id)
    return {
        "status": "ELECTED",
        "new_leader": req.node_id
    }
