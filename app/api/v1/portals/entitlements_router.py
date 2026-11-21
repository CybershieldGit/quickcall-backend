"""
Features & limits per client.

Admin (SuperAdmin JWT):
  GET  /api/v1/admin/entitlements/catalog                  plans, features, limits
  GET  /api/v1/admin/entitlements                          every client with plan + usage summary
  GET  /api/v1/admin/entitlements/{tenant_id}              effective entitlements + usage
  PUT  /api/v1/admin/entitlements/{tenant_id}              set plan / limit overrides / feature switches
  GET  /api/v1/admin/feature-requests?status=pending
  POST /api/v1/admin/feature-requests/{request_id}/approve | /reject

Client (tenant JWT / API key):
  GET  /api/v1/tenant/entitlements                         what my plan includes + current usage
  POST /api/v1/tenant/feature-requests                     ask the admin for a feature or a higher limit
  GET  /api/v1/tenant/feature-requests
"""
import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import text

from app.core.auth import get_current_admin, get_current_tenant_auth, resolve_tenant_scope
from app.db.session import sync_engine
from app.services.tenant import entitlements as ent

admin_router = APIRouter(prefix="/api/v1/admin", tags=["Admin: Client Features & Limits"])
tenant_router = APIRouter(prefix="/api/v1/tenant", tags=["Client: Plan & Features"])


def _admin_name(admin: Dict[str, Any]) -> str:
    return str(admin.get("email") or admin.get("sub") or "admin")[:255]


def _tenant_exists(tid: str) -> bool:
    with sync_engine.connect() as conn:
        return conn.execute(text("SELECT 1 FROM tenants WHERE tenant_id = :t"), {"t": tid}).fetchone() is not None


@admin_router.get("/entitlements/catalog")
async def admin_catalog(admin: Dict[str, Any] = Depends(get_current_admin)):
    return ent.catalog()


@admin_router.get("/entitlements")
async def admin_list_clients(admin: Dict[str, Any] = Depends(get_current_admin)):
    def _list():
        with sync_engine.connect() as conn:
            rows = conn.execute(text("""
                SELECT t.tenant_id, t.business_name, t.email, t.status, t.reseller_id,
                       (SELECT COUNT(*) FROM feature_requests r WHERE r.tenant_id = t.tenant_id AND r.status = 'pending')
                FROM tenants t ORDER BY t.business_name
            """)).fetchall()
        out = []
        for r in rows:
            e = ent.get_entitlements(r[0])
            out.append({"tenant_id": r[0], "business_name": r[1], "email": r[2], "status": r[3], "reseller_id": r[4],
                        "pending_requests": int(r[5] or 0), "plan": e["plan"], "plan_label": e["plan_label"],
                        "features_on": sum(1 for v in e["features"].values() if v), "features_total": len(e["features"])})
        return out
    return {"clients": await asyncio.to_thread(_list)}


@admin_router.get("/entitlements/feature/{feature}")
async def admin_feature_view(feature: str, admin: Dict[str, Any] = Depends(get_current_admin)):
    """Every client with this feature's state: who has it, and whether that comes from their plan or a custom switch."""
    if feature not in ent.FEATURES:
        raise HTTPException(status_code=404, detail="Unknown feature.")
    def _list():
        with sync_engine.connect() as conn:
            rows = conn.execute(text("SELECT tenant_id, business_name, status FROM tenants ORDER BY business_name")).fetchall()
        out = []
        for tid, name, status in rows:
            e = ent.get_entitlements(tid)
            custom = feature in e["overrides"]["features"]
            out.append({"tenant_id": tid, "business_name": name, "status": status, "plan_label": e["plan_label"],
                        "enabled": bool(e["features"].get(feature)), "source": "custom" if custom else "plan"})
        return out
    return {"feature": feature, **ent.FEATURES[feature], "clients": await asyncio.to_thread(_list)}


class FeatureBulk(BaseModel):
    tenant_ids: list
    value: Optional[bool] = None   # true = give access, false = remove, null = back to plan default


