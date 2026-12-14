"""
CRM integration API.

Client CRM -> QwickCall
  POST /api/v1/crm/webhook/{tenant_id}?token=<crm secret>     (or header X-QwickCall-Token)
       Body: any JSON (or form) lead payload, or a list of them. Returns 202 with request ids; calls are queued.
  GET  /api/v1/crm/requests/{request_id}                       status + result of one call request
  DELETE /api/v1/crm/requests/{request_id}                     cancel a queued call

QwickCall -> client CRM (after each call)
  POST <callback_url>  signed with X-QwickCall-Signature: sha256=HMAC(secret, "<timestamp>.<body>")

Setup (tenant dashboard / API key)
  GET  /api/v1/crm/settings            PUT /api/v1/crm/settings
  POST /api/v1/crm/settings/rotate-secret   -> secret + ready-to-paste webhook URL (shown once)
  POST /api/v1/crm/preview             -> what would be extracted from a sample CRM payload (no call placed)
  POST /api/v1/crm/settings/test-callback
"""
import asyncio
import re
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import settings
from app.core.auth import get_current_tenant_auth, get_optional_tenant_auth, resolve_tenant_scope, verify_tenant_access
from app.core.rate_limit import enforce_rate_limit
from app.services.integrations import crm, connectors
from app.services.tenant import entitlements as ent

router = APIRouter(prefix="/api/v1/crm", tags=["CRM Integration"])
MAX_LEADS_PER_REQUEST = 50


def _mask(phone: str) -> str:
    return phone[:-6] + "XXXX" + phone[-2:] if phone and len(phone) > 8 else phone


async def _read_payload(request: Request) -> Any:
    ctype = (request.headers.get("content-type") or "").lower()
    if "application/x-www-form-urlencoded" in ctype or "multipart/form-data" in ctype:
        form = await request.form()
        return {k: v for k, v in form.items() if isinstance(v, str)}
    body = await request.body()
    if len(body) > 256 * 1024:
        raise HTTPException(status_code=413, detail="Payload too large (max 256 KB).")
    try:
        return await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Body must be JSON or form-encoded.")


def _leads_from_payload(payload: Any) -> List[Any]:
    """Some CRMs batch events in a list or under data/leads/records/events."""
    if isinstance(payload, list):
        return payload[:MAX_LEADS_PER_REQUEST]
    if isinstance(payload, dict):
        for key in ("leads", "records", "events", "contacts"):
            if isinstance(payload.get(key), list) and payload[key] and isinstance(payload[key][0], dict):
                return payload[key][:MAX_LEADS_PER_REQUEST]
    return [payload]


@router.post("/webhook/{tenant_id}", status_code=202)
async def crm_webhook(
    tenant_id: str,
    request: Request,
    token: Optional[str] = Query(None, description="CRM webhook secret (or send X-QwickCall-Token header)"),
    agent_id: Optional[str] = Query(None),
    delay_minutes: int = Query(0, ge=0, le=7 * 24 * 60),
    crm_key: Optional[str] = Query(None, alias="crm", description="Which CRM sends this (zoho, leadsquared, ...): picks its field preset"),
    x_qwickcall_token: Optional[str] = Header(None, alias="X-QwickCall-Token"),
    auth: Optional[Dict[str, Any]] = Depends(get_optional_tenant_auth),
):
    """Receives a lead from any CRM and queues an AI call to it. Responds immediately; the call is placed by the queue."""
    tid = tenant_id.strip()
    # A logged-in caller must have rights to THIS tenant (resellers: only their own clients); otherwise the
    # tenant's webhook secret is required. Previously any reseller credential passed for any tenant.
    authed = bool(auth) and await asyncio.to_thread(verify_tenant_access, tid, auth)
    if not authed and not await asyncio.to_thread(crm.verify_webhook_token, tid, token or x_qwickcall_token):
        raise HTTPException(status_code=401, detail="Invalid or missing CRM webhook token.")
    enforce_rate_limit(f"crm_webhook:{tid}", limit=120, window_seconds=60)

    await asyncio.to_thread(ent.require_feature, tid, "crm_webhook")
    cfg = await asyncio.to_thread(crm.get_crm_settings, tid)
    if not cfg.get("enabled", True):
        raise HTTPException(status_code=403, detail="CRM integration is disabled for this account.")

    payload = await _read_payload(request)
    source = crm_key if crm_key in connectors.CATALOG_BY_KEY else None
    results = []
    for item in _leads_from_payload(payload):
        item = await asyncio.to_thread(connectors.enrich, tid, source, item, cfg)
        lead = crm.extract_lead(item, connectors.mapping_for(source, item, cfg.get("field_mapping") or {}))
        if source:
            lead["source_crm"] = source
        if not lead.get("phone"):
            results.append({"status": "rejected", "error": "No valid phone number found in the lead payload. "
                            "Set field_mapping.phone in CRM settings if your CRM uses an unusual field."})
            continue
        res = await asyncio.to_thread(crm.enqueue_lead, tid, lead, cfg, agent_id, delay_minutes)
        results.append({
            "request_id": res["request_id"],
            "status": "duplicate" if res["duplicate"] else res["status"],
            "phone": _mask(lead["phone"]),
            "name": lead.get("name"),
            "external_id": lead.get("external_id"),
            "scheduled_for": crm._iso(res.get("scheduled_for")),
        })
    accepted = [r for r in results if r["status"] != "rejected"]
    code = 202 if accepted else 422
    return JSONResponse(status_code=code, content={"accepted": len(accepted), "results": results})


