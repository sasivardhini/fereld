import base64
import hashlib
import hmac
from fastapi import Header, HTTPException
from typing import Optional
from . import config
from .database import Database


def _store_signing_key() -> bytes:
    seed = f"{config.ADMIN_API_KEY or ''}:{config.CLUSTER_TOKEN or ''}:fereld-store".encode("utf-8")
    return hashlib.sha256(seed).digest()


def mint_task_store_token(task_id: str, org_id: str) -> str:
    """Mints a narrow org-scoped token valid ONLY on /v1/stores/* from inside a task container."""
    org_clean = (org_id or "default-org").strip()
    msg = f"{task_id}:{org_clean}".encode("utf-8")
    org_b64 = base64.urlsafe_b64encode(org_clean.encode("utf-8")).decode("ascii").rstrip("=")
    sig = hmac.new(_store_signing_key(), msg, hashlib.sha256).hexdigest()[:32]
    return f"fereld_store.{task_id}.{org_b64}.{sig}"


def verify_store_or_api_key(required_role: str = "member"):
    """Accepts normal API keys OR narrow task-scoped store tokens strictly on /v1/stores/*."""
    def dependency(authorization: Optional[str] = Header(None)) -> dict:
        token = extract_bearer_token(authorization)
        if token.startswith("fereld_store."):
            parts = token.split(".", 3)
            if len(parts) == 4:
                _, task_id, org_b64, sig = parts
                try:
                    pad = "=" * (-len(org_b64) % 4)
                    org_id = base64.urlsafe_b64decode(org_b64 + pad).decode("utf-8")
                    expected = hmac.new(
                        _store_signing_key(),
                        f"{task_id}:{org_id}".encode("utf-8"),
                        hashlib.sha256,
                    ).hexdigest()[:32]
                    if hmac.compare_digest(sig, expected):
                        return {
                            "key_id": f"task-store:{task_id}",
                            "name": "task-store",
                            "role": "member",
                            "org_id": org_id,
                            "is_root_admin": False,
                        }
                except Exception:
                    pass
            raise HTTPException(status_code=401, detail="Invalid task store token")
        return require_api_access(authorization, required_role)
    return dependency


def extract_bearer_token(authorization: Optional[str]) -> str:
    """Extracts token string from an Authorization header value."""
    if not authorization:
        return ""
    if authorization.startswith("Bearer "):
        return authorization.split(" ", 1)[1].strip()
    return authorization.strip()


def _resolve_token(token: str, required_role: str = "member") -> dict:
    """Validates a raw API token against configured keys, database keys, and RBAC roles.

    Note: CLUSTER_TOKEN is strictly worker-only (via verify_cluster_token on /ws/worker)
    and is never accepted as a user/admin API credential.
    """
    if not token:
        raise HTTPException(status_code=401, detail="Missing Authorization Bearer token")

    admin_key = config.ADMIN_API_KEY or ""
    if admin_key and hmac.compare_digest(token, admin_key):
        return {
            "key_id": "root-admin",
            "name": "root-admin",
            "role": "admin",
            "org_id": "default-org",
            "is_root_admin": True,
        }

    key_info = Database.validate_token(token)
    if not key_info:
        from .oidc import verify_oidc_jwt

        try:
            key_info = verify_oidc_jwt(token)
        except ValueError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
    if not key_info:
        raise HTTPException(status_code=401, detail="Invalid API Key or Token")

    key_info["is_root_admin"] = False
    role = (key_info.get("role") or "").strip().lower()
    key_info["is_agent"] = role == "agent"
    role_rank = {"read_only": 1, "viewer": 1, "agent": 2, "member": 2, "developer": 2, "admin": 3}
    caller_rank = role_rank.get(role, 0)
    needed_rank = role_rank.get((required_role or "member").strip().lower(), 2)

    if caller_rank < needed_rank:
        if needed_rank >= 3:
            raise HTTPException(status_code=403, detail="Forbidden: Action requires 'admin' role privileges")
        raise HTTPException(status_code=403, detail="Forbidden: Read-only tokens cannot execute tasks or mutate resources")

    return key_info


