"""
Workflow engine: stores clients' workflows, starts a run per lead / call, and executes the steps.

A run keeps a list of pending steps. The worker executes every step that is due, follows the edges for the step's
outcome, and stops when only timed waits or AI calls remain. "Call the lead" queues a call on the existing CRM call
queue (calling hours, retries, wallet and plan checks all apply) and parks the branch until that call request
reaches a final status (completed / no_answer / failed / cancelled); then the Completed or Not completed edge runs.

The graph is snapshotted into every run, so editing a workflow never breaks runs already in progress.
Graphs must be acyclic, so a run can't loop forever; a run also stops after MAX_STEPS steps.
"""
import asyncio
import json
import re
import secrets
import uuid
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import text

from app.core.secrets_box import decrypt_secret, encrypt_secret
from app.db.session import sync_engine
from app.services.workflows import actions
from app.services.workflows.catalog import (
    MAX_NODES, MAX_WORKFLOWS_PER_TENANT, NODE_TYPES, SECRET_FIELDS, SECRET_MASK, TRIGGER_TYPES, default_config,
)

MAX_STEPS = 100
STEP_TIMEOUT_S = 45
WORKER_INTERVAL_S = 2.0
LOCK_SECONDS = 180
MAX_WAIT_MINUTES = 7 * 24 * 60
TERMINAL_CALL_STATUSES = ("completed", "no_answer", "failed", "cancelled")
_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_worker_task: Optional[asyncio.Task] = None


def _j(value: Any, default: Any) -> Any:
    """JSONB columns come back as Python objects on Postgres and as strings on SQLite (tests)."""
    if value is None:
        return default
    if isinstance(value, (dict, list)):
        return value
    try:
        return json.loads(value)
    except (TypeError, ValueError):
        return default


def _dump(value: Any) -> str:
    return json.dumps(value, default=str, ensure_ascii=False)


def _iso(dt: Optional[datetime]) -> Optional[str]:
    return dt.isoformat() + "Z" if isinstance(dt, datetime) else (dt if dt else None)


def _parse_dt(value: Any) -> Optional[datetime]:
    if isinstance(value, datetime):
        return value
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", ""))
    except ValueError:
        return None


def ensure_tables():
    from app.db.models import Workflow, WorkflowRun, WorkflowWait
    for model in (Workflow, WorkflowRun, WorkflowWait):
        model.__table__.create(bind=sync_engine, checkfirst=True)


# ----------------------------------------------------------------------------------------------- graph validation

class GraphError(ValueError):
    pass


def _clean_value(field: Dict[str, Any], value: Any) -> Any:
    ftype = field["type"]
    if ftype == "number":
        try:
            num = int(float(value if value not in (None, "") else field.get("default", 0)))
        except (TypeError, ValueError):
            raise GraphError(f"'{field['label']}' must be a number")
        return max(0, min(num, MAX_WAIT_MINUTES))
    value = "" if value is None else str(value)
    if ftype == "select" and field.get("options") and value not in field["options"]:
        return field.get("default", field["options"][0])
    limit = 20000 if ftype == "textarea" else 2000
    return value[:limit]