@router.get("/requests")
async def crm_list_requests(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None),
                            limit: int = Query(25, ge=1, le=100)):
    tid = resolve_tenant_scope(auth, tenant_id)
    return {"requests": await asyncio.to_thread(crm.list_requests, tid, limit)}


@router.get("/requests/{request_id}")
async def crm_request_status(request_id: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth),
                             tenant_id: Optional[str] = Query(None)):
    tid = resolve_tenant_scope(auth, tenant_id)
    req = await asyncio.to_thread(crm.get_request, request_id, tid)
    if not req:
        raise HTTPException(status_code=404, detail="Request not found.")
    return req


@router.delete("/requests/{request_id}")
async def crm_cancel_request(request_id: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth),
                             tenant_id: Optional[str] = Query(None)):
    tid = resolve_tenant_scope(auth, tenant_id)
    if not await asyncio.to_thread(crm.cancel_request, request_id, tid):
        raise HTTPException(status_code=409, detail="Only queued calls can be cancelled.")
    return {"request_id": request_id, "status": "cancelled"}


class CrmSettingsUpdate(BaseModel):
    tenant_id: Optional[str] = None
    enabled: Optional[bool] = None
    callback_url: Optional[str] = None
    field_mapping: Optional[Dict[str, str]] = None
    call_window_start: Optional[str] = None
    call_window_end: Optional[str] = None
    timezone_offset_minutes: Optional[int] = None
    max_attempts: Optional[int] = None
    retry_minutes: Optional[int] = None
    max_concurrent_calls: Optional[int] = None
    agent_id: Optional[str] = None


# ----------------------------------------------------------------------------------------------- CRM connectors