def verify_token(authorization: Optional[str] = None, required_role: str = "member") -> dict:
    """
    Validates the Bearer token and enforces Role-Based Access Control (RBAC).
    Roles:
      - 'admin': Unrestricted administrative access (apps, keys, secrets, cluster)
      - 'member': Task execution, deployment, status, logs
      - 'read_only': Status, logs, telemetry inspection (no task creation or mutation)
    """
    token = extract_bearer_token(authorization)
    return _resolve_token(token, required_role=required_role)


def verify_ws_token(token: Optional[str], required_role: str = "member") -> Optional[dict]:
    """Validates a WebSocket query token and returns key metadata or None on failure."""
    try:
        return require_api_access((token or "").strip(), required_role=required_role)
    except HTTPException:
        return None


WS_AUTH_SUBPROTOCOL = "fereld.v1"
WS_TOKEN_SUBPROTOCOL_PREFIX = "fereld.auth."


def websocket_credentials(websocket, query_token: Optional[str] = None) -> tuple:
    """Returns (token, subprotocol_to_accept) for a WebSocket handshake.

    Credentials are read, in order, from the Authorization header (SDK, CLI,
    worker), then a ``fereld.auth.<token>`` subprotocol (browsers, which cannot
    set headers), then the legacy ``?token=`` query parameter. The query form is
    still accepted so older workers keep connecting, but access logs redact it.
    """
    headers = getattr(websocket, "headers", {}) or {}
    token = extract_bearer_token(headers.get("authorization"))
    accept_proto = None
    offered = [p.strip() for p in (headers.get("sec-websocket-protocol") or "").split(",") if p.strip()]
    if not token:
        for proto in offered:
            if proto.startswith(WS_TOKEN_SUBPROTOCOL_PREFIX):
                token = proto[len(WS_TOKEN_SUBPROTOCOL_PREFIX):]
                break
    if WS_AUTH_SUBPROTOCOL in offered:
        accept_proto = WS_AUTH_SUBPROTOCOL
    if not token:
        token = (query_token or "").strip()
    return token, accept_proto


def verify_cluster_token(token: Optional[str]) -> bool:
    """Validates a worker cluster join token strictly for worker registration."""
    expected = config.CLUSTER_TOKEN or ""
    return bool(token and expected and hmac.compare_digest(token, expected))


def enforce_org_ownership(resource_org_id: Optional[str], auth: dict, resource_name: str = "Resource") -> None:
    """Enforces organization-scoped ownership on tenant resources. Only the configured root administrator has a cross-organization override."""
    if (auth or {}).get("is_root_admin") is True:
        return
    caller_org = (auth or {}).get("org_id") or "default-org"
    owner_org = resource_org_id or "default-org"
    if caller_org != owner_org:
        raise HTTPException(
            status_code=403,
            detail=f"Forbidden: {resource_name} belongs to another organization",
        )


def require_platform_operator(auth: dict) -> None:
    if auth.get("is_root_admin") is not True:
        raise HTTPException(status_code=403, detail="Requires platform root administrator")


def require_api_access(authorization: Optional[str], required_role: str, *, allow_agent: bool = False) -> dict:
    auth = verify_token(authorization, required_role)
    if auth.get("is_agent") and required_role not in {"read_only", "viewer"} and not allow_agent:
        raise HTTPException(status_code=403, detail="Agent credentials require an authorized operation")
    return auth


def verify_api_key(authorization: Optional[str] = Header(None)) -> dict:
    return require_api_access(authorization, "member")


def require_role(required_role: str = "member", *, allow_agent: bool = False):
    def dependency(authorization: Optional[str] = Header(None)) -> dict:
        return require_api_access(authorization, required_role, allow_agent=allow_agent)
    return dependency