def validate_graph(graph: Any, previous: Optional[Dict[str, Any]] = None) -> Tuple[Dict[str, Any], str]:
    """
    Returns (clean graph, trigger_type). Secrets are encrypted; a masked secret keeps the previously saved value.
    Raises GraphError with a message the builder can show as-is.
    """
    if not isinstance(graph, dict):
        raise GraphError("Workflow graph must be an object with nodes and edges")
    raw_nodes, raw_edges = graph.get("nodes") or [], graph.get("edges") or []
    if not isinstance(raw_nodes, list) or not isinstance(raw_edges, list):
        raise GraphError("nodes and edges must be lists")
    if len(raw_nodes) > MAX_NODES:
        raise GraphError(f"A workflow can have at most {MAX_NODES} steps")
    prev_nodes = {n["id"]: n for n in (previous or {}).get("nodes", []) if isinstance(n, dict) and n.get("id")}

    nodes: List[Dict[str, Any]] = []
    seen = set()
    for n in raw_nodes:
        if not isinstance(n, dict):
            raise GraphError("Each step must be an object")
        nid, ntype = str(n.get("id") or ""), n.get("type")
        if not _ID_RE.match(nid) or nid in seen:
            raise GraphError("Each step needs a unique id")
        if ntype not in NODE_TYPES:
            raise GraphError(f"Unknown step type: {ntype}")
        seen.add(nid)
        spec = NODE_TYPES[ntype]
        given = n.get("config") if isinstance(n.get("config"), dict) else {}
        cfg = default_config(ntype)
        for field in spec["fields"]:
            key = field["key"]
            if key not in given:
                continue
            if field["type"] == "secret":
                val = str(given[key] or "").strip()
                prev = (prev_nodes.get(nid) or {}).get("config", {}).get(key)
                if val == SECRET_MASK:
                    cfg[key] = prev or ""
                else:
                    cfg[key] = encrypt_secret(val[:2000]) if val else ""
            else:
                cfg[key] = _clean_value(field, given[key])
        pos = n.get("position") if isinstance(n.get("position"), dict) else {}
        nodes.append({
            "id": nid, "type": ntype, "label": str(n.get("label") or "")[:80], "config": cfg,
            "position": {"x": int(float(pos.get("x") or 0)), "y": int(float(pos.get("y") or 0))},
        })

    triggers = [n for n in nodes if n["type"] in TRIGGER_TYPES]
    if len(triggers) != 1:
        raise GraphError("A workflow needs exactly one trigger (the step that starts it)")
    by_id = {n["id"]: n for n in nodes}

    edges: List[Dict[str, str]] = []
    pairs = set()
    for e in raw_edges:
        if not isinstance(e, dict):
            raise GraphError("Each connection must be an object")
        src, dst, handle = str(e.get("from") or ""), str(e.get("to") or ""), str(e.get("handle") or "out")
        if src not in by_id or dst not in by_id:
            raise GraphError("A connection points to a step that doesn't exist")
        if src == dst:
            raise GraphError("A step can't connect to itself")
        if by_id[dst]["type"] in TRIGGER_TYPES:
            raise GraphError("Nothing can connect into the trigger")
        if handle not in NODE_TYPES[by_id[src]["type"]]["outputs"]:
            raise GraphError(f"'{handle}' is not an output of {NODE_TYPES[by_id[src]['type']]['label']}")
        if (src, dst, handle) in pairs:
            continue
        pairs.add((src, dst, handle))
        edges.append({"from": src, "to": dst, "handle": handle})

    # Acyclic: a run must always end (Kahn's algorithm)
    indeg = {nid: 0 for nid in by_id}
    for e in edges:
        indeg[e["to"]] += 1
    queue = [nid for nid, d in indeg.items() if d == 0]
    visited = 0
    while queue:
        cur = queue.pop()
        visited += 1
        for e in edges:
            if e["from"] == cur:
                indeg[e["to"]] -= 1
                if indeg[e["to"]] == 0:
                    queue.append(e["to"])
    if visited != len(by_id):
        raise GraphError("Connections can't loop back to an earlier step")
    return {"nodes": nodes, "edges": edges}, triggers[0]["type"]


def readiness_problems(graph: Dict[str, Any]) -> List[str]:
    """What must be fixed before the workflow can be switched on (drafts may be saved incomplete)."""
    problems = []
    nodes = graph.get("nodes", [])
    linked = {e["from"] for e in graph.get("edges", [])} | {e["to"] for e in graph.get("edges", [])}
    for n in nodes:
        spec = NODE_TYPES[n["type"]]
        name = n.get("label") or spec["label"]
        for field in spec["fields"]:
            if field.get("required") and not str(n["config"].get(field["key"]) or "").strip():
                problems.append(f"{name}: fill in '{field['label']}'")
        if n["type"] == "send.whatsapp" and not (n["config"].get("template_name") or n["config"].get("text")):
            problems.append(f"{name}: set an approved template or a message")
        if len(nodes) > 1 and n["id"] not in linked:
            problems.append(f"{name}: not connected to anything")
    if len(nodes) < 2:
        problems.append("Add at least one step after the trigger")
    return problems


def mask_graph(graph: Dict[str, Any]) -> Dict[str, Any]:
    out = json.loads(_dump(graph))
    for n in out.get("nodes", []):
        for key in SECRET_FIELDS.get(n["type"], []):
            if n["config"].get(key):
                n["config"][key] = SECRET_MASK
    return out


def _decrypted_config(node: Dict[str, Any]) -> Dict[str, Any]:
    cfg = dict(node.get("config") or {})
    for key in SECRET_FIELDS.get(node["type"], []):
        if cfg.get(key):
            cfg[key] = decrypt_secret(cfg[key]) or ""
    return cfg


# ----------------------------------------------------------------------------------------------- workflow CRUD

