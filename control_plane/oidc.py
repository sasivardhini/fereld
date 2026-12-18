"""Fail-closed OIDC / JWT verification and RBAC role mapping for Fereld SSO."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import time
from typing import Any, Dict, Optional


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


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

    parts = token.split(".")
    try:
        header = json.loads(_b64url_decode(parts[0]))
        claims = json.loads(_b64url_decode(parts[1]))
        signature = _b64url_decode(parts[2])
    except Exception as exc:
        raise ValueError("Malformed OIDC JWT") from exc

    if not isinstance(header, dict) or header.get("alg") != "HS256":
        raise ValueError("Unsupported OIDC JWT algorithm")
    if not isinstance(claims, dict):
        raise ValueError("Invalid OIDC JWT claims")

    signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
    expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    if not hmac.compare_digest(signature, expected_sig):
        raise ValueError("Invalid OIDC JWT signature")

    ts = time.time() if now is None else float(now)
    if claims.get("iss") != issuer:
        raise ValueError("OIDC JWT issuer mismatch")
    aud = claims.get("aud")
    aud_ok = aud == audience or (isinstance(aud, list) and audience in aud)
    if not aud_ok:
        raise ValueError("OIDC JWT audience mismatch")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or ts >= float(exp):
        raise ValueError("OIDC JWT expired")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and ts < float(nbf):
        raise ValueError("OIDC JWT not yet valid")
    sub = str(claims.get("sub") or "").strip()
    if not sub:
        raise ValueError("OIDC JWT missing subject")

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
