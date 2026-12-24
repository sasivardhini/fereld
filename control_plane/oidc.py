"""Fail-closed OIDC / JWT verification and RBAC role mapping for Fereld SSO."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
from typing import Any, Dict, Optional

from .enterprise_auth import verified_claims


def _b64url_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def is_oidc_configured() -> bool:
    return bool(
        os.getenv("FERELD_OIDC_ISSUER", "").strip()
        and os.getenv("FERELD_OIDC_AUDIENCE", "").strip()
        and os.getenv("FERELD_OIDC_HS256_SECRET", "").strip()
    )


def mint_hs256_jwt(claims: Dict[str, Any], secret: str) -> str:
    """Create a signed HS256 JWT (used for tests and local SSO issuers)."""
    header = {"alg": "HS256", "typ": "JWT"}
    signing_input = f"{_b64url_encode(json.dumps(header, separators=(',', ':')).encode('utf-8'))}.{_b64url_encode(json.dumps(claims, separators=(',', ':')).encode('utf-8'))}"
    sig = hmac.new(secret.encode("utf-8"), signing_input.encode("ascii"), hashlib.sha256).digest()
    return f"{signing_input}.{_b64url_encode(sig)}"


def verify_oidc_jwt(token: str, *, now: Optional[float] = None) -> Optional[Dict[str, Any]]:
    """Verify an OIDC JWT against configured issuer, audience, expiry, and signature.

    Returns normalized Fereld auth context (`key_id`, `name`, `role`, `org_id`, `auth_type`)
    or None if OIDC is not configured or the token is not a JWT.
    Raises ValueError on malformed/invalid/expired OIDC JWTs when OIDC is configured.
    """
    if not is_oidc_configured() or token.count(".") != 2:
        return None

    issuer = os.getenv("FERELD_OIDC_ISSUER", "").strip()
    audience = os.getenv("FERELD_OIDC_AUDIENCE", "").strip()
    secret = os.getenv("FERELD_OIDC_HS256_SECRET", "").strip()
    default_role = os.getenv("FERELD_OIDC_DEFAULT_ROLE", "member").strip().lower() or "member"
    default_org = os.getenv("FERELD_OIDC_DEFAULT_ORG", "default-org").strip() or "default-org"

    claims = verified_claims(token, issuer=issuer, audience=audience, secret=secret, now=now)
    sub = claims["sub"].strip()
    role_claim = str(claims.get("role") or claims.get("fereld_role") or default_role).strip().lower()
    if role_claim not in ("read_only", "viewer", "member", "developer", "admin"):
        role_claim = default_role
    org_id = str(claims.get("org_id") or claims.get("fereld_org") or default_org).strip() or default_org

    return {
        "key_id": f"oidc:{sub}",
        "name": str(claims.get("email") or claims.get("name") or sub),
        "role": role_claim,
        "org_id": org_id,
        "auth_type": "oidc",
        "is_root_admin": False,
        "is_agent": False,
    }