def _row_to_workflow(r, include_graph: bool = True) -> Dict[str, Any]:
    graph = _j(r[4], {"nodes": [], "edges": []})
    out = {"workflow_id": r[0], "tenant_id": r[1], "name": r[2], "enabled": bool(r[3]), "trigger_type": r[5],
           "created_at": _iso(_parse_dt(r[6])), "updated_at": _iso(_parse_dt(r[7])),
           "steps": len(graph.get("nodes", []))}
    if include_graph:
        out["graph"] = mask_graph(graph)
    return out


_SELECT = "SELECT workflow_id, tenant_id, name, enabled, graph, trigger_type, created_at, updated_at FROM workflows"


def list_workflows(tenant_id: str) -> List[Dict[str, Any]]:
    with sync_engine.connect() as conn:
        rows = conn.execute(text(f"{_SELECT} WHERE tenant_id = :t ORDER BY created_at DESC"), {"t": tenant_id}).fetchall()
    return [_row_to_workflow(r, include_graph=False) for r in rows]


def _load(tenant_id: str, workflow_id: str):
    with sync_engine.connect() as conn:
        return conn.execute(text(f"{_SELECT} WHERE workflow_id = :w AND tenant_id = :t"),
                            {"w": workflow_id, "t": tenant_id}).fetchone()


def get_workflow(tenant_id: str, workflow_id: str) -> Optional[Dict[str, Any]]:
    row = _load(tenant_id, workflow_id)
    return _row_to_workflow(row) if row else None


def create_workflow(tenant_id: str, name: str, graph: Dict[str, Any]) -> Dict[str, Any]:
    clean, trigger = validate_graph(graph)
    now = datetime.utcnow()
    wid = f"wf_{uuid.uuid4().hex[:16]}"
    with sync_engine.connect() as conn:
        count = conn.execute(text("SELECT COUNT(*) FROM workflows WHERE tenant_id = :t"), {"t": tenant_id}).scalar() or 0
        if count >= MAX_WORKFLOWS_PER_TENANT:
            raise GraphError(f"You can have at most {MAX_WORKFLOWS_PER_TENANT} workflows")
        conn.execute(text("""
            INSERT INTO workflows (workflow_id, tenant_id, name, enabled, trigger_type, graph, webhook_secret, created_at, updated_at)
            VALUES (:w, :t, :n, :en, :tr, :g, :s, :now, :now)
        """), {"w": wid, "t": tenant_id, "n": (name or "Untitled workflow").strip()[:120], "en": False, "tr": trigger,
               "g": _dump(clean), "s": encrypt_secret(secrets.token_urlsafe(24)), "now": now})
        conn.commit()
    return get_workflow(tenant_id, wid)


def update_workflow(tenant_id: str, workflow_id: str, name: Optional[str] = None, graph: Optional[Dict[str, Any]] = None,
                    enabled: Optional[bool] = None) -> Dict[str, Any]:
    row = _load(tenant_id, workflow_id)
    if not row:
        raise KeyError(workflow_id)
    current = _j(row[4], {"nodes": [], "edges": []})
    clean, trigger = (validate_graph(graph, previous=current) if graph is not None else (current, row[5]))
    new_enabled = bool(row[3]) if enabled is None else bool(enabled)
    if new_enabled:
        problems = readiness_problems(clean)
        if problems:
            raise GraphError("Fix these before switching the workflow on: " + "; ".join(problems[:6]))
    with sync_engine.connect() as conn:
        conn.execute(text("""
            UPDATE workflows SET name = :n, graph = :g, trigger_type = :tr, enabled = :en, updated_at = :now
            WHERE workflow_id = :w AND tenant_id = :t
        """), {"n": (name if name is not None else row[2]).strip()[:120] or row[2], "g": _dump(clean), "tr": trigger,
               "en": new_enabled, "now": datetime.utcnow(), "w": workflow_id, "t": tenant_id})
        conn.commit()
    return get_workflow(tenant_id, workflow_id)


def delete_workflow(tenant_id: str, workflow_id: str) -> bool:
    with sync_engine.connect() as conn:
        res = conn.execute(text("DELETE FROM workflows WHERE workflow_id = :w AND tenant_id = :t"),
                           {"w": workflow_id, "t": tenant_id})
        conn.commit()
    return res.rowcount > 0


def webhook_secret(tenant_id: str, workflow_id: str, rotate: bool = False) -> Optional[str]:
    with sync_engine.connect() as conn:
        row = conn.execute(text("SELECT webhook_secret FROM workflows WHERE workflow_id = :w AND tenant_id = :t"),
                           {"w": workflow_id, "t": tenant_id}).fetchone()
        if not row:
            return None
        if rotate or not row[0]:
            new = secrets.token_urlsafe(24)
            conn.execute(text("UPDATE workflows SET webhook_secret = :s WHERE workflow_id = :w"),
                         {"s": encrypt_secret(new), "w": workflow_id})
            conn.commit()
            return new
    return decrypt_secret(row[0])


