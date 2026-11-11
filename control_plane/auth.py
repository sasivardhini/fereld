import hmac
from fastapi import Header, HTTPException
from typing import Optional
from .config import ADMIN_API_KEY, CLUSTER_TOKEN
from .database import Database


def extract_bearer_token(authorization: Optional[str]) -> str:
    """Extracts token string from an Authorization header value."""
    if not authorization:
        return ""
    if authorization.startswith("Bearer "):
        return authorization.split(" ", 1)[1].strip()
    return authorization.strip()


def _resolve_token(token: str, required_role: str = "member", allow_cluster_token: bool = True) -> dict:
    """Validates a raw token string against configured keys, database keys, and RBAC roles."""
    if not token:
        raise HTTPException(status_code=401, detail="Missing Authorization Bearer token")

    if hmac.compare_digest(token, ADMIN_API_KEY) or (allow_cluster_token and hmac.compare_digest(token, CLUSTER_TOKEN)):
        return {"key_id": "root-admin", "name": "root-admin", "role": "admin", "org_id": "default-org"}

    key_info = Database.validate_token(token)
    if not key_info:
        raise HTTPException(status_code=401, detail="Invalid API Key or Token")

    role = key_info.get("role", "member")

    if required_role == "admin" and role != "admin":
        raise HTTPException(status_code=403, detail="Forbidden: Action requires 'admin' role privileges")

    if required_role == "member" and role == "read_only":
        raise HTTPException(status_code=403, detail="Forbidden: Read-only tokens cannot execute tasks or mutate resources")

    return key_info


def verify_token(authorization: Optional[str] = None, required_role: str = "member", allow_cluster_token: bool = True) -> dict:
    """
    Validates the Bearer token and enforces Role-Based Access Control (RBAC).
    Roles:
      - 'admin': Unrestricted administrative access (apps, keys, secrets, cluster)
      - 'member': Task execution, deployment, status, logs
      - 'read_only': Status, logs, telemetry inspection (no task creation or mutation)
    """
    token = extract_bearer_token(authorization)
    return _resolve_token(token, required_role=required_role, allow_cluster_token=allow_cluster_token)


def verify_ws_token(token: Optional[str], required_role: str = "member", allow_cluster_token: bool = True) -> Optional[dict]:
    """Validates a WebSocket query token and returns key metadata or None on failure."""
    try:
        return _resolve_token((token or "").strip(), required_role=required_role, allow_cluster_token=allow_cluster_token)
    except HTTPException:
        return None


def verify_cluster_token(token: Optional[str]) -> bool:
    """Validates a worker cluster join token."""
    return bool(token and hmac.compare_digest(token, CLUSTER_TOKEN))


def verify_api_key(authorization: Optional[str] = Header(None)) -> dict:
    return verify_token(authorization, "member")


def require_role(required_role: str = "member"):
    def dependency(authorization: Optional[str] = Header(None)) -> dict:
        return verify_token(authorization, required_role)
    return dependency
