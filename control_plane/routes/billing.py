import hmac
import hashlib
import json
import time
import uuid
from fastapi import APIRouter, HTTPException, Depends, Request
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from ..config import STRIPE_WEBHOOK_SECRET
from ..database import Database
from ..auth import verify_api_key

router = APIRouter(prefix="/v1/billing", tags=["billing"])

class TopupRequest(BaseModel):
    amount_usd: float = Field(gt=0.0, description="Amount in USD to add to wallet")
    org_id: str = "default-org"
    description: Optional[str] = "Manual Wallet Top-Up"

class StripeWebhookEvent(BaseModel):
    type: str = "checkout.session.completed"
    data: Dict[str, Any] = Field(default_factory=dict)

@router.get("/wallet")
async def get_wallet(org_id: str = "default-org", auth=Depends(verify_api_key)):
    wallet = Database.get_wallet(org_id)
    txs = Database.list_transactions(org_id, limit=10)
    return {
        "status": "OK",
        "wallet": wallet,
        "recent_transactions": txs
    }

@router.post("/topup")
async def topup_wallet(req: TopupRequest, auth=Depends(verify_api_key)):
    updated = Database.topup_wallet(req.org_id, req.amount_usd, description=req.description or "Top-Up")
    return {
        "status": "TOPPED_UP",
        "added_usd": req.amount_usd,
        "new_balance_usd": updated["balance_usd"],
        "org_id": req.org_id
    }

@router.get("/transactions")
async def list_transactions(org_id: str = "default-org", limit: int = 50, auth=Depends(verify_api_key)):
    txs = Database.list_transactions(org_id, limit=limit)
    return {
        "org_id": org_id,
        "transactions": txs
    }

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
    if STRIPE_WEBHOOK_SECRET:
        _verify_stripe_signature(raw_body, request.headers.get("Stripe-Signature", ""), STRIPE_WEBHOOK_SECRET)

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
