"""
Client entitlements: which features a client may use and how much (agents, numbers, simultaneous calls...).

Effective entitlements = plan preset (trial/starter/growth/business/enterprise) + per-client admin overrides.
Clients with no entitlement row are "legacy": everything allowed and unlimited, exactly as before plans existed,
so live clients are never cut off by deploying this. The admin assigns them a plan when ready.
"""
import json
import threading
import time
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError

from app.db.session import read_engine, sync_engine

UNLIMITED = None

FEATURES: Dict[str, Dict[str, str]] = {
    "inbound_calls": {"label": "Inbound AI calls", "desc": "AI answers calls to the client's number"},
    "outbound_calls": {"label": "Outbound calls", "desc": "Place AI calls from the dashboard or API"},
    "crm_webhook": {"label": "CRM webhook", "desc": "CRM sends leads, AI calls them, results go back to the CRM"},
    "human_transfer": {"label": "Transfer to a human", "desc": "AI hands the call to the client's team"},
    "email_brochure": {"label": "Brochure by email", "desc": "AI emails the brochure during the call"},
    "whatsapp_brochure": {"label": "Brochure on WhatsApp", "desc": "AI sends the brochure on WhatsApp during the call"},
    "chat_widget": {"label": "Website chat widget", "desc": "AI chat on the client's website"},
    "whatsapp_bot": {"label": "WhatsApp chatbot", "desc": "AI replies to WhatsApp messages"},
    "workflows": {"label": "Workflows", "desc": "Automate what happens after a lead or call: CRM, Google Sheets, email, WhatsApp, Slack"},
    "api_access": {"label": "API key access", "desc": "Use the QwickCall API with an API key"},
    "byoc": {"label": "Own carrier (BYOC)", "desc": "Connect the client's own telephony account"},
}

LIMITS: Dict[str, Dict[str, str]] = {
    "max_agents": {"label": "AI agents", "desc": "Active voice agents"},
    "max_phone_numbers": {"label": "Phone numbers", "desc": "Numbers assigned to the client"},
    "max_concurrent_calls": {"label": "Simultaneous calls", "desc": "Calls running at the same time"},
    "max_knowledge_sources": {"label": "Knowledge sources", "desc": "Uploaded documents and scraped websites"},
    "max_outbound_calls_per_day": {"label": "Outbound calls / day", "desc": "Dashboard, API and CRM calls per day"},
    "included_minutes": {"label": "Included minutes / month", "desc": "Shown to the client; billing uses the wallet"},
}

_ALL_ON = {k: True for k in FEATURES}
PLAN_PRESETS: Dict[str, Dict[str, Any]] = {
    "legacy": {"label": "Legacy (unlimited)", "limits": {k: UNLIMITED for k in LIMITS}, "features": dict(_ALL_ON)},
    "trial": {
        "label": "Trial",
        "limits": {"max_agents": 1, "max_phone_numbers": 1, "max_concurrent_calls": 1, "max_knowledge_sources": 5,
                   "max_outbound_calls_per_day": 10, "included_minutes": 30},
        "features": {**{k: False for k in FEATURES}, "inbound_calls": True, "outbound_calls": True,
                     "email_brochure": True, "human_transfer": True},
    },
    "starter": {
        "label": "Starter",
        "limits": {"max_agents": 1, "max_phone_numbers": 1, "max_concurrent_calls": 2, "max_knowledge_sources": 25,
                   "max_outbound_calls_per_day": 0, "included_minutes": 500},
        "features": {**{k: False for k in FEATURES}, "inbound_calls": True, "email_brochure": True, "human_transfer": True},
    },
    "growth": {
        "label": "Growth",
        "limits": {"max_agents": 3, "max_phone_numbers": 2, "max_concurrent_calls": 5, "max_knowledge_sources": 100,
                   "max_outbound_calls_per_day": 200, "included_minutes": 2000},
        "features": {**{k: False for k in FEATURES}, "inbound_calls": True, "outbound_calls": True, "crm_webhook": True,
                     "human_transfer": True, "email_brochure": True, "whatsapp_brochure": True, "chat_widget": True,
                     "workflows": True},
    },
    "business": {
        "label": "Business",
        "limits": {"max_agents": 10, "max_phone_numbers": 5, "max_concurrent_calls": 15, "max_knowledge_sources": 500,
                   "max_outbound_calls_per_day": 1000, "included_minutes": 6000},
        "features": {**dict(_ALL_ON), "byoc": False},
    },
    "enterprise": {
        "label": "Enterprise",
        "limits": {k: UNLIMITED for k in LIMITS},
        "features": dict(_ALL_ON),
    },
}
ASSIGNABLE_PLANS = ["trial", "starter", "growth", "business", "enterprise", "legacy"]

