"""
Client credits (1 credit = ₹1): balance, history and Razorpay online recharge.
"""
import asyncio
from datetime import datetime, timedelta
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import text

from app.config import settings
from app.core.auth import get_current_tenant_auth, resolve_tenant_scope
from app.db.session import sync_engine
from app.services.tenant import credits as cr

router = APIRouter(tags=["Client credits"])

KIND_LABEL = {
    "recharge": "Recharge",
    "topup": "Credits added",
    "call": "Call",
    "adjustment": "Adjustment",
    "opening": "Opening balance",
}


def _tenant_row(conn, tenant_id: str):
    row = conn.execute(text("""
        SELECT t.tenant_id, t.business_name, t.wallet_balance, t.rate_per_min, t.status, t.reseller_id, r.company_name
        FROM tenants t LEFT JOIN resellers r ON r.reseller_id = t.reseller_id
        WHERE t.tenant_id = :tid
    """), {"tid": tenant_id}).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Client not found.")
    return row


def _recharge_state(row) -> Dict[str, Any]:
    if row[5]:
        return {"enabled": False, "reason": f"Your credits are managed by your partner, {row[6] or row[5]}. Contact them to recharge."}
    if not cr.razorpay_enabled():
        return {"enabled": False, "reason": "Online recharge isn't switched on yet. Contact QwickCall support to add credits."}
    return {"enabled": True, "reason": "", "key_id": settings.RAZORPAY_KEY_ID}