def workflow_for_hook(workflow_id: str, token: Optional[str]) -> Optional[Dict[str, Any]]:
    """The workflow behind a lead webhook URL, if the token matches. Constant-time comparison."""
    import hmac
    if not token or not _ID_RE.match(workflow_id or ""):
        return None
    with sync_engine.connect() as conn:
        row = conn.execute(text(f"{_SELECT.replace('FROM workflows', ', webhook_secret FROM workflows')} WHERE workflow_id = :w"),
                           {"w": workflow_id}).fetchone()
    if not row or not row[8]:
        return None
    secret = decrypt_secret(row[8]) or ""
    if not hmac.compare_digest(secret.encode(), token.strip().encode()):
        return None
    wf = _row_to_workflow(row)
    wf["_graph"] = _j(row[4], {})
    return wf


# ----------------------------------------------------------------------------------------------- context

def _business(tenant_id: str) -> Dict[str, Any]:
    try:
        from app.services.tenant.tenant_service import load_tenant_config
        cfg = load_tenant_config(tenant_id) or {}
        return {"name": cfg.get("business_name") or "", "tenant_id": tenant_id}
    except Exception:  # noqa: BLE001
        return {"name": "", "tenant_id": tenant_id}


def lead_from_payload(payload: Any, field_mapping: Optional[Dict[str, str]] = None, source: str = "webhook") -> Dict[str, Any]:
    from app.services.integrations.crm import extract_lead
    lead = extract_lead(payload, field_mapping or {})
    return _finish_lead(lead, source)


def _finish_lead(lead: Dict[str, Any], source: str) -> Dict[str, Any]:
    out = {k: v for k, v in lead.items() if v not in (None, "")}
    out.setdefault("name", "")
    out["first_name"] = (out.get("name") or "").split(" ")[0] if out.get("name") else "there"
    out["source"] = source
    return out


