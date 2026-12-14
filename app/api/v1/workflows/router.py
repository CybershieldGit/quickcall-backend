"""
Client workflows API (builder page: /portal/workflows).

Tenant endpoints need a tenant/reseller/admin login (and the "workflows" plan feature for tenants).
The lead webhook  POST /api/v1/workflows/hook/{workflow_id}?token=...  is public but authenticated by the
workflow's own secret, like the CRM webhook.
"""
import asyncio
from typing import Any, Dict, Optional

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from app.config import settings
from app.core.auth import get_current_tenant_auth, resolve_tenant_scope
from app.core.rate_limit import enforce_rate_limit
from app.services.tenant import entitlements as ent
from app.services.workflows import catalog
from app.services.workflows import engine
from app.services.workflows.actions import service_account_email

router = APIRouter(prefix="/api/v1/workflows", tags=["Workflows"])
MAX_BODY_BYTES = 64 * 1024


async def _scope(auth: Dict[str, Any], tenant_id: Optional[str]) -> str:
    tid = resolve_tenant_scope(auth, tenant_id)
    if not auth.get("is_admin"):
        await asyncio.to_thread(ent.require_feature, tid, "workflows")
    return tid


def _hook_url(workflow_id: str, secret: Optional[str] = None) -> str:
    base = settings.BASE_URL.rstrip("/")
    return f"{base}/api/v1/workflows/hook/{workflow_id}" + (f"?token={secret}" if secret else "")


class WorkflowBody(BaseModel):
    tenant_id: Optional[str] = None
    name: Optional[str] = None
    graph: Optional[Dict[str, Any]] = None
    enabled: Optional[bool] = None
    template: Optional[str] = None


class TestRunBody(BaseModel):
    tenant_id: Optional[str] = None
    lead: Dict[str, Any] = {}


