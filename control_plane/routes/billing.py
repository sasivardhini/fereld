import hmac
import hashlib
import json
import time
import uuid
from fastapi import APIRouter, HTTPException, Depends, Request
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from .. import config
from ..config import STRIPE_WEBHOOK_SECRET, is_loopback_host
from ..database import Database
from ..auth import verify_api_key, require_role, enforce_org_ownership

router = APIRouter(prefix="/v1/billing", tags=["billing"])

class TopupRequest(BaseModel):
    amount_usd: float = Field(gt=0.0, description="Amount in USD to add to wallet")
    org_id: Optional[str] = None
    description: Optional[str] = "Manual Wallet Top-Up"

class StripeWebhookEvent(BaseModel):
    type: str = "checkout.session.completed"
    data: Dict[str, Any] = Field(default_factory=dict)

@router.get("/wallet")
async def get_wallet(org_id: Optional[str] = None, auth=Depends(require_role("read_only"))):
    target_org = org_id or auth.get("org_id", "default-org")
    enforce_org_ownership(target_org, auth, "Billing wallet")
    wallet = Database.get_wallet(target_org)
    txs = Database.list_transactions(target_org, limit=10)
    return {
        "status": "OK",
        "wallet": wallet,
        "recent_transactions": txs
    }

@router.post("/topup")
async def topup_wallet(req: TopupRequest, auth=Depends(verify_api_key)):
    target_org = req.org_id or auth.get("org_id", "default-org")
    enforce_org_ownership(target_org, auth, "Billing wallet")
    updated = Database.topup_wallet(target_org, req.amount_usd, description=req.description or "Top-Up")
    return {
        "status": "TOPPED_UP",
        "added_usd": req.amount_usd,
        "new_balance_usd": updated["balance_usd"],
        "org_id": target_org
    }

@router.get("/transactions")
async def list_transactions(org_id: Optional[str] = None, limit: int = 50, auth: dict = Depends(require_role("read_only"))):
    target_org = org_id or auth.get("org_id", "default-org")
    enforce_org_ownership(target_org, auth, "Billing transactions")
    txs = Database.list_transactions(target_org, limit=limit)
    return {
        "org_id": target_org,
        "transactions": txs
    }


@router.get("/export")
async def export_billing_usage(
    org_id: Optional[str] = None,
    format: str = "json",
    limit: int = 500,
    auth: dict = Depends(require_role("read_only")),
):
    from fastapi.responses import PlainTextResponse
    target_org = org_id or auth.get("org_id", "default-org")
    enforce_org_ownership(target_org, auth, "Billing export")
    txs = Database.list_transactions(target_org, limit=limit)
    if format.lower() == "csv":
        lines = ["transaction_id,org_id,type,amount_usd,amount_cents,description,created_at"]
        for t in txs:
            desc = str(t.get("description") or "").replace(",", " ")
            lines.append(
                f"{t.get('transaction_id')},{t.get('org_id')},{t.get('type')},{t.get('amount_usd')},{t.get('amount_cents', 0)},{desc},{t.get('created_at')}"
            )
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/csv")
    return {"org_id": target_org, "transactions": txs}


class ReconcileRequest(BaseModel):
    amount_usd: float = Field(gt=0.0)
    kind: str = "REFUND"
    idempotency_key: Optional[str] = None
    description: str = "Manual reconciliation"


@router.post("/reconcile")
async def reconcile_billing(req: ReconcileRequest, auth: dict = Depends(require_role("admin"))):
    org_id = auth.get("org_id", "default-org")
    try:
        wallet = Database.reconcile_refund_or_chargeback(
            org_id,
            req.amount_usd,
            kind=req.kind,
            idempotency_key=req.idempotency_key,
            description=req.description,
        )
        return {"status": "RECONCILED", "wallet": wallet}
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

def _verify_stripe_signature(raw_body: bytes, sig_header: str, secret: str) -> None:
    """Verifies Stripe-Signature HMAC-SHA256 header when OPENMODAL_STRIPE_WEBHOOK_SECRET is configured."""
    if not sig_header:
        raise HTTPException(status_code=401, detail="Missing Stripe-Signature header")

    timestamp = None
    v1_sigs: List[str] = []
    for part in sig_header.split(","):
        if "=" not in part:
            continue
        k, v = part.strip().split("=", 1)
        if k == "t":
            timestamp = v
        elif k == "v1":
            v1_sigs.append(v)

    if not timestamp or not v1_sigs:
        raise HTTPException(status_code=401, detail="Malformed Stripe-Signature header")

    try:
        ts_int = int(timestamp)
    except ValueError:
        raise HTTPException(status_code=401, detail="Invalid Stripe-Signature timestamp")

    if abs(time.time() - ts_int) > 300:
        raise HTTPException(status_code=401, detail="Expired Stripe-Signature timestamp")

    signed_payload = f"{timestamp}.".encode("utf-8") + raw_body
    expected_sig = hmac.new(secret.encode("utf-8"), signed_payload, hashlib.sha256).hexdigest()
    if not any(hmac.compare_digest(expected_sig, s) for s in v1_sigs):
        raise HTTPException(status_code=401, detail="Invalid Stripe-Signature")


@router.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    """
    Stripe-compatible webhook handler for automated credit recharging.
    Parses checkout.session.completed or charge.succeeded and adds credits.
    Verifies Stripe-Signature HMAC when OPENMODAL_STRIPE_WEBHOOK_SECRET is configured.
    """
    raw_body = await request.body()
    webhook_secret = STRIPE_WEBHOOK_SECRET or getattr(config, "STRIPE_WEBHOOK_SECRET", "")
    if webhook_secret:
        _verify_stripe_signature(raw_body, request.headers.get("Stripe-Signature", ""), webhook_secret)
    elif not is_loopback_host(getattr(config, "HOST", "127.0.0.1")):
        raise HTTPException(
            status_code=503,
            detail="Stripe webhook secret (OPENMODAL_STRIPE_WEBHOOK_SECRET) is required when binding to a non-loopback host.",
        )

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event_type = body.get("type", "")
    data_obj = body.get("data", {}).get("object", {})

    if event_type in ("checkout.session.completed", "charge.succeeded", "payment_intent.succeeded"):
        # Extract amount (Stripe amounts are in cents)
        amount_cents = data_obj.get("amount", 2500)
        amount_usd = amount_cents / 100.0
        customer_email = data_obj.get("customer_email", "billing@customer.com")
        org_id = data_obj.get("client_reference_id") or data_obj.get("metadata", {}).get("org_id", "default-org")

        Database.topup_wallet(
            org_id=org_id,
            amount_usd=amount_usd,
            description=f"Stripe Payment ({event_type}) - {customer_email}"
        )
        return {"received": True, "type": event_type, "credited_usd": amount_usd, "org_id": org_id}

    return {"received": True, "type": event_type, "action": "ignored"}
