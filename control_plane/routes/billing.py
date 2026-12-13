import hmac
import hashlib
import json
import time
import uuid
from fastapi import APIRouter, HTTPException, Depends, Request, Query
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from .. import config
from ..config import STRIPE_WEBHOOK_SECRET, is_loopback_host
from ..database import Database
from ..auth import verify_api_key, require_role, enforce_org_ownership

router = APIRouter(prefix="/v1/billing", tags=["billing"])

class TopupRequest(BaseModel):
    amount_usd: float = Field(gt=0.0, le=1000000.0, allow_inf_nan=False, description="Amount in USD to add to wallet")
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
async def topup_wallet(req: TopupRequest, auth=Depends(require_role("admin"))):
    if not auth.get("is_root_admin"):
        raise HTTPException(status_code=403, detail="Root administrator required for manual credits")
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
async def list_transactions(org_id: Optional[str] = None, limit: int = Query(default=50, ge=1, le=500), auth: dict = Depends(require_role("read_only"))):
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


class BudgetRequest(BaseModel):
    monthly_limit_usd: float = Field(gt=0.0)
    alert_threshold_pct: int = Field(default=80, ge=1, le=100)


@router.post("/budget")
async def set_org_budget(req: BudgetRequest, auth: dict = Depends(require_role("admin"))):
    org_id = auth.get("org_id", "default-org")
    return Database.set_org_budget(org_id, req.monthly_limit_usd, req.alert_threshold_pct)


@router.get("/budget")
async def get_org_budget(auth: dict = Depends(require_role("read_only"))):
    return Database.check_budget_allowed(auth.get("org_id", "default-org"))


@router.get("/cost-allocation")
async def get_cost_allocation(auth: dict = Depends(require_role("read_only"))):
    org_id = auth.get("org_id", "default-org")
    return {"org_id": org_id, "allocations": Database.get_project_cost_allocation(org_id)}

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
    Authenticates Stripe webhooks and performs idempotent, server-side-verified payment reconciliation.
    """
    raw_body = await request.body()
    webhook_secret = STRIPE_WEBHOOK_SECRET or getattr(config, "STRIPE_WEBHOOK_SECRET", "")
    if webhook_secret:
        _verify_stripe_signature(raw_body, request.headers.get("Stripe-Signature", ""), webhook_secret)
    else:
        raise HTTPException(
            status_code=503,
            detail="Stripe webhook secret (OPENMODAL_STRIPE_WEBHOOK_SECRET) is required.",
        )

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event_id = str(body.get("id") or "").strip()
    event_type = str(body.get("type") or "").strip()
    obj = (body.get("data") or {}).get("object") or {}
    metadata = obj.get("metadata") or {}
    org_id = str(metadata.get("org_id") or "").strip()

    if not event_id:
        raise HTTPException(status_code=400, detail="Missing Stripe event id")
    if not org_id:
        raise HTTPException(status_code=400, detail="Missing metadata.org_id for payment ownership binding")

    # Verify organization exists on the server side (never auto-create from webhook)
    org_row = Database.get_organization(org_id) if hasattr(Database, "get_organization") else None
    if org_row is None:
        from ..db_backend import get_db
        conn = get_db()
        cur = conn.cursor()
        try:
            cur.execute("SELECT org_id FROM organizations WHERE org_id = ?", (org_id,))
            org_row = cur.fetchone()
        finally:
            cur.close()
            conn.close()
    if not org_row:
        raise HTTPException(status_code=404, detail=f"Organization '{org_id}' not found")

    idem_key = f"stripe:{event_id}"
    if event_type == "checkout.session.completed":
        if obj.get("payment_status") != "paid":
            raise HTTPException(status_code=400, detail="Payment is not settled (payment_status != 'paid')")
        if str(obj.get("currency") or "").lower() != "usd":
            raise HTTPException(status_code=400, detail="Unsupported currency; only USD is accepted")
        amount_cents = int(obj.get("amount_total") or 0)
        if amount_cents <= 0:
            raise HTTPException(status_code=400, detail="Invalid non-positive amount_total")
        wallet = Database.topup_wallet(
            org_id,
            amount_cents / 100.0,
            description=f"Stripe checkout {event_id}",
            idempotency_key=idem_key,
        )
        return {"status": "RECONCILED_CREDIT", "event_id": event_id, "org_id": org_id, "wallet": wallet}

    if event_type in ("charge.refunded", "charge.dispute.created"):
        amount_cents = int(obj.get("amount_refunded") or obj.get("amount") or 0)
        if amount_cents <= 0:
            raise HTTPException(status_code=400, detail="Invalid non-positive refund/dispute amount")
        kind = "REFUND" if event_type == "charge.refunded" else "CHARGEBACK"
        wallet = Database.reconcile_refund_or_chargeback(
            org_id,
            amount_cents / 100.0,
            kind=kind,
            idempotency_key=idem_key,
            description=f"Stripe {event_type} {event_id}",
        )
        return {"status": f"RECONCILED_{kind}", "event_id": event_id, "org_id": org_id, "wallet": wallet}

    return {"status": "IGNORED_EVENT", "event_id": event_id, "type": event_type}