@router.get("/api/v1/tenant/credits")
def get_credits(tenant_id: Optional[str] = None, limit: int = 50, offset: int = 0,
                auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    """Balance, rate, recent usage and the credit history for one client."""
    tid = resolve_tenant_scope(auth, tenant_id)
    limit = max(1, min(int(limit), 200))
    with sync_engine.begin() as conn:
        row = _tenant_row(conn, tid)
        balance = round(float(row[2] or 0.0), 2)
        rate = float(row[3] or 5.0)

        # Balances from before the history existed get one opening row, so the history adds up
        has_history = conn.execute(text("SELECT 1 FROM credit_transactions WHERE tenant_id = :t LIMIT 1"), {"t": tid}).fetchone()
        if not has_history and balance != 0:
            cr.record(conn, tid, "opening", balance, note="Balance when credit history started", actor="system")

        since = datetime.utcnow() - timedelta(days=30)
        used_30, added_30 = conn.execute(text("""
            SELECT COALESCE(SUM(CASE WHEN credits < 0 THEN -credits END), 0),
                   COALESCE(SUM(CASE WHEN credits > 0 AND kind IN ('recharge', 'topup') THEN credits END), 0)
            FROM credit_transactions WHERE tenant_id = :t AND created_at >= :since
        """), {"t": tid, "since": since}).fetchone()
        total = conn.execute(text("SELECT COUNT(*) FROM credit_transactions WHERE tenant_id = :t"), {"t": tid}).scalar() or 0
        rows = conn.execute(text("""
            SELECT txn_id, kind, credits, balance_after, call_id, reference, note, created_at
            FROM credit_transactions WHERE tenant_id = :t
            ORDER BY created_at DESC LIMIT :lim OFFSET :off
        """), {"t": tid, "lim": limit, "off": max(0, int(offset))}).fetchall()

    return {
        "tenant_id": tid,
        "name": row[1] or tid,
        "status": row[4] or "active",
        "balance": balance,
        "rate_per_min": rate,
        "minutes_left": round(max(0.0, balance) / rate, 1) if rate > 0 else None,
        "min_to_call": 10.0,
        "partner": row[6] if row[5] else None,
        "used_30d": round(float(used_30 or 0), 2),
        "added_30d": round(float(added_30 or 0), 2),
        "recharge": {**_recharge_state(row), "min": settings.CREDIT_MIN_RECHARGE, "max": settings.CREDIT_MAX_RECHARGE},
        "total": int(total),
        "history": [{
            "id": r[0], "kind": r[1], "label": KIND_LABEL.get(r[1], r[1].title()), "credits": round(float(r[2]), 2),
            "balance_after": round(float(r[3]), 2), "call_id": r[4], "reference": r[5], "note": r[6] or "",
            "at": r[7].isoformat() + "Z" if r[7] else None,
        } for r in rows],
    }


class OrderRequest(BaseModel):
    amount: float
    tenant_id: Optional[str] = None


@router.post("/api/v1/tenant/credits/order")
def create_recharge_order(req: OrderRequest, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    """Start an online recharge: creates a Razorpay order for this client."""
    tid = resolve_tenant_scope(auth, req.tenant_id)
    amount = round(float(req.amount or 0), 2)
    if amount != int(amount):
        raise HTTPException(status_code=400, detail="Recharge in whole rupees.")
    if amount < settings.CREDIT_MIN_RECHARGE or amount > settings.CREDIT_MAX_RECHARGE:
        raise HTTPException(status_code=400, detail=f"Recharge between ₹{settings.CREDIT_MIN_RECHARGE:,.0f} and ₹{settings.CREDIT_MAX_RECHARGE:,.0f}.")
    with sync_engine.connect() as conn:
        row = _tenant_row(conn, tid)
    state = _recharge_state(row)
    if not state["enabled"]:
        raise HTTPException(status_code=400, detail=state["reason"])
    try:
        order = cr.create_order(tid, amount, actor=str(auth.get("email") or auth.get("sub") or auth.get("role")))
    except Exception as e:
        print(f"[Credits] Razorpay order failed for {tid}: {e}")
        raise HTTPException(status_code=502, detail="Couldn't start the payment. Please try again in a minute.")
    return {**order, "name": row[1] or tid, "credits": amount}


class VerifyRequest(BaseModel):
    razorpay_order_id: str
    razorpay_payment_id: str
    razorpay_signature: str
    tenant_id: Optional[str] = None


@router.post("/api/v1/tenant/credits/verify")
def verify_recharge(req: VerifyRequest, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    """Called by the dashboard after Razorpay checkout succeeds. Adds the credits once the signature checks out."""
    tid = resolve_tenant_scope(auth, req.tenant_id)
    with sync_engine.connect() as conn:
        owner = conn.execute(text("SELECT tenant_id FROM credit_orders WHERE order_id = :o"), {"o": req.razorpay_order_id}).scalar()
    if owner != tid:
        raise HTTPException(status_code=404, detail="Payment not found for this account.")
    if not cr.verify_checkout_signature(req.razorpay_order_id, req.razorpay_payment_id, req.razorpay_signature):
        raise HTTPException(status_code=400, detail="Payment could not be verified.")
    res = cr.settle_order(req.razorpay_order_id, req.razorpay_payment_id)
    if not res.get("ok"):
        raise HTTPException(status_code=400, detail="Payment could not be applied.")
    return {"status": "success", "balance": res.get("balance"), "credits": res.get("credits")}


@router.post("/api/v1/payments/razorpay/webhook", include_in_schema=False)
async def razorpay_webhook(request: Request):
    """Backup path: Razorpay tells us about a paid order even if the client closed the page before verify ran."""
    body = await request.body()
    if not cr.verify_webhook_signature(body, request.headers.get("X-Razorpay-Signature", "")):
        raise HTTPException(status_code=400, detail="Bad signature")
    try:
        event = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Bad payload")
    name = event.get("event")
    payload = event.get("payload") or {}
    payment = (payload.get("payment") or {}).get("entity") or {}
    order = (payload.get("order") or {}).get("entity") or {}
    order_id = order.get("id") or payment.get("order_id")
    if name in ("payment.captured", "order.paid") and order_id and payment.get("id"):
        try:
            await asyncio.to_thread(cr.settle_order, order_id, payment["id"], paid_paise=payment.get("amount"))
        except Exception as e:
            print(f"[Credits] Webhook settle failed for {order_id}: {e}")
            raise HTTPException(status_code=500, detail="Settle failed")
    # payment.failed is ignored on purpose: the client can retry on the same order in the checkout.
    return {"ok": True}