def call_from_result(status: str, result: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    r = result or {}
    transcript = r.get("transcript") or []
    if isinstance(transcript, list):
        transcript = "\n".join(f"{t.get('speaker', '')}: {t.get('text', '')}" for t in transcript if isinstance(t, dict))
    return {
        "status": status, "id": r.get("call_id") or "", "outcome": r.get("outcome") or status,
        "summary": r.get("summary") or "", "concern": r.get("primary_concern") or "",
        "sentiment": r.get("sentiment") or r.get("caller_sentiment") or "", "next_step": r.get("action_required") or "",
        "temperature": r.get("lead_temperature") or "", "duration_seconds": r.get("duration_seconds") or 0,
        "transferred_to_human": bool(r.get("transferred_to_human")), "started_at": r.get("started_at") or "",
        "transcript": (transcript or "")[:20000],
    }


# ----------------------------------------------------------------------------------------------- runs

def _successors(graph: Dict[str, Any], node_id: str, handle: str) -> List[str]:
    return [e["to"] for e in graph.get("edges", []) if e["from"] == node_id and e["handle"] == handle]


def _node(graph: Dict[str, Any], node_id: str) -> Optional[Dict[str, Any]]:
    return next((n for n in graph.get("nodes", []) if n["id"] == node_id), None)


def _label(node: Dict[str, Any]) -> str:
    return node.get("label") or NODE_TYPES[node["type"]]["label"]


def start_run(workflow: Dict[str, Any], tenant_id: str, lead: Dict[str, Any], call: Optional[Dict[str, Any]] = None,
              is_test: bool = False) -> str:
    graph = workflow.get("_graph") or _j(_load(tenant_id, workflow["workflow_id"])[4], {})
    trigger = next(n for n in graph["nodes"] if n["type"] in TRIGGER_TYPES)
    now = datetime.utcnow()
    ctx = {"lead": lead, "call": call or {"status": "not_called"}, "business": _business(tenant_id),
           "workflow": {"id": workflow["workflow_id"], "name": workflow.get("name", "")}, "now": actions.now_ist()}
    pending = [{"node": nid, "due": now.isoformat()} for nid in _successors(graph, trigger["id"], "out")]
    log = [{"t": now.isoformat() + "Z", "node": trigger["id"], "label": _label(trigger), "status": "ok",
            "detail": "Test run" if is_test else ("Lead received" if trigger["type"] == "trigger.lead_webhook" else "Inbound call ended")}]
    run_id = f"run_{uuid.uuid4().hex[:16]}"
    with sync_engine.connect() as conn:
        conn.execute(text("""
            INSERT INTO workflow_runs (run_id, workflow_id, tenant_id, status, is_test, graph, context, pending, log,
                                       next_run_at, created_at, updated_at)
            VALUES (:r, :w, :t, :st, :test, :g, :c, :p, :l, :nra, :now, :now)
        """), {"r": run_id, "w": workflow["workflow_id"], "t": tenant_id, "st": "running" if pending else "completed",
               "test": bool(is_test), "g": _dump(graph), "c": _dump(ctx), "p": _dump(pending), "l": _dump(log),
               "nra": now if pending else None, "now": now})
        conn.commit()
    return run_id


def _claim_due_runs(limit: int = 10) -> List[str]:
    now = datetime.utcnow()
    claimed = []
    with sync_engine.connect() as conn:
        ids = [r[0] for r in conn.execute(text("""
            SELECT run_id FROM workflow_runs
            WHERE status = 'running' AND next_run_at <= :now AND (locked_until IS NULL OR locked_until < :now)
            ORDER BY next_run_at ASC LIMIT :lim
        """), {"now": now, "lim": limit}).fetchall()]
        for rid in ids:
            res = conn.execute(text("""
                UPDATE workflow_runs SET locked_until = :lock
                WHERE run_id = :r AND (locked_until IS NULL OR locked_until < :now)
            """), {"lock": now + timedelta(seconds=LOCK_SECONDS), "r": rid, "now": now})
            if res.rowcount == 1:
                claimed.append(rid)
        conn.commit()
    return claimed


def _load_run(run_id: str):
    with sync_engine.connect() as conn:
        return conn.execute(text("""
            SELECT run_id, workflow_id, tenant_id, status, graph, context, pending, log, is_test FROM workflow_runs WHERE run_id = :r
        """), {"r": run_id}).fetchone()


def _resolved_waits(run_id: str) -> List[Tuple]:
    with sync_engine.connect() as conn:
        return conn.execute(text("""
            SELECT wait_id, request_id, node_id, outcome, result FROM workflow_waits
            WHERE run_id = :r AND outcome IS NOT NULL
        """), {"r": run_id}).fetchall()


def _delete_wait(wait_id: str):
    with sync_engine.connect() as conn:
        conn.execute(text("DELETE FROM workflow_waits WHERE wait_id = :w"), {"w": wait_id})
        conn.commit()


def _save_run(run_id: str, ctx, pending, log, status: str, next_run_at: Optional[datetime]):
    with sync_engine.connect() as conn:
        conn.execute(text("""
            UPDATE workflow_runs SET context = :c, pending = :p, log = :l, status = :st, next_run_at = :nra,
                   locked_until = NULL, updated_at = :now
            WHERE run_id = :r
        """), {"c": _dump(ctx), "p": _dump(pending), "l": _dump(log[-200:]), "st": status, "nra": next_run_at,
               "now": datetime.utcnow(), "r": run_id})
        conn.commit()


def _queue_call(run_id: str, tenant_id: str, node: Dict[str, Any], ctx: Dict[str, Any]) -> Tuple[str, str, Optional[Dict]]:
    """
    Queues the AI call. Returns (kind, detail, extra):
    kind "waiting" (extra = {"request_id"}), or "done" (extra = {"branch", "call"}) when it can't be placed
    or an identical call for this lead just finished.
    """
    from app.services.integrations import crm
    from app.services.tenant.entitlements import feature_enabled
    lead = ctx.get("lead") or {}
    phone = crm.normalize_phone(lead.get("phone"))
    if not phone:
        return "done", "No valid phone number for this lead", {"branch": "not_completed", "call": call_from_result("failed", None)}
    if not feature_enabled(tenant_id, "outbound_calls"):
        return "done", "Outbound AI calls aren't enabled on your plan", {"branch": "not_completed", "call": call_from_result("failed", None)}
    cfg = dict(crm.get_crm_settings(tenant_id))
    call_lead = {k: v for k, v in lead.items() if k not in ("first_name",)}
    call_lead.update(phone=phone, source="workflow", workflow_run_id=run_id)
    res = crm.enqueue_lead(tenant_id, call_lead, cfg, (node["config"].get("agent_id") or None),
                           int(node["config"].get("delay_minutes") or 0))
    rid = res["request_id"]
    if res.get("duplicate"):
        existing = crm.get_request(rid, tenant_id) or {}
        if existing.get("status") in TERMINAL_CALL_STATUSES:
            branch = "completed" if existing["status"] == "completed" else "not_completed"
            return "done", f"Same lead was just called ({existing['status']}); reusing that result", {
                "branch": branch, "call": call_from_result(existing["status"], existing.get("result"))}
    with sync_engine.connect() as conn:
        conn.execute(text("""
            INSERT INTO workflow_waits (wait_id, request_id, run_id, node_id, created_at)
            VALUES (:w, :rq, :r, :n, :now)
        """), {"w": f"ww_{uuid.uuid4().hex[:16]}", "rq": rid, "r": run_id, "n": node["id"], "now": datetime.utcnow()})
        conn.commit()
    when = res.get("scheduled_for")
    detail = f"Call queued ({rid})" + (f", scheduled for {_iso(_parse_dt(when))}" if res.get("status") == "scheduled" else "")
    return "waiting", detail, {"request_id": rid}


async def process_run(run_id: str):
    row = await asyncio.to_thread(_load_run, run_id)
    if not row:
        return
    _, workflow_id, tenant_id, status, graph, ctx, pending, log, _is_test = row
    if status in ("canceled", "stopped", "completed", "failed"):
        return
    graph, ctx, pending, log = _j(graph, {}), _j(ctx, {}), _j(pending, []), _j(log, [])
    now = datetime.utcnow()

    def entry(node_id: str, status_: str, detail: str):
        node = _node(graph, node_id) or {"type": "logic.wait", "label": node_id}
        log.append({"t": datetime.utcnow().isoformat() + "Z", "node": node_id, "label": _label(node),
                    "status": status_, "detail": (detail or "")[:500]})

    # 1. AI calls that have finished since the last pass
    for wait_id, request_id, node_id, outcome, result in await asyncio.to_thread(_resolved_waits, run_id):
        branch = "completed" if outcome == "completed" else "not_completed"
        ctx["call"] = call_from_result(outcome, _j(result, {}))
        pending = [p for p in pending if p.get("wait_for") != request_id]
        pending += [{"node": nid, "due": now.isoformat()} for nid in _successors(graph, node_id, branch)]
        entry(node_id, "ok", f"Call {outcome.replace('_', ' ')}" + (f": {ctx['call']['summary'][:200]}" if ctx["call"].get("summary") else ""))
        await asyncio.to_thread(_delete_wait, wait_id)

    # 2. Execute every step that is due (in order), following the edges for each outcome
    steps = 0
    failed = False
    while True:
        due = [p for p in pending if not p.get("wait_for") and (_parse_dt(p.get("due")) or now) <= datetime.utcnow()]
        if not due:
            break
        if steps >= MAX_STEPS:
            entry(due[0]["node"], "error", f"Stopped: more than {MAX_STEPS} steps in one run")
            failed = True
            pending = [p for p in pending if p.get("wait_for")]
            break
        item = due[0]
        pending.remove(item)
        steps += 1
        node = _node(graph, item["node"])
        if not node:
            continue
        ntype = node["type"]
        ctx["now"] = actions.now_ist()
        if ntype == "logic.wait":
            minutes = int(node["config"].get("minutes") or 0)
            if item.get("waited"):
                entry(node["id"], "ok", f"Waited {minutes} min")
                pending += [{"node": nid, "due": datetime.utcnow().isoformat()} for nid in _successors(graph, node["id"], "out")]
            else:
                pending.append({"node": node["id"], "due": (datetime.utcnow() + timedelta(minutes=minutes)).isoformat(), "waited": True})
                entry(node["id"], "waiting", f"Waiting {minutes} min")
            continue
        if ntype == "logic.condition":
            ok = actions.evaluate_condition(node["config"], ctx)
            entry(node["id"], "ok", f"{'Yes' if ok else 'No'} ({node['config'].get('field')} = '{actions.lookup(ctx, node['config'].get('field') or '')}')")
            pending += [{"node": nid, "due": datetime.utcnow().isoformat()} for nid in _successors(graph, node["id"], "yes" if ok else "no")]
            continue
        if ntype == "call.ai_call":
            try:
                kind, detail, extra = await asyncio.to_thread(_queue_call, run_id, tenant_id, node, ctx)
            except Exception as e:  # noqa: BLE001
                kind, detail, extra = "done", f"Couldn't queue the call: {e}", {"branch": "not_completed", "call": call_from_result("failed", None)}
            if kind == "waiting":
                pending.append({"node": node["id"], "wait_for": extra["request_id"]})
                entry(node["id"], "waiting", detail)
            else:
                ctx["call"] = extra["call"]
                entry(node["id"], "ok", detail)
                pending += [{"node": nid, "due": datetime.utcnow().isoformat()} for nid in _successors(graph, node["id"], extra["branch"])]
            continue
        action = actions.ACTIONS.get(ntype)
        if action is None:
            continue
        try:
            st, detail = await asyncio.wait_for(action(_decrypted_config(node), ctx, tenant_id), timeout=STEP_TIMEOUT_S)
        except asyncio.TimeoutError:
            st, detail = "error", f"Timed out after {STEP_TIMEOUT_S}s"
        except Exception as e:  # noqa: BLE001
            st, detail = "error", f"{type(e).__name__}: {e}"
        entry(node["id"], st, detail)
        # A failed step is logged but doesn't stop the rest of the workflow (e.g. Slack down shouldn't block the CRM update)
        pending += [{"node": nid, "due": datetime.utcnow().isoformat()} for nid in _successors(graph, node["id"], "out")]

    timed = [_parse_dt(p["due"]) for p in pending if not p.get("wait_for") and p.get("due")]
    if failed and not pending:
        new_status, nra = "failed", None
    elif timed:
        new_status, nra = "running", min(timed)
    elif pending:
        new_status, nra = "waiting", None
    else:
        new_status, nra = ("failed" if failed else "completed"), None
    await asyncio.to_thread(_save_run, run_id, ctx, pending, log, new_status, nra)


# ----------------------------------------------------------------------------------------------- hooks

def on_call_request_final(request_id: str, status: str, result: Optional[Dict[str, Any]] = None):
    """Called by the CRM call queue when a call request reaches a final status. Wakes the runs waiting on it."""
    if status not in TERMINAL_CALL_STATUSES or not request_id:
        return
    now = datetime.utcnow()
    with sync_engine.connect() as conn:
        rows = conn.execute(text("SELECT wait_id, run_id FROM workflow_waits WHERE request_id = :rq AND outcome IS NULL"),
                            {"rq": request_id}).fetchall()
        if not rows:
            return
        if result is None and status == "completed":
            r = conn.execute(text("SELECT result FROM crm_call_requests WHERE request_id = :rq"), {"rq": request_id}).fetchone()
            result = _j(r[0], {}) if r else {}
        for wait_id, run_id in rows:
            conn.execute(text("UPDATE workflow_waits SET outcome = :o, result = :res WHERE wait_id = :w"),
                         {"o": status, "res": _dump(result or {}), "w": wait_id})
            conn.execute(text("""
                UPDATE workflow_runs SET status = 'running', next_run_at = :now WHERE run_id = :r AND status IN ('waiting', 'running')
            """), {"now": now, "r": run_id})
        conn.commit()


def on_inbound_call_ended(call_id: str, tenant_id: Optional[str], summary: Dict[str, Any], history: Optional[List[Dict]],
                          outcome: str):
    """Starts "After an inbound call" workflows. Outbound, simulator and chat sessions are ignored."""
    cid = str(call_id or "")
    if not cid or cid.startswith(("sim_", "chat_", "wa_", "sip_out_")) or not tenant_id:
        return
    with sync_engine.connect() as conn:
        if conn.execute(text("SELECT 1 FROM crm_call_requests WHERE call_id = :c"), {"c": cid}).fetchone():
            return
        call_row = conn.execute(text("SELECT caller_number, duration, start_time, transferred FROM calls WHERE call_id = :c"),
                                {"c": cid}).fetchone()
        flows = conn.execute(text(f"{_SELECT} WHERE tenant_id = :t AND enabled = :en AND trigger_type = 'trigger.call_ended'"),
                             {"t": tenant_id, "en": True}).fetchall()
    if not flows:
        return
    duration = float(call_row[1] or 0) if call_row else 0.0
    caller = (call_row[0] if call_row else "") or ""
    from app.core.session_store import get_session
    sess = get_session(cid) or {}
    lead = _finish_lead({"phone": caller if caller not in ("unknown", "web-simulator") else "",
                         "name": sess.get("lead_name") or "", "email": (sess.get("brochure_context") or {}).get("email") or ""},
                        "inbound_call")
    from app.services.integrations.crm import _temperature
    transcript = [{"speaker": "caller" if h.get("role") == "user" else "agent", "text": h.get("content", "")}
                  for h in (history or []) if h.get("content")]
    result = {"call_id": cid, "outcome": outcome, "duration_seconds": round(duration, 1),
              "started_at": _iso(_parse_dt(call_row[2])) if call_row else "", "transferred_to_human": bool(call_row[3]) if call_row else False,
              "summary": (summary or {}).get("summary"), "primary_concern": (summary or {}).get("primary_concern"),
              "sentiment": (summary or {}).get("caller_sentiment"), "action_required": (summary or {}).get("action_required"),
              "lead_temperature": _temperature(summary or {}), "transcript": transcript}
    call = call_from_result("completed", result)
    for r in flows:
        wf = _row_to_workflow(r)
        graph = _j(r[4], {})
        trigger = next((n for n in graph.get("nodes", []) if n["type"] == "trigger.call_ended"), None)
        if trigger and duration < int(trigger["config"].get("min_duration_seconds") or 0):
            continue
        wf["_graph"] = graph
        try:
            start_run(wf, tenant_id, lead, call)
        except Exception as e:  # noqa: BLE001
            print(f"[Workflows] Couldn't start {wf['workflow_id']} for call {cid}: {e}")


# ----------------------------------------------------------------------------------------------- run history

def list_runs(tenant_id: str, workflow_id: Optional[str] = None, limit: int = 30) -> List[Dict[str, Any]]:
    q = "SELECT run_id, workflow_id, status, is_test, context, created_at, updated_at FROM workflow_runs WHERE tenant_id = :t"
    params: Dict[str, Any] = {"t": tenant_id, "lim": limit}
    if workflow_id:
        q += " AND workflow_id = :w"
        params["w"] = workflow_id
    with sync_engine.connect() as conn:
        rows = conn.execute(text(q + " ORDER BY created_at DESC LIMIT :lim"), params).fetchall()
    out = []
    for r in rows:
        ctx = _j(r[4], {})
        lead = ctx.get("lead") or {}
        out.append({"run_id": r[0], "workflow_id": r[1], "status": r[2], "is_test": bool(r[3]),
                    "lead": {"name": lead.get("name"), "phone": lead.get("phone"), "email": lead.get("email")},
                    "call_status": (ctx.get("call") or {}).get("status"),
                    "created_at": _iso(_parse_dt(r[5])), "updated_at": _iso(_parse_dt(r[6]))})
    return out


def get_run(tenant_id: str, run_id: str) -> Optional[Dict[str, Any]]:
    with sync_engine.connect() as conn:
        r = conn.execute(text("""
            SELECT run_id, workflow_id, status, is_test, context, pending, log, created_at, updated_at, next_run_at
            FROM workflow_runs WHERE run_id = :r AND tenant_id = :t
        """), {"r": run_id, "t": tenant_id}).fetchone()
    if not r:
        return None
    return {"run_id": r[0], "workflow_id": r[1], "status": r[2], "is_test": bool(r[3]), "context": _j(r[4], {}),
            "pending": _j(r[5], []), "log": _j(r[6], []), "created_at": _iso(_parse_dt(r[7])),
            "updated_at": _iso(_parse_dt(r[8])), "next_step_at": _iso(_parse_dt(r[9]))}


def cancel_run(tenant_id: str, run_id: str) -> Optional[Dict[str, Any]]:
    """Stops / cancels an active or waiting workflow run immediately."""
    row = _load_run(run_id)
    if not row or row[2] != tenant_id:
        return None
    status = row[3]
    if status in ("completed", "failed", "canceled", "stopped"):
        return {"run_id": run_id, "status": status, "already_finished": True}
    now = datetime.utcnow()
    log = _j(row[7], [])
    log.append({
        "t": now.isoformat() + "Z",
        "node": "system",
        "label": "⏹️ Run stopped",
        "status": "canceled",
        "detail": "Workflow run stopped by user"
    })
    with sync_engine.connect() as conn:
        conn.execute(text("""
            UPDATE workflow_runs
            SET status = 'canceled', pending = '[]', next_run_at = NULL, locked_until = NULL,
                log = :l, updated_at = :now
            WHERE run_id = :r
        """), {"l": _dump(log[-200:]), "now": now, "r": run_id})
        conn.execute(text("DELETE FROM workflow_waits WHERE run_id = :r"), {"r": run_id})
        conn.commit()
    return {"run_id": run_id, "status": "canceled"}


# ----------------------------------------------------------------------------------------------- worker

async def run_due_once():
    ids = await asyncio.to_thread(_claim_due_runs)
    if ids:
        await asyncio.gather(*(process_run(rid) for rid in ids), return_exceptions=True)


async def workflow_worker():
    print("[Workflows] Worker started")
    while True:
        try:
            await run_due_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            print(f"[Workflows] Worker error: {e}")
        await asyncio.sleep(WORKER_INTERVAL_S)


def start_worker():
    global _worker_task
    if _worker_task is None or _worker_task.done():
        _worker_task = asyncio.get_running_loop().create_task(workflow_worker())


def stop_worker():
    if _worker_task and not _worker_task.done():
        _worker_task.cancel()
