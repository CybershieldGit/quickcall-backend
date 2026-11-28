"""
Client credits: 1 credit = ₹1.

The balance lives in tenants.wallet_balance; every change is also written to
credit_transactions so clients and the admin can see where credits went.

Calls are charged per second at the client's rate (credits per minute, set by
the admin). A call that is already running may take the balance below zero; a
new call never starts on zero or negative credits (see check_tenant_wallet_balance).
"""
import hashlib
import hmac
import uuid
from datetime import datetime
from typing import Any, Dict, Optional

import requests
from sqlalchemy import text

from app.config import settings
from app.db.session import sync_engine

RAZORPAY_API = "https://api.razorpay.com/v1"


def charge_for_call(duration_sec: float, rate_per_min: float) -> float:
    """Credits for a call, billed per second. Calls of 5 seconds or less are free."""
    if duration_sec <= 5:
        return 0.0
    return round(duration_sec * rate_per_min / 60.0, 2)


def record(conn, tenant_id: str, kind: str, credits: float, *, note: str = "", call_id: Optional[str] = None,
           reference: Optional[str] = None, actor: Optional[str] = None) -> float:
    """Write one credit history row using the tenant's current balance (call after updating the balance,
    inside the same transaction). Returns the balance after the change."""
    bal = conn.execute(text("SELECT wallet_balance FROM tenants WHERE tenant_id = :tid"), {"tid": tenant_id}).scalar()
    bal = round(float(bal or 0.0), 2)
    conn.execute(text("""
        INSERT INTO credit_transactions (txn_id, tenant_id, kind, credits, balance_after, call_id, reference, note, actor, created_at)
        VALUES (:id, :tid, :kind, :cr, :bal, :cid, :ref, :note, :actor, :now)
    """), {"id": uuid.uuid4().hex, "tid": tenant_id, "kind": kind, "cr": round(float(credits), 2), "bal": bal,
           "cid": call_id, "ref": reference, "note": (note or "")[:255], "actor": actor, "now": datetime.utcnow()})
    return bal


def add_credits(conn, tenant_id: str, credits: float, kind: str, *, note: str = "", reference: Optional[str] = None,
                actor: Optional[str] = None) -> float:
    """Add (or with a negative amount, remove) credits and record it. Caller commits."""
    conn.execute(text("UPDATE tenants SET wallet_balance = COALESCE(wallet_balance, 0) + :c WHERE tenant_id = :tid"),
                 {"c": round(float(credits), 2), "tid": tenant_id})
    return record(conn, tenant_id, kind, credits, note=note, reference=reference, actor=actor)


# ── Razorpay ─────────────────────────────────────────────────────────────────

def razorpay_enabled() -> bool:
    return bool(settings.RAZORPAY_KEY_ID and settings.RAZORPAY_KEY_SECRET)


def create_order(tenant_id: str, amount_inr: float, actor: str) -> Dict[str, Any]:
    """Create a Razorpay order for a recharge and remember it, so the payment can only credit this client."""
    amount_paise = int(round(amount_inr * 100))
    res = requests.post(
        f"{RAZORPAY_API}/orders",
        auth=(settings.RAZORPAY_KEY_ID, settings.RAZORPAY_KEY_SECRET),
        json={"amount": amount_paise, "currency": "INR", "receipt": f"cr_{uuid.uuid4().hex[:20]}",
              "notes": {"tenant_id": tenant_id, "credits": str(amount_inr)}},
        timeout=15,
    )
    if res.status_code >= 300:
        try:
            msg = res.json().get("error", {}).get("description") or res.text
        except Exception:
            msg = res.text
        raise RuntimeError(f"Razorpay: {msg}")
    order = res.json()
    with sync_engine.begin() as conn:
        conn.execute(text("""
            INSERT INTO credit_orders (order_id, tenant_id, amount_inr, status, created_by, created_at)
            VALUES (:oid, :tid, :amt, 'created', :by, :now)
        """), {"oid": order["id"], "tid": tenant_id, "amt": amount_inr, "by": actor, "now": datetime.utcnow()})
    return {"order_id": order["id"], "amount_paise": amount_paise, "currency": "INR", "key_id": settings.RAZORPAY_KEY_ID}


def _hmac(secret: str, msg: bytes) -> str:
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def verify_checkout_signature(order_id: str, payment_id: str, signature: str) -> bool:
    if not settings.RAZORPAY_KEY_SECRET:
        return False
    expected = _hmac(settings.RAZORPAY_KEY_SECRET, f"{order_id}|{payment_id}".encode())
    return hmac.compare_digest(expected, signature or "")


def verify_webhook_signature(body: bytes, signature: str) -> bool:
    if not settings.RAZORPAY_WEBHOOK_SECRET:
        return False
    return hmac.compare_digest(_hmac(settings.RAZORPAY_WEBHOOK_SECRET, body), signature or "")


def settle_order(order_id: str, payment_id: str, *, paid_paise: Optional[int] = None) -> Dict[str, Any]:
    """Mark a paid order and add its credits exactly once (checkout and webhook may both arrive)."""
    with sync_engine.begin() as conn:
        row = conn.execute(text("""
            UPDATE credit_orders SET status = 'paid', payment_id = :pid, paid_at = :now
            WHERE order_id = :oid AND status = 'created'
            RETURNING tenant_id, amount_inr
        """), {"pid": payment_id, "oid": order_id, "now": datetime.utcnow()}).fetchone()
        if not row:
            existing = conn.execute(text("SELECT tenant_id, status FROM credit_orders WHERE order_id = :oid"),
                                    {"oid": order_id}).fetchone()
            if not existing:
                return {"ok": False, "reason": "unknown_order"}
            bal = conn.execute(text("SELECT wallet_balance FROM tenants WHERE tenant_id = :t"), {"t": existing[0]}).scalar()
            return {"ok": existing[1] == "paid", "already": True, "tenant_id": existing[0], "balance": float(bal or 0)}
        tenant_id, amount = row[0], float(row[1])
        if paid_paise is not None and int(paid_paise) < int(round(amount * 100)):
            raise RuntimeError("Paid amount is less than the order amount")
        bal = add_credits(conn, tenant_id, amount, "recharge", note="Online recharge (Razorpay)",
                          reference=payment_id, actor="client")
    return {"ok": True, "tenant_id": tenant_id, "credits": amount, "balance": bal}