_CACHE: Dict[str, Any] = {}
_CACHE_TTL = 20.0
_LOCK = threading.Lock()


def ensure_tables():
    from app.db.models import TenantEntitlement, FeatureRequest
    TenantEntitlement.__table__.create(bind=sync_engine, checkfirst=True)
    FeatureRequest.__table__.create(bind=sync_engine, checkfirst=True)


def _json(v: Any) -> Dict[str, Any]:
    if isinstance(v, dict):
        return v
    try:
        return json.loads(v or "{}") or {}
    except Exception:
        return {}


_REFRESHING: set = set()


def get_entitlements(tenant_id: str, use_cache: bool = True) -> Dict[str, Any]:
    now = time.monotonic()
    if use_cache:
        hit = _CACHE.get(tenant_id)
        if hit:
            if now - hit[0] >= _CACHE_TTL and tenant_id not in _REFRESHING:
                # Serve the last known value and refresh in the background: these checks run inside live calls,
                # and a synchronous DB query there would stall every call's audio.
                _REFRESHING.add(tenant_id)

                def _refresh():
                    try:
                        get_entitlements(tenant_id, use_cache=False)
                    finally:
                        _REFRESHING.discard(tenant_id)
                threading.Thread(target=_refresh, daemon=True).start()
            return hit[1]
    row, failed = None, False
    try:
        with read_engine.connect() as conn:
            row = conn.execute(text("SELECT plan, limits, features, notes, updated_by, updated_at FROM tenant_entitlements WHERE tenant_id = :t"),
                               {"t": tenant_id}).fetchone()
    except Exception as e:
        row = None  # table not created yet -> legacy
        failed = not isinstance(e, ProgrammingError)
    if failed:
        # Database blip: keep the plan we already know, and never store the "legacy" default as if it were real
        known = _CACHE.get(tenant_id)
        if known:
            return known[1]
    if row:
        plan = row[0] if row[0] in PLAN_PRESETS else "starter"
        limit_over, feat_over = _json(row[1]), _json(row[2])
    else:
        plan, limit_over, feat_over = "legacy", {}, {}
    preset = PLAN_PRESETS[plan]
    limits = dict(preset["limits"])
    limits.update({k: v for k, v in limit_over.items() if k in LIMITS})
    features = dict(preset["features"])
    features.update({k: bool(v) for k, v in feat_over.items() if k in FEATURES})
    ent = {
        "tenant_id": tenant_id, "plan": plan, "plan_label": preset["label"], "limits": limits, "features": features,
        "overrides": {"limits": limit_over, "features": feat_over},
        "notes": row[3] if row else None, "updated_by": row[4] if row else None,
        "updated_at": row[5].isoformat() + "Z" if row and hasattr(row[5], "isoformat") else (str(row[5]) if row and row[5] else None),
    }
    if not failed:
        _CACHE[tenant_id] = (now, ent)
    return ent


def invalidate(tenant_id: Optional[str] = None):
    if tenant_id:
        _CACHE.pop(tenant_id, None)
    else:
        _CACHE.clear()


