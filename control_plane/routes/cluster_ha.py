import logging
import os
import time
import socket
from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel
from ..database import Database
from ..config import database_backend
from ..auth import require_role
from ..ha_coordinator import HACoordinator

log = logging.getLogger("fereld.cluster_ha")

router = APIRouter(prefix="/v1/cluster/ha", tags=["cluster-ha"])

CURRENT_NODE_ID = os.getenv("FERELD_NODE_ID", f"cp-{socket.gethostname()[:8]}-{os.getpid()}")

# Auto-register this control plane instance as leader or follower
try:
    existing_nodes = Database.list_ha_nodes()
    has_leader = any(n["role"] == "LEADER" and n["is_active"] == 1 for n in existing_nodes)
    my_role = "FOLLOWER" if has_leader else "LEADER"
    Database.register_ha_node(CURRENT_NODE_ID, "127.0.0.1", 8080, role=my_role)
except Exception:
    log.warning("Could not register control-plane node %s for HA", CURRENT_NODE_ID, exc_info=True)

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
    lease = HACoordinator.get_lease_status("scheduler_leader")
    return {
        "status": "DRAINING" if HACoordinator.is_draining() else ("HEALTHY" if lease and lease.get("is_active") else "SINGLE_CONTROL_PLANE"),
        "automatic_failover": bool(lease and lease.get("is_active")),
        "backend": database_backend(),
        "lease_ttl_seconds": 15.0,
        "current_node_id": CURRENT_NODE_ID,
        "draining": HACoordinator.is_draining(),
        "is_leader": (lease["holder_id"] == CURRENT_NODE_ID and lease["is_active"]) if lease else (leader["node_id"] == CURRENT_NODE_ID if leader else False),
        "scheduler_lease": lease,
        "active_nodes_count": len([n for n in nodes if n["is_active"] == 1]),
        "leader": leader,
        "nodes": nodes
    }


@router.post("/drain")
async def drain_node(auth: dict = Depends(require_role("admin"))):
    HACoordinator.set_draining(True, CURRENT_NODE_ID)
    released = HACoordinator.release_lease("scheduler_leader", CURRENT_NODE_ID)
    return {
        "status": "DRAINING",
        "node_id": CURRENT_NODE_ID,
        "lease_released": released,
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
