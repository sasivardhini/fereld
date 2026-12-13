"""
Phase 4 — OIDC / Enterprise SSO & OpenBao External Secret Manager Adapters.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import requests
from typing import Any, Dict, Optional


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def verify_oidc_jwt(
    id_token: str,
    *,
    expected_issuer: str,
    expected_audience: str,
    hs256_secret: Optional[str] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Validates an OIDC ID token (JWT) checking signature (HS256 when secret provided),
    issuer (`iss`), audience (`aud`), and expiration (`exp`), returning mapped org & role claims.
    """
    parts = (id_token or "").split(".")
    if len(parts) != 3:
        raise ValueError("Malformed OIDC JWT")

    header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
    claims = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
    sig_bytes = _b64url_decode(parts[2])

    alg = header.get("alg", "")
    if hs256_secret is not None:
        if alg != "HS256":
            raise ValueError(f"Unsupported JWT alg '{alg}' for HMAC verification")
        signing_input = f"{parts[0]}.{parts[1]}".encode("ascii")
        expected_sig = hmac.new(hs256_secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
        if not hmac.compare_digest(sig_bytes, expected_sig):
            raise ValueError("Invalid OIDC JWT signature")

    ts = now if now is not None else time.time()
    if claims.get("iss") != expected_issuer:
        raise ValueError(f"OIDC issuer mismatch: {claims.get('iss')}")
    aud = claims.get("aud")
    if isinstance(aud, list):
        if expected_audience not in aud:
            raise ValueError("OIDC audience mismatch")
    elif aud != expected_audience:
        raise ValueError("OIDC audience mismatch")

    exp = claims.get("exp")
    if exp is None or float(exp) < ts:
        raise ValueError("OIDC token expired")

    role = claims.get("openmodal_role") or ("admin" if "admin" in (claims.get("groups") or []) else "member")
    org_id = claims.get("openmodal_org") or "default-org"
    return {
        "sub": claims.get("sub", ""),
        "email": claims.get("email", ""),
        "org_id": org_id,
        "role": role,
        "claims": claims,
    }


class OpenBaoClient:
    """Optional external secret manager client for OpenBao / HashiCorp Vault KV v2."""

    def __init__(self, addr: str, token: str, mount: str = "secret"):
        self.addr = addr.rstrip("/")
        self.token = token
        self.mount = mount.strip("/")
        self._session = requests.Session()
        if "127.0.0.1" in self.addr or "localhost" in self.addr:
            self._session.trust_env = False

    def put_secret(self, path: str, data: Dict[str, str]) -> Dict[str, Any]:
        url = f"{self.addr}/v1/{self.mount}/data/{path.lstrip('/')}"
        resp = self._session.post(
            url,
            json={"data": data},
            headers={"X-Vault-Token": self.token},
            timeout=10,
        )
        resp.raise_for_status()
        return resp.json()

    def get_secret(self, path: str) -> Dict[str, str]:
        url = f"{self.addr}/v1/{self.mount}/data/{path.lstrip('/')}"
        resp = self._session.get(
            url,
            headers={"X-Vault-Token": self.token},
            timeout=10,
        )
        resp.raise_for_status()
        parsed = resp.json()
        return dict((parsed.get("data") or {}).get("data") or {})