def set_entitlements(tenant_id: str, plan: Optional[str], limits: Optional[Dict[str, Any]],
                     features: Optional[Dict[str, Any]], updated_by: str, notes: Optional[str] = None) -> Dict[str, Any]:
    cur = get_entitlements(tenant_id, use_cache=False)
    new_plan = plan if plan in PLAN_PRESETS else cur["plan"]
    lim =dict(cur["overrides"]["limits"]) if limits is None else {}
    for k, v in (limits or {}).items():
        if k in LIMITS:
            lim[k] = None if v is None or v == "" else max(0, int(v))
    feat = dict(cur["overrides"]["features"]) if features is None else {}
    for k, v in (features or {}).items():
        if k in FEATURES:
            feat[k] = bool(v)
    # Store only real overrides (values that differ from the plan preset), so changing plan later behaves predictably
    preset = PLAN_PRESETS[new_plan]
    lim = {k: v for k, v in lim.items() if preset["limits"].get(k, "missing") != v}
    feat = {k: v for k, v in feat.items() if preset["features"].get(k) != v}
    params = {"t": tenant_id, "p": new_plan, "l": json.dumps(lim), "f": json.dumps(feat), "n": notes,
              "u": updated_by, "now": datetime.utcnow()}
    with sync_engine.connect() as conn:
        exists = conn.execute(text("SELECT 1 FROM tenant_entitlements WHERE tenant_id = :t"), {"t": tenant_id}).fetchone()
        if exists:
            conn.execute(text("""UPDATE tenant_entitlements SET plan = :p, limits = :l, features = :f,
                                 notes = COALESCE(:n, notes), updated_by = :u, updated_at = :now WHERE tenant_id = :t"""), params)
        else:
            conn.execute(text("""INSERT INTO tenant_entitlements (tenant_id, plan, limits, features, notes, updated_by, updated_at)
                                 VALUES (:t, :p, :l, :f, :n, :u, :now)"""), params)
        # keep the legacy tenants.plan label in sync for existing dashboards
        conn.execute(text("UPDATE tenants SET plan = :p WHERE tenant_id = :t"), {"p": new_plan, "t": tenant_id})
        conn.commit()
    invalidate(tenant_id)
    return get_entitlements(tenant_id, use_cache=False)


def assign_plan_for_new_tenant(tenant_id: str, plan: str, updated_by: str = "signup"):
    """New clients start on their plan's limits (existing clients stay legacy until the admin assigns a plan)."""
    try:
        ensure_tables()
        set_entitlements(tenant_id, plan if plan in PLAN_PRESETS else "trial", {}, {}, updated_by)
    except Exception as e:  # noqa: BLE001
        print(f"[Entitlements] Could not assign plan to new tenant {tenant_id}: {e}")


# ----------------------------------------------------------------------------------------------- enforcement

CONTACT_LINE = "Contact the QwickCall team to get access."


def _deny(message: str, code: str, key: str):
    # Plain-text detail so every screen (including the compiled dashboard) shows it as-is;
    # the machine-readable code travels in headers.
    raise HTTPException(status_code=403, detail=message,
                        headers={"X-QwickCall-Error": code, "X-QwickCall-Feature": key})


def require_feature(tenant_id: str, feature: str):
    ent = get_entitlements(tenant_id)
    if not ent["features"].get(feature, False):
        label = FEATURES.get(feature, {}).get("label", feature)
        _deny(f"{label} isn't enabled for your account. {CONTACT_LINE}", "feature_not_enabled", feature)


def feature_enabled(tenant_id: str, feature: str) -> bool:
    try:
        return bool(get_entitlements(tenant_id)["features"].get(feature, False))
    except Exception:
        return True  # never break a live call because the entitlement lookup failed


def require_capacity(tenant_id: str, limit_key: str, current: int, adding: int = 1):
    ent = get_entitlements(tenant_id)
    limit = ent["limits"].get(limit_key)
    if limit is not None and current + adding > limit:
        label = LIMITS.get(limit_key, {}).get("label", limit_key)
        _deny(f"You've reached your limit of {limit} {label.lower()}. Contact the QwickCall team to increase it.",
              "limit_reached", limit_key)


