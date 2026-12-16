"""
Control-plane HA API.

Leadership is the `scheduler_leader` lease (HACoordinator): the scheduler loop of every control-plane
process tries to acquire or renew it every ~2s with a 15s TTL, and only the holder runs global
scheduling and cron. `ha_cluster_nodes` is a membership registry only; it never decides leadership.
"""
import asyncio
import logging
import time
from typing import Optional

from fastapi import APIRouter, HTTPException, Depends
from pydantic import BaseModel, Field

from ..database import Database
from ..config import database_backend
from ..auth import require_role
from ..ha_coordinator import HACoordinator

log = logging.getLogger("fereld.cluster_ha")

router = APIRouter(prefix="/v1/cluster/ha", tags=["cluster-ha"])

LEASE_NAME = "scheduler_leader"
LEASE_TTL_SECONDS = 15.0  # must match the TTL the scheduler loop renews with
TRANSFER_POLL_SECONDS = 0.25

# Auto-register this control plane instance in the membership registry
try:
    Database.register_ha_node(HACoordinator.get_node_id(), "127.0.0.1", 8080)
except Exception:
    log.warning("Could not register control-plane node %s for HA", HACoordinator.get_node_id(), exc_info=True)


class NodeHeartbeatRequest(BaseModel):
    node_id: str
    host: str = "127.0.0.1"
    port: int = 8080
    role: str = "FOLLOWER"  # ignored: roles are derived from the scheduler lease


class ElectLeaderRequest(BaseModel):
    node_id: str
    wait_seconds: float = Field(default=20.0, ge=0.0, le=120.0)


def _lease_view(lease: Optional[dict]) -> Optional[dict]:
    if not lease:
        return None
    return {
        "holder_id": lease.get("holder_id") or None,
        "fencing_token": int(lease.get("fencing_token") or 0),
        "acquired_at": lease.get("acquired_at"),
        "expires_at": lease.get("expires_at"),
        "is_active": bool(lease.get("is_active")),
    }


@router.get("/status")
async def get_ha_status(auth: dict = Depends(require_role("read_only"))):
    nodes = Database.list_ha_nodes(ttl_seconds=LEASE_TTL_SECONDS)
    lease = HACoordinator.get_lease_status(LEASE_NAME)
    node_id = HACoordinator.get_node_id()
    holder = lease["holder_id"] if lease and lease.get("is_active") and lease.get("holder_id") else None
    leader = next((n for n in nodes if n["node_id"] == holder), None) if holder else None
    if holder and leader is None:
        leader = {"node_id": holder, "role": "LEADER", "registered": False}
    return {
        "status": "DRAINING" if HACoordinator.is_draining() else ("HEALTHY" if holder else "NO_LEADER"),
        "automatic_failover": bool(holder),
        "backend": database_backend(),
        "lease_ttl_seconds": LEASE_TTL_SECONDS,
        "current_node_id": node_id,
        "draining": HACoordinator.is_draining(),
        "is_leader": holder == node_id,
        "scheduler_lease": lease,
        "pending_transfer": HACoordinator.get_pending_transfer(LEASE_NAME),
        "active_nodes_count": len([n for n in nodes if n["is_active"] == 1]),
        "leader": leader,
        "nodes": nodes,
    }


@router.post("/drain")
async def drain_node(auth: dict = Depends(require_role("admin"))):
    node_id = HACoordinator.get_node_id()
    HACoordinator.set_draining(True, node_id)
    released = HACoordinator.release_lease(LEASE_NAME, node_id)
    return {
        "status": "DRAINING",
        "node_id": node_id,
        "lease_released": released,
    }


@router.post("/heartbeat")
async def node_heartbeat(req: NodeHeartbeatRequest, auth=Depends(require_role("admin"))):
    """Registers or refreshes an externally managed node in the membership registry (no leadership effect)."""
    if not auth.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required")
    Database.register_ha_node(req.node_id, req.host, req.port, role="FOLLOWER")
    return {
        "status": "ACK",
        "node_id": req.node_id,
        "timestamp": time.time()
    }


@router.post("/elect")
@router.post("/transfer")
async def elect_leader(req: ElectLeaderRequest, auth=Depends(require_role("admin"))):
    """Hands the scheduler leader lease to `node_id` through the lease itself.

    The current holder steps down on its next renewal (between scheduler iterations), no other node may
    take the lease while the request is pending, and the target acquires it with a higher fencing token.
    The response reports the lease as observed in the database, not a label. If the target does not
    acquire the lease within `wait_seconds`, the request is withdrawn and normal election resumes.
    """
    if not auth.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required")
    target = req.node_id.strip()
    node = Database.get_ha_node(target, ttl_seconds=LEASE_TTL_SECONDS)
    if node is None:
        raise HTTPException(status_code=404, detail=f"Unknown control-plane node '{target}'")
    if int(node.get("is_active") or 0) != 1:
        raise HTTPException(status_code=409, detail=f"Node '{target}' has no recent heartbeat and cannot take leadership")
    if int(node.get("draining") or 0) == 1:
        raise HTTPException(status_code=409, detail=f"Node '{target}' is draining and will not take leadership")

    before = HACoordinator.get_lease_status(LEASE_NAME)
    before_token = int(before["fencing_token"]) if before else 0
    request = HACoordinator.request_lease_transfer(target, LEASE_NAME, timeout_seconds=max(req.wait_seconds, 1.0))
    if request["already_leader"]:
        return {
            "status": "ALREADY_LEADER",
            "leader": target,
            "previous_lease": _lease_view(before),
            "lease": _lease_view(HACoordinator.get_lease_status(LEASE_NAME)),
        }

    deadline = time.monotonic() + req.wait_seconds
    while True:
        lease = HACoordinator.get_lease_status(LEASE_NAME)
        if lease and lease.get("is_active") and lease.get("holder_id") == target and int(lease["fencing_token"]) > before_token:
            return {
                "status": "TRANSFERRED",
                "leader": target,
                "previous_lease": _lease_view(before),
                "lease": _lease_view(lease),
            }
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(TRANSFER_POLL_SECONDS)

    HACoordinator.cancel_lease_transfer(LEASE_NAME, target_id=target)
    lease = HACoordinator.get_lease_status(LEASE_NAME)
    if lease and lease.get("is_active") and lease.get("holder_id") == target and int(lease["fencing_token"]) > before_token:
        return {"status": "TRANSFERRED", "leader": target, "previous_lease": _lease_view(before), "lease": _lease_view(lease)}
    raise HTTPException(
        status_code=504,
        detail={
            "status": "TIMED_OUT",
            "message": f"Node '{target}' did not acquire the {LEASE_NAME} lease within {req.wait_seconds}s; transfer withdrawn",
            "requested_leader": target,
            "previous_lease": _lease_view(before),
            "lease": _lease_view(lease),
        },
    )
