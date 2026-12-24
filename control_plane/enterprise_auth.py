"""
Phase 4 — OIDC / Enterprise SSO & OpenBao External Secret Manager Adapters.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import time
import requests
from typing import Any, Dict, Optional
from urllib.parse import urlparse


def _b64url_decode(segment: str) -> bytes:
    pad = "=" * (-len(segment) % 4)
    return base64.b64decode(segment + pad, altchars=b"-_", validate=True)


def verified_claims(token: str, *, issuer: str, audience: str, secret: Optional[str], now: Optional[float]) -> Dict[str, Any]:
    """Validate the signed identity before either caller applies its role policy."""
    if not (secret and secret.strip() and issuer and audience):
        raise ValueError("OIDC requires a signing secret, issuer and audience")
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Malformed OIDC JWT")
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
    if type(exp) not in (int, float) or (type(exp) is float and not math.isfinite(exp)) or ts >= exp:
        raise ValueError("OIDC JWT expired")
    nbf = claims.get("nbf")
    if "nbf" in claims and (type(nbf) not in (int, float) or (type(nbf) is float and not math.isfinite(nbf)) or ts < nbf):
        raise ValueError("OIDC JWT not yet valid")
    if not isinstance(claims.get("sub"), str) or not claims["sub"].strip():
        raise ValueError("OIDC JWT missing subject")

    return claims


def verify_oidc_jwt(
    id_token: str,
    *,
    expected_issuer: str,
    expected_audience: str,
    hs256_secret: Optional[str] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Map verified issuer claims for the explicit enterprise adapter."""
    claims = verified_claims(id_token, issuer=expected_issuer, audience=expected_audience,
                             secret=hs256_secret, now=now)
    groups = claims.get("groups", [])
    if not isinstance(groups, list):
        raise ValueError("OIDC groups must be an array")
    role = claims.get("fereld_role") or ("admin" if "admin" in groups else "member")
    org_id = claims.get("fereld_org") or "default-org"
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
        if urlparse(self.addr).hostname in ("127.0.0.1", "localhost", "::1"):
            self._session.trust_env = False

    def _request(self, method: str, path: str, **kwargs) -> Dict[str, Any]:
        url = f"{self.addr}/v1/{self.mount}/data/{path.lstrip('/')}"
        resp = self._session.request(
            method, url, headers={"X-Vault-Token": self.token}, timeout=10, allow_redirects=False, **kwargs
        )
        if 300 <= resp.status_code < 400:
            raise ValueError("OpenBao redirects are not permitted")
        resp.raise_for_status()
        return resp.json()

    def put_secret(self, path: str, data: Dict[str, str]) -> Dict[str, Any]:
        return self._request("POST", path, json={"data": data})

    def get_secret(self, path: str) -> Dict[str, str]:
        parsed = self._request("GET", path)
        return dict((parsed.get("data") or {}).get("data") or {})
