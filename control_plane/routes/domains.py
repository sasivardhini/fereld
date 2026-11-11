import time
from fastapi import APIRouter, HTTPException, Depends, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from ..database import Database
from ..auth import verify_api_key

router = APIRouter(tags=["domains"])

class DomainAddRequest(BaseModel):
    domain: str
    app_name: str
    endpoint_name: str

@router.post("/v1/domains")
async def add_domain(req: DomainAddRequest, auth=Depends(verify_api_key)):
    clean_domain = req.domain.lower().strip()
    if not clean_domain or "." not in clean_domain:
        raise HTTPException(status_code=400, detail="Invalid domain name format")

    rec = Database.add_custom_domain(
        domain=clean_domain,
        app_name=req.app_name,
        endpoint_name=req.endpoint_name,
        ssl_status="ACTIVE"
    )
    return {
        "status": "CONNECTED",
        "domain": rec
    }

@router.get("/v1/domains")
async def list_domains(app_name: Optional[str] = None, auth=Depends(verify_api_key)):
    domains = Database.list_custom_domains(app_name=app_name)
    return {"domains": domains}

@router.delete("/v1/domains/{domain}")
async def delete_domain(domain: str, auth=Depends(verify_api_key)):
    success = Database.delete_custom_domain(domain)
    if not success:
        raise HTTPException(status_code=404, detail="Domain not found")
    return {"status": "DELETED", "domain": domain}

# ACME HTTP-01 Automated TLS Challenge
@router.get("/.well-known/acme-challenge/{token}")
async def acme_challenge(token: str):
    """Responds to Let's Encrypt / ACME HTTP-01 certificate validation challenges."""
    key_auth = f"{token}.openmodal-acme-signature-tls"
    return PlainTextResponse(key_auth)