@router.get("/connectors")
async def list_connectors(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    """Supported CRMs with their setup steps, and which ones this client has connected."""
    tid = resolve_tenant_scope(auth, tenant_id)
    cfg = await asyncio.to_thread(crm.get_crm_settings, tid)
    catalog = [{k: v for k, v in c.items() if k != "presets"} for c in connectors.CATALOG]
    return {"connectors": catalog, "state": connectors.public_state(cfg), "webhook_url": _webhook_url(tid)}


class ConnectRequest(BaseModel):
    tenant_id: Optional[str] = None
    credentials: Dict[str, Any] = {}


class ConnectorUpdate(BaseModel):
    tenant_id: Optional[str] = None
    push_results: Optional[bool] = None


async def _connector_scope(auth: Dict[str, Any], tenant_id: Optional[str], key: str) -> str:
    tid = resolve_tenant_scope(auth, tenant_id)
    if not auth.get("is_admin"):
        await asyncio.to_thread(ent.require_feature, tid, "crm_webhook")
    if key not in connectors.CATALOG_BY_KEY:
        raise HTTPException(status_code=404, detail="Unknown CRM.")
    enforce_rate_limit(f"crm_connect:{tid}", limit=30, window_seconds=600)
    return tid


@router.post("/connectors/{key}/connect")
async def connect_crm(key: str, req: ConnectRequest, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    """Saves the CRM credentials after checking them against the CRM. Secrets are stored encrypted and never returned."""
    tid = await _connector_scope(auth, req.tenant_id, key)
    try:
        res = await asyncio.to_thread(connectors.connect, tid, key, req.credentials)
    except connectors.ConnectorError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "connected", **res}


@router.post("/connectors/{key}/test")
async def test_crm(key: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = await _connector_scope(auth, tenant_id, key)
    try:
        account = await asyncio.to_thread(connectors.retest, tid, key)
    except connectors.ConnectorError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"status": "ok", "account": account}


@router.patch("/connectors/{key}")
async def update_crm(key: str, req: ConnectorUpdate, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    tid = await _connector_scope(auth, req.tenant_id, key)
    await asyncio.to_thread(connectors.update, tid, key, req.push_results)
    return {"status": "saved"}


@router.delete("/connectors/{key}")
async def disconnect_crm(key: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = await _connector_scope(auth, tenant_id, key)
    await asyncio.to_thread(connectors.update, tid, key, None, True)
    return {"status": "disconnected"}


def _webhook_url(tid: str, secret: Optional[str] = None) -> str:
    base = settings.BASE_URL.rstrip("/")
    return f"{base}/api/v1/crm/webhook/{tid}" + (f"?token={secret}" if secret else "")


@router.get("/settings")
async def get_settings(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = resolve_tenant_scope(auth, tenant_id)
    cfg = await asyncio.to_thread(crm.get_crm_settings, tid)
    return {**crm.public_settings(cfg), "webhook_url": _webhook_url(tid), "tenant_id": tid}


@router.put("/settings")
async def update_settings(req: CrmSettingsUpdate, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    tid = resolve_tenant_scope(auth, req.tenant_id)
    if not auth.get("is_admin"):
        await asyncio.to_thread(ent.require_feature, tid, "crm_webhook")
    updates = {k: v for k, v in req.dict().items() if v is not None and k != "tenant_id"}
    hm = re.compile(r"^(?:[01]\d|2[0-3]):[0-5]\d$")
    for k in ("call_window_start", "call_window_end"):
        if k in updates and not hm.match(updates[k]):
            raise HTTPException(status_code=400, detail=f"{k} must be HH:MM (24h).")
    if "max_attempts" in updates and not 1 <= updates["max_attempts"] <= 5:
        raise HTTPException(status_code=400, detail="max_attempts must be 1-5.")
    if "retry_minutes" in updates and not 5 <= updates["retry_minutes"] <= 24 * 60:
        raise HTTPException(status_code=400, detail="retry_minutes must be 5-1440.")
    if "max_concurrent_calls" in updates and not 1 <= updates["max_concurrent_calls"] <= 20:
        raise HTTPException(status_code=400, detail="max_concurrent_calls must be 1-20.")
    if updates.get("callback_url"):
        ok, why = await asyncio.to_thread(crm.is_safe_callback_url, updates["callback_url"].strip())
        if not ok:
            raise HTTPException(status_code=400, detail=why)
        updates["callback_url"] = updates["callback_url"].strip()
    if "field_mapping" in updates:
        updates["field_mapping"] = {str(k)[:60]: str(v)[:200] for k, v in list(updates["field_mapping"].items())[:30]}
    try:
        cfg = await asyncio.to_thread(crm.save_crm_settings, tid, updates)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {**crm.public_settings(cfg), "webhook_url": _webhook_url(tid), "tenant_id": tid}


@router.post("/settings/rotate-secret")
async def rotate_secret(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    """Creates a new CRM secret. Shown once: paste the webhook URL into the CRM and keep the secret to verify callbacks."""
    tid = resolve_tenant_scope(auth, tenant_id)
    if not auth.get("is_admin"):
        await asyncio.to_thread(ent.require_feature, tid, "crm_webhook")
    try:
        secret = await asyncio.to_thread(crm.rotate_secret, tid)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"secret": secret, "webhook_url": _webhook_url(tid, secret),
            "note": "Store this secret now; it will not be shown again. The old secret stops working immediately."}


class PreviewRequest(BaseModel):
    tenant_id: Optional[str] = None
    payload: Any
    field_mapping: Optional[Dict[str, str]] = None
    crm: Optional[str] = None


@router.post("/preview")
async def preview_extraction(req: PreviewRequest, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    """Shows what QwickCall would read from a sample CRM payload, and the opener the agent would use. No call is placed."""
    tid = resolve_tenant_scope(auth, req.tenant_id)
    cfg = await asyncio.to_thread(crm.get_crm_settings, tid)
    mapping = req.field_mapping if req.field_mapping is not None else (cfg.get("field_mapping") or {})
    leads = [crm.extract_lead(item, connectors.mapping_for(req.crm, item, mapping)) for item in _leads_from_payload(req.payload)]
    from app.services.tenant.tenant_service import load_tenant_config
    from app.services.voice_agent.agent import get_outbound_greeting
    tcfg = await asyncio.to_thread(load_tenant_config, tid)
    return {"leads": [{**l, "callable": bool(l.get("phone")), "opening_line": get_outbound_greeting(tid, tcfg, l)} for l in leads]}


@router.post("/settings/test-callback")
async def test_callback(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = resolve_tenant_scope(auth, tenant_id)
    sample = {"event": "test", "request_id": "crm_test", "external_id": "TEST-1", "phone": "+919999900000",
              "lead_name": "Test Lead", "status": "completed",
              "result": {"summary": "This is a test callback from QwickCall.", "lead_temperature": "warm"}}
    status = await asyncio.to_thread(crm.deliver_callback, tid, sample)
    return {"delivery": status}