@router.get("/catalog")
async def get_catalog(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = resolve_tenant_scope(auth, tenant_id)
    from app.db.session import sync_engine
    from sqlalchemy import text
    def _agents():
        with sync_engine.connect() as conn:
            return [{"agent_id": r[0], "name": r[1], "role": r[2]} for r in conn.execute(text(
                "SELECT agent_id, name, role_title FROM agents WHERE tenant_id = :t AND is_active = true ORDER BY is_default DESC, name"
            ), {"t": tid}).fetchall()]
    try:
        agents = await asyncio.to_thread(_agents)
    except Exception:  # noqa: BLE001
        agents = []
    enabled = auth.get("is_admin") or await asyncio.to_thread(ent.feature_enabled, tid, "workflows")
    return {**catalog.public_catalog(), "templates": catalog.templates(), "agents": agents, "tenant_id": tid,
            "feature_enabled": bool(enabled), "google_service_account": service_account_email(),
            "email_provider": (settings.EMAIL_PROVIDER or "mock").lower(),
            "whatsapp_provider": (settings.WHATSAPP_PROVIDER or "mock").lower()}


@router.get("")
async def list_workflows(auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = await _scope(auth, tenant_id)
    return {"workflows": await asyncio.to_thread(engine.list_workflows, tid)}


@router.post("")
async def create_workflow(body: WorkflowBody, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    tid = await _scope(auth, body.tenant_id)
    graph, name = body.graph, body.name
    if body.template:
        tpl = next((t for t in catalog.templates() if t["key"] == body.template), None)
        if not tpl:
            raise HTTPException(status_code=404, detail="Template not found.")
        graph, name = tpl["graph"], name or tpl["name"]
    if graph is None:
        graph = {"nodes": [{"id": "n1", "type": "trigger.lead_webhook", "config": {}, "position": {"x": 300, "y": 40}}], "edges": []}
    try:
        wf = await asyncio.to_thread(engine.create_workflow, tid, name or "Untitled workflow", graph)
    except engine.GraphError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return wf


@router.get("/runs/{run_id}")
async def get_run(run_id: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = await _scope(auth, tenant_id)
    run = await asyncio.to_thread(engine.get_run, tid, run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found.")
    return run


@router.post("/runs/{run_id}/cancel")
async def cancel_run(run_id: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    """Stops / cancels an active or waiting workflow run immediately."""
    tid = await _scope(auth, tenant_id)
    res = await asyncio.to_thread(engine.cancel_run, tid, run_id)
    if not res:
        raise HTTPException(status_code=404, detail="Run not found.")
    return res


@router.get("/{workflow_id}")
async def get_workflow(workflow_id: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = await _scope(auth, tenant_id)
    wf = await asyncio.to_thread(engine.get_workflow, tid, workflow_id)
    if not wf:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    wf["webhook_url"] = _hook_url(workflow_id) if wf["trigger_type"] == "trigger.lead_webhook" else None
    wf["problems"] = engine.readiness_problems(wf["graph"])
    return wf


@router.put("/{workflow_id}")
async def update_workflow(workflow_id: str, body: WorkflowBody, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    tid = await _scope(auth, body.tenant_id)
    try:
        wf = await asyncio.to_thread(engine.update_workflow, tid, workflow_id, body.name, body.graph, body.enabled)
    except KeyError:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    except engine.GraphError as e:
        raise HTTPException(status_code=400, detail=str(e))
    wf["webhook_url"] = _hook_url(workflow_id) if wf["trigger_type"] == "trigger.lead_webhook" else None
    wf["problems"] = engine.readiness_problems(wf["graph"])
    return wf


@router.delete("/{workflow_id}")
async def delete_workflow(workflow_id: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None)):
    tid = await _scope(auth, tenant_id)
    if not await asyncio.to_thread(engine.delete_workflow, tid, workflow_id):
        raise HTTPException(status_code=404, detail="Workflow not found.")
    return {"deleted": workflow_id}


@router.post("/{workflow_id}/webhook-secret")
async def reveal_webhook(workflow_id: str, rotate: bool = Query(False), auth: Dict[str, Any] = Depends(get_current_tenant_auth),
                         tenant_id: Optional[str] = Query(None)):
    """Returns the full lead webhook URL (with its secret). rotate=true issues a new secret and invalidates the old URL."""
    tid = await _scope(auth, tenant_id)
    secret = await asyncio.to_thread(engine.webhook_secret, tid, workflow_id, rotate)
    if not secret:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    return {"webhook_url": _hook_url(workflow_id, secret), "header_name": "X-QwickCall-Token"}


@router.post("/{workflow_id}/test")
async def test_run(workflow_id: str, body: TestRunBody, auth: Dict[str, Any] = Depends(get_current_tenant_auth)):
    """Runs the saved workflow once with a sample lead. Every step really runs (calls, emails, CRM updates)."""
    tid = await _scope(auth, body.tenant_id)
    enforce_rate_limit(f"workflow_test:{tid}", limit=20, window_seconds=3600)
    wf = await asyncio.to_thread(engine.get_workflow, tid, workflow_id)
    if not wf:
        raise HTTPException(status_code=404, detail="Workflow not found.")
    row = await asyncio.to_thread(engine._load, tid, workflow_id)
    wf["_graph"] = engine._j(row[4], {})
    lead = engine.lead_from_payload(body.lead or {}, source="test")
    call = None
    if wf["trigger_type"] == "trigger.call_ended":
        call = engine.call_from_result("completed", {
            "summary": "Test call: the caller asked about the programs and wants a callback this evening.",
            "primary_concern": "Course details", "caller_sentiment": "Interested", "action_required": "Call back this evening",
            "lead_temperature": "hot", "duration_seconds": 95})
    run_id = await asyncio.to_thread(engine.start_run, wf, tid, lead, call, True)
    return {"run_id": run_id}


@router.get("/{workflow_id}/runs")
async def list_runs(workflow_id: str, auth: Dict[str, Any] = Depends(get_current_tenant_auth), tenant_id: Optional[str] = Query(None),
                    limit: int = Query(30, ge=1, le=100)):
    tid = await _scope(auth, tenant_id)
    return {"runs": await asyncio.to_thread(engine.list_runs, tid, workflow_id, limit)}


# ----------------------------------------------------------------------------------------------- public lead webhook

@router.post("/hook/{workflow_id}", status_code=202)
async def lead_hook(workflow_id: str, request: Request, token: Optional[str] = Query(None),
                    x_qwickcall_token: Optional[str] = Header(None, alias="X-QwickCall-Token")):
    """Your form / CRM posts a lead here (JSON or form fields). Starts one run per lead."""
    wf = await asyncio.to_thread(engine.workflow_for_hook, workflow_id, token or x_qwickcall_token)
    if not wf:
        raise HTTPException(status_code=401, detail="Invalid workflow URL or token.")
    tid = wf["tenant_id"]
    enforce_rate_limit(f"workflow_hook:{workflow_id}", limit=60, window_seconds=60)
    if not wf["enabled"]:
        raise HTTPException(status_code=409, detail="This workflow is switched off.")
    if wf["trigger_type"] != "trigger.lead_webhook":
        raise HTTPException(status_code=409, detail="This workflow isn't started by a lead webhook.")
    if not await asyncio.to_thread(ent.feature_enabled, tid, "workflows"):
        raise HTTPException(status_code=403, detail="Workflows aren't enabled on this plan.")
    raw = await request.body()
    if len(raw) > MAX_BODY_BYTES:
        raise HTTPException(status_code=413, detail="Payload too large.")
    ctype = request.headers.get("content-type", "")
    payload: Any
    if "application/x-www-form-urlencoded" in ctype or "multipart/form-data" in ctype:
        payload = dict(await request.form())
    else:
        try:
            import json
            payload = json.loads(raw or b"{}")
        except ValueError:
            raise HTTPException(status_code=400, detail="Send JSON or form fields.")
    from app.services.integrations import crm
    mapping = (await asyncio.to_thread(crm.get_crm_settings, tid)).get("field_mapping") or {}
    items = payload if isinstance(payload, list) else [payload]
    runs = []
    for item in items[:25]:
        lead = engine.lead_from_payload(item, mapping, source="webhook")
        if not (lead.get("phone") or lead.get("email")):
            runs.append({"status": "rejected", "error": "No phone number or email found in the lead."})
            continue
        runs.append({"status": "accepted", "run_id": await asyncio.to_thread(engine.start_run, wf, tid, lead)})
    accepted = [r for r in runs if r["status"] == "accepted"]
    return JSONResponse(status_code=202 if accepted else 422, content={"accepted": len(accepted), "runs": runs})
