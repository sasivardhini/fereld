import csv
import io
import hmac
import hashlib
import json
import time
from fastapi import APIRouter, HTTPException, Depends, Request, Query
from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any
from .. import config
from ..config import STRIPE_WEBHOOK_SECRET
from ..database import Database
from ..auth import require_role, enforce_org_ownership, require_platform_operator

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
        output = io.StringIO(newline="")
        writer = csv.writer(output)
        writer.writerow(("transaction_id", "org_id", "type", "amount_usd", "amount_cents", "description", "created_at"))
        for tx in txs:
            description = str(tx.get("description") or "")
            if description.lstrip().startswith(("=", "+", "-", "@")):
                description = "'" + description
            writer.writerow((tx["transaction_id"], tx["org_id"], tx["type"], tx["amount_usd"],
                             tx["amount_cents"], description, tx["created_at"]))
        return PlainTextResponse(output.getvalue(), media_type="text/csv")
    return {"org_id": target_org, "transactions": txs}


class ReconcileRequest(BaseModel):
    org_id: Optional[str] = Field(default=None, min_length=1)
    amount_usd: float = Field(gt=0.0, allow_inf_nan=False)
    kind: str = "REFUND"
    idempotency_key: str = Field(min_length=1, max_length=255)
    description: str = "Manual reconciliation"


@router.post("/reconcile")
async def reconcile_billing(req: ReconcileRequest, auth: dict = Depends(require_role("admin"))):
    require_platform_operator(auth)
    org_id = req.org_id or auth["org_id"]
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
    """Verifies Stripe-Signature HMAC-SHA256 header when FERELD_STRIPE_WEBHOOK_SECRET is configured."""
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


class CheckoutBindingRequest(BaseModel):
    amount_usd: float = Field(gt=0.0, le=100000.0)
    currency: str = "usd"
    success_url: str = "https://fereld.local/billing/success"
    cancel_url: str = "https://fereld.local/billing/cancel"


@router.post("/checkout-binding")
async def create_checkout_binding(req: CheckoutBindingRequest, auth: dict = Depends(require_role("admin"))):
    import os
    import urllib.parse
    import urllib.request

    stripe_key = os.getenv("FERELD_STRIPE_API_KEY", "").strip()
    if not stripe_key:
        raise HTTPException(status_code=503, detail="FERELD_STRIPE_API_KEY is required to create Stripe Checkout sessions")

    org_id = auth.get("org_id", "default-org")
    cents = int(round(req.amount_usd * 100))
    form = urllib.parse.urlencode({
        "mode": "payment",
        "success_url": req.success_url,
        "cancel_url": req.cancel_url,
        "line_items[0][quantity]": "1",
        "line_items[0][price_data][currency]": req.currency.lower(),
        "line_items[0][price_data][unit_amount]": str(cents),
        "line_items[0][price_data][product_data][name]": f"Fereld Wallet Top-Up ({org_id})",
        "metadata[org_id]": org_id,
    }).encode("utf-8")
    api_req = urllib.request.Request(
        "https://api.stripe.com/v1/checkout/sessions",
        data=form,
        headers={"Authorization": f"Bearer {stripe_key}", "Content-Type": "application/x-www-form-urlencoded"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(api_req, timeout=10.0) as resp:
            session_data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Stripe Checkout session creation failed: {exc}")

    binding = Database.create_payment_binding(org_id, req.amount_usd, currency=req.currency, binding_id=session_data["id"])
    return {**binding, "checkout_url": session_data.get("url")}


@router.post("/webhook/stripe")
async def stripe_webhook(request: Request):
    """
    Authenticates Stripe webhooks and reconciles against server-created payment_bindings
    with cumulative refund delta tracking and atomic idempotency.
    """
    raw_body = await request.body()
    webhook_secret = STRIPE_WEBHOOK_SECRET or getattr(config, "STRIPE_WEBHOOK_SECRET", "")
    if webhook_secret:
        _verify_stripe_signature(raw_body, request.headers.get("Stripe-Signature", ""), webhook_secret)
    else:
        raise HTTPException(
            status_code=503,
            detail="Stripe webhook secret (FERELD_STRIPE_WEBHOOK_SECRET) is required.",
        )

    try:
        body = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    event_id = str(body.get("id") or "").strip()
    event_type = str(body.get("type") or "").strip()
    obj = (body.get("data") or {}).get("object") or {}
    binding_id = str(obj.get("id") or (obj.get("metadata") or {}).get("binding_id") or "").strip()
    payment_intent_id = str(obj.get("payment_intent") or "").strip() or None
    charge_id = str(obj.get("charge") or (obj.get("id") if str(obj.get("id", "")).startswith("ch_") else "") or "").strip() or None
    if binding_id.startswith("ch_") or binding_id.startswith("dp_"):
        binding_id = str((obj.get("metadata") or {}).get("binding_id") or "").strip()

    if not event_id:
        raise HTTPException(status_code=400, detail="Missing Stripe event id")
    if not binding_id and not payment_intent_id and not charge_id:
        raise HTTPException(status_code=400, detail="Missing server-created payment binding / payment_intent / charge id")

    currency = str(obj.get("currency") or "").lower()
    if event_type == "checkout.session.completed":
        if obj.get("payment_status") != "paid":
            raise HTTPException(status_code=400, detail="Payment is not settled (payment_status != 'paid')")
        amount_cents = int(obj.get("amount_total") or 0)
        if amount_cents <= 0:
            raise HTTPException(status_code=400, detail="Invalid non-positive amount_total")
        try:
            res = Database.reconcile_stripe_payment(
                event_id,
                event_type,
                binding_id,
                amount_cents,
                currency,
                payment_intent_id=payment_intent_id,
                charge_id=charge_id,
            )
            return {**res, "event_id": event_id}
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    if event_type in ("charge.refunded", "charge.dispute.created"):
        refunded_total_cents = int(obj.get("amount_refunded") or obj.get("amount") or 0)
        if refunded_total_cents <= 0:
            raise HTTPException(status_code=400, detail="Invalid non-positive refund/dispute amount")
        try:
            res = Database.reconcile_stripe_payment(
                event_id,
                event_type,
                binding_id,
                int(obj.get("amount") or refunded_total_cents),
                currency or "usd",
                refunded_total_cents=refunded_total_cents,
                payment_intent_id=payment_intent_id,
                charge_id=charge_id,
            )
            return {**res, "event_id": event_id}
        except KeyError as e:
            raise HTTPException(status_code=404, detail=str(e))
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

    return {"status": "IGNORED_EVENT", "event_id": event_id, "type": event_type}