@admin_router.post("/entitlements/feature/{feature}")
async def admin_feature_bulk(feature: str, req: FeatureBulk, admin: Dict[str, Any] = Depends(get_current_admin)):
    ids = [str(t) for t in req.tenant_ids][:500]
    await asyncio.to_thread(ent.ensure_tables)
    n = await asyncio.to_thread(ent.set_feature_for_clients, feature, ids, req.value, _admin_name(admin))
    return {"feature": feature, "updated": n}


@admin_router.get("/entitlements/{tenant_id}")
async def admin_get_client(tenant_id: str, admin: Dict[str, Any] = Depends(get_current_admin)):
    if not await asyncio.to_thread(_tenant_exists, tenant_id):
        raise HTTPException(status_code=404, detail="Client not found.")
    e = await asyncio.to_thread(ent.get_entitlements, tenant_id, False)
    u = await asyncio.to_thread(ent.usage, tenant_id)
    return {**e, "usage": u}


class EntitlementUpdate(BaseModel):
    plan: Optional[str] = None
    limits: Optional[Dict[str, Optional[int]]] = None      # null = unlimited
    features: Optional[Dict[str, bool]] = None
    notes: Optional[str] = None


@admin_router.put("/entitlements/{tenant_id}")
async def admin_update_client(tenant_id: str, req: EntitlementUpdate, admin: Dict[str, Any] = Depends(get_current_admin)):
    if req.plan is not None and req.plan not in ent.PLAN_PRESETS:
        raise HTTPException(status_code=400, detail=f"Unknown plan. Use one of: {', '.join(ent.ASSIGNABLE_PLANS)}")
    if not await asyncio.to_thread(_tenant_exists, tenant_id):
        raise HTTPException(status_code=404, detail="Client not found.")
    await asyncio.to_thread(ent.ensure_tables)
    e = await asyncio.to_thread(ent.set_entitlements, tenant_id, req.plan, req.limits, req.features, _admin_name(admin), req.notes)
    u = await asyncio.to_thread(ent.usage, tenant_id)
    return {**e, "usage": u}


@admin_router.get("/feature-requests")
async def admin_requests(status: Optional[str] = Query("pending"), admin: Dict[str, Any] = Depends(get_current_admin)):
    return {"requests": await asyncio.to_thread(ent.list_requests, None, status or None)}


class Decision(BaseModel):
    value: Optional[str] = None   # for limit requests: the new limit to grant


@admin_router.post("/feature-requests/{request_id}/approve")
async def admin_approve(request_id: str, req: Decision = Decision(), admin: Dict[str, Any] = Depends(get_current_admin)):
    return await asyncio.to_thread(ent.decide_request, request_id, True, _admin_name(admin), req.value)


@admin_router.post("/feature-requests/{request_id}/reject")
async def admin_reject(request_id: str, admin: Dict[str, Any] = Depends(get_current_admin)):
    return await asyncio.to_thread(ent.decide_request, request_id, False, _admin_name(admin))


# ----------------------------------------------------------------------------------------------- client side

@tenant_router.get("/entitlements")
async def my_entitlements(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = resolve_tenant_scope(auth, tenant_id)
    e = await asyncio.to_thread(ent.get_entitlements, tid)
    u = await asyncio.to_thread(ent.usage, tid)
    return {"tenant_id": tid, "plan": e["plan"], "plan_label": e["plan_label"], "limits": e["limits"],
            "features": e["features"], "usage": u, "catalog": {"features": ent.FEATURES, "limits": ent.LIMITS}}


class FeatureRequestIn(BaseModel):
    tenant_id: Optional[str] = None
    feature: str
    requested_value: Optional[str] = None
    note: Optional[str] = None


@tenant_router.post("/feature-requests")
async def request_feature(req: FeatureRequestIn, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    tid = resolve_tenant_scope(auth, req.tenant_id)
    await asyncio.to_thread(ent.ensure_tables)
    return await asyncio.to_thread(ent.create_request, tid, req.feature, req.note, req.requested_value)


@tenant_router.get("/feature-requests")
async def my_requests(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = resolve_tenant_scope(auth, tenant_id)
    return {"requests": await asyncio.to_thread(ent.list_requests, tid, None)}