def usage(tenant_id: str) -> Dict[str, Any]:
    out: Dict[str, Any] = {"max_concurrent_calls": active_calls(tenant_id)}
    queries = {
        "max_agents": "SELECT COUNT(*) FROM agents WHERE tenant_id = :t AND is_active = true",
        "max_phone_numbers": "SELECT COUNT(*) FROM tenant_phone_numbers WHERE tenant_id = :t AND is_active = true",
        "max_knowledge_sources": "SELECT COUNT(DISTINCT source_doc) FROM knowledge_chunks WHERE tenant_id = :t",
        "max_outbound_calls_per_day": "SELECT COUNT(*) FROM calls WHERE tenant_id = :t AND call_id LIKE 'sip_out_%' AND start_time >= :day",
        "included_minutes": "SELECT COALESCE(SUM(duration), 0) / 60.0 FROM calls WHERE tenant_id = :t AND start_time >= :month",
    }
    now = datetime.utcnow()
    params = {"t": tenant_id, "day": now - timedelta(hours=24), "month": now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)}
    def _num(key, v):
        return round(float(v or 0), 1) if key == "included_minutes" else int(v or 0)

    try:
        with read_engine.connect() as conn:
            # One round trip for all the counters (they used to be five)
            row = conn.execute(text("SELECT " + ", ".join(f"({q})" for q in queries.values())), params).fetchone()
        out.update({key: _num(key, v) for key, v in zip(queries, row)})
    except Exception:
        # One bad counter must not hide the rest
        for key, q in queries.items():
            try:
                with read_engine.connect() as conn:
                    out[key] = _num(key, conn.execute(text(q), params).scalar())
            except Exception:
                out[key] = None
    return out


def count(tenant_id: str, limit_key: str) -> int:
    return int(usage(tenant_id).get(limit_key) or 0)


# ----------------------------------------------------------------------------------------------- live calls

_ACTIVE: Dict[str, set] = {}
_ACTIVE_LOCK = threading.Lock()


def call_started(tenant_id: str, call_id: str) -> bool:
    """Registers a live call. Returns False if the client is already at its simultaneous-call limit."""
    try:
        limit = get_entitlements(tenant_id)["limits"].get("max_concurrent_calls")
    except Exception:
        limit = None
    with _ACTIVE_LOCK:
        calls = _ACTIVE.setdefault(tenant_id, set())
        if call_id in calls:
            return True
        if limit is not None and len(calls) >= limit:
            return False
        calls.add(call_id)
        return True


def call_ended(tenant_id: str, call_id: str):
    with _ACTIVE_LOCK:
        _ACTIVE.get(tenant_id, set()).discard(call_id)


def active_calls(tenant_id: str) -> int:
    with _ACTIVE_LOCK:
        return len(_ACTIVE.get(tenant_id, set()))


# ----------------------------------------------------------------------------------------------- requests

def create_request(tenant_id: str, feature: str, note: Optional[str], requested_value: Optional[str]) -> Dict[str, Any]:
    if feature not in FEATURES and feature not in LIMITS:
        raise HTTPException(status_code=400, detail="Unknown feature or limit.")
    with sync_engine.connect() as conn:
        dup = conn.execute(text("SELECT request_id FROM feature_requests WHERE tenant_id = :t AND feature = :f AND status = 'pending'"),
                           {"t": tenant_id, "f": feature}).fetchone()
        if dup:
            return {"request_id": dup[0], "status": "pending", "duplicate": True}
        rid = f"fr_{uuid.uuid4().hex[:12]}"
        conn.execute(text("""INSERT INTO feature_requests (request_id, tenant_id, feature, requested_value, note, status, created_at)
                             VALUES (:r, :t, :f, :v, :n, 'pending', :now)"""),
                     {"r": rid, "t": tenant_id, "f": feature, "v": (requested_value or "")[:64] or None,
                      "n": (note or "")[:1000] or None, "now": datetime.utcnow()})
        conn.commit()
    return {"request_id": rid, "status": "pending", "duplicate": False}


