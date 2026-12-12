import os
import re
import time
import shutil
import subprocess
from pathlib import Path
from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from ..database import Database
from ..auth import verify_api_key, enforce_org_ownership

router = APIRouter(tags=["domains"])

CERT_BASE_DIR = Path(os.getenv("OPENMODAL_CERT_DIR", "/tmp/openmodal_certs"))
_DOMAIN_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,250}[a-z0-9]$")


def _issue_local_tls_cert(domain: str, validity_days: int = 90) -> Dict[str, Any]:
    """Generates a local SAN X.509 certificate + private key via OpenSSL for the domain."""
    clean = domain.lower().strip()
    expires_at = time.time() + validity_days * 86400
    openssl_bin = shutil.which("openssl")
    if not openssl_bin or not _DOMAIN_RE.match(clean):
        return {"cert_path": None, "key_path": None, "cert_fingerprint": None, "cert_expires_at": expires_at}

    domain_dir = CERT_BASE_DIR / clean
    domain_dir.mkdir(parents=True, exist_ok=True)
    key_path = domain_dir / "privkey.pem"
    cert_path = domain_dir / "fullchain.pem"
    try:
        subprocess.run(
            [
                openssl_bin, "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                "-keyout", str(key_path),
                "-out", str(cert_path),
                "-days", str(validity_days),
                "-subj", f"/CN={clean}",
                "-addext", f"subjectAltName=DNS:{clean}",
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=15,
        )
        fp_proc = subprocess.run(
            [openssl_bin, "x509", "-noout", "-fingerprint", "-sha256", "-in", str(cert_path)],
            check=True,
            capture_output=True,
            text=True,
            timeout=10,
        )
        fingerprint = fp_proc.stdout.strip().split("=", 1)[-1].strip()
        return {
            "cert_path": str(cert_path),
            "key_path": str(key_path),
            "cert_fingerprint": fingerprint,
            "cert_expires_at": expires_at,
        }
    except Exception:
        return {"cert_path": None, "key_path": None, "cert_fingerprint": None, "cert_expires_at": expires_at}


class DomainAddRequest(BaseModel):
    domain: str
    app_name: str
    endpoint_name: str


class AcmeChallengeRequest(BaseModel):
    token: str
    key_authorization: Optional[str] = None


@router.post("/v1/domains")
async def add_domain(req: DomainAddRequest, auth=Depends(verify_api_key)):
    clean_domain = req.domain.lower().strip()
    if not clean_domain or "." not in clean_domain or not _DOMAIN_RE.match(clean_domain):
        raise HTTPException(status_code=400, detail="Invalid domain name format")

    existing = Database.get_custom_domain(clean_domain)
    if existing:
        enforce_org_ownership(existing.get("org_id"), auth, "Domain")

    org_id = auth.get("org_id", "default-org")
    cert_info = _issue_local_tls_cert(clean_domain, validity_days=90)
    rec = Database.add_custom_domain(
        domain=clean_domain,
        app_name=req.app_name,
        endpoint_name=req.endpoint_name,
        ssl_status="SELF_SIGNED" if cert_info["cert_path"] and cert_info["key_path"] else "ERROR",
        cert_path=cert_info["cert_path"],
        key_path=cert_info["key_path"],
        cert_fingerprint=cert_info["cert_fingerprint"],
        cert_expires_at=cert_info["cert_expires_at"],
        org_id=org_id,
    )
    return {
        "status": "CONNECTED",
        "domain": rec
    }


@router.post("/v1/domains/{domain}/challenge")
async def register_acme_challenge(domain: str, req: AcmeChallengeRequest, auth=Depends(verify_api_key)):
    clean_domain = domain.lower().strip()
    existing = Database.get_custom_domain(clean_domain)
    if existing:
        enforce_org_ownership(existing.get("org_id"), auth, "Domain")
    if not existing:
        raise HTTPException(status_code=404, detail="Domain not found")
    token = req.token.strip()
    if not token or "/" in token or ".." in token:
        raise HTTPException(status_code=400, detail="Invalid ACME token")
    if not req.key_authorization:
        raise HTTPException(status_code=400, detail="ACME key authorization is required")
    key_auth = req.key_authorization
    saved = Database.save_acme_challenge(token=token, domain=clean_domain, key_authorization=key_auth)
    return {"status": "CHALLENGE_REGISTERED", "challenge": saved}


@router.post("/v1/domains/{domain}/renew")
async def renew_domain_cert(domain: str, auth=Depends(verify_api_key)):
    clean_domain = domain.lower().strip()
    existing = Database.get_custom_domain(clean_domain)
    if not existing:
        raise HTTPException(status_code=404, detail="Domain not found")
    enforce_org_ownership(existing.get("org_id"), auth, "Domain")
    cert_info = _issue_local_tls_cert(clean_domain, validity_days=90)
    rec = Database.add_custom_domain(
        domain=clean_domain,
        app_name=existing["app_name"],
        endpoint_name=existing["endpoint_name"],
        ssl_status="SELF_SIGNED" if cert_info["cert_path"] and cert_info["key_path"] else "ERROR",
        cert_path=cert_info["cert_path"],
        key_path=cert_info["key_path"],
        cert_fingerprint=cert_info["cert_fingerprint"],
        cert_expires_at=cert_info["cert_expires_at"],
        org_id=existing.get("org_id") or auth.get("org_id", "default-org"),
    )
    return {"status": "RENEWED", "domain": rec}


@router.get("/v1/domains/{domain}/cert")
async def get_domain_cert(domain: str, auth=Depends(verify_api_key)):
    clean_domain = domain.lower().strip()
    existing = Database.get_custom_domain(clean_domain)
    if not existing:
        raise HTTPException(status_code=404, detail="Domain not found")
    enforce_org_ownership(existing.get("org_id"), auth, "Domain")
    return {
        "domain": clean_domain,
        "ssl_status": existing.get("ssl_status"),
        "cert_path": existing.get("cert_path"),
        "cert_fingerprint": existing.get("cert_fingerprint"),
        "cert_expires_at": existing.get("cert_expires_at"),
    }


@router.get("/v1/domains")
async def list_domains(app_name: Optional[str] = None, auth=Depends(verify_api_key)):
    domains = Database.list_custom_domains(app_name=app_name, org_id=auth.get("org_id", "default-org"))
    return {"domains": domains}


@router.delete("/v1/domains/{domain}")
async def delete_domain(domain: str, auth=Depends(verify_api_key)):
    clean_domain = domain.lower().strip()
    existing = Database.get_custom_domain(clean_domain)
    if not existing:
        raise HTTPException(status_code=404, detail="Domain not found")
    enforce_org_ownership(existing.get("org_id"), auth, "Domain")
    success = Database.delete_custom_domain(clean_domain)
    if not success:
        raise HTTPException(status_code=404, detail="Domain not found")
    return {"status": "DELETED", "domain": clean_domain}


# ACME HTTP-01 Automated TLS Challenge
@router.get("/.well-known/acme-challenge/{token}")
async def acme_challenge(token: str):
    """Responds only to explicitly registered ACME HTTP-01 challenges."""
    stored = Database.get_acme_challenge(token)
    if stored:
        return PlainTextResponse(stored["key_authorization"])
    raise HTTPException(status_code=404, detail="Unknown ACME challenge")