def list_requests(tenant_id: Optional[str] = None, status: Optional[str] = None) -> List[Dict[str, Any]]:
    where, params = [], {}
    if tenant_id:
        where.append("r.tenant_id = :t"); params["t"] = tenant_id
    if status:
        where.append("r.status = :s"); params["s"] = status
    sql = f"""SELECT r.request_id, r.tenant_id, t.business_name, r.feature, r.requested_value, r.note, r.status,
                     r.decided_by, r.decided_at, r.created_at
              FROM feature_requests r LEFT JOIN tenants t ON t.tenant_id = r.tenant_id
              {"WHERE " + " AND ".join(where) if where else ""} ORDER BY r.created_at DESC LIMIT 200"""
    with sync_engine.connect() as conn:
        rows = conn.execute(text(sql), params).fetchall()
    keys = ["request_id", "tenant_id", "business_name", "feature", "requested_value", "note", "status", "decided_by", "decided_at", "created_at"]
    out = []
    for r in rows:
        d = dict(zip(keys, r))
        d["label"] = (FEATURES.get(d["feature"]) or LIMITS.get(d["feature"]) or {}).get("label", d["feature"])
        for k in ("decided_at", "created_at"):
            d[k] = d[k].isoformat() + "Z" if hasattr(d[k], "isoformat") else d[k]
        out.append(d)
    return out


def decide_request(request_id: str, approve: bool, admin: str, value: Optional[str] = None) -> Dict[str, Any]:
    with sync_engine.connect() as conn:
        row = conn.execute(text("SELECT tenant_id, feature, requested_value, status FROM feature_requests WHERE request_id = :r"),
                           {"r": request_id}).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Request not found.")
    if row[3] != "pending":
        raise HTTPException(status_code=409, detail=f"Request already {row[3]}.")
    tenant_id, feature, requested = row[0], row[1], row[2]
    if approve:
        if feature in FEATURES:
            set_entitlements(tenant_id, None, None, {**get_entitlements(tenant_id, False)["overrides"]["features"], feature: True}, admin)
        else:
            new_val = value if value not in (None, "") else requested
            if new_val in (None, ""):
                raise HTTPException(status_code=400, detail="Give the new limit value to approve this request.")
            set_entitlements(tenant_id, None, {**get_entitlements(tenant_id, False)["overrides"]["limits"], feature: int(new_val)}, None, admin)
    with sync_engine.connect() as conn:
        conn.execute(text("UPDATE feature_requests SET status = :s, decided_by = :a, decided_at = :now WHERE request_id = :r"),
                     {"s": "approved" if approve else "rejected", "a": admin, "now": datetime.utcnow(), "r": request_id})
        conn.commit()
    return {"request_id": request_id, "status": "approved" if approve else "rejected"}


def set_feature_for_clients(feature: str, tenant_ids: List[str], value: Optional[bool], admin: str) -> int:
    """value True/False = custom on/off for these clients; None = back to their plan default."""
    if feature not in FEATURES:
        raise HTTPException(status_code=400, detail="Unknown feature.")
    changed = 0
    for tid in tenant_ids:
        cur = get_entitlements(tid, use_cache=False)
        feats = dict(cur["overrides"]["features"])
        if value is None:
            feats.pop(feature, None)
        else:
            feats[feature] = bool(value)
        set_entitlements(tid, None, None, feats, admin)
        changed += 1
    return changed


def catalog() -> Dict[str, Any]:
    return {
        "features": FEATURES, "limits": LIMITS,
        "plans": {k: {"label": v["label"], "limits": v["limits"], "features": v["features"]} for k, v in PLAN_PRESETS.items()},
        "assignable_plans": ASSIGNABLE_PLANS,
    }
