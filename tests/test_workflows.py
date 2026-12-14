"""
Client workflow engine: graph validation, secrets, branching on AI call outcome, waits, conditions, triggers.
Runs against a throwaway SQLite database; external steps (email, CRM, Sheets...) are replaced by recorders.
"""
import asyncio
import json
import os
import sys
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.core.auth import create_access_token  # noqa: E402
from app.core import rate_limit  # noqa: E402
from app.services.integrations import crm  # noqa: E402
from app.services.workflows import actions, engine  # noqa: E402
from app.services.workflows.catalog import SECRET_MASK, templates  # noqa: E402

SCHEMA = [
    """CREATE TABLE workflows (workflow_id TEXT PRIMARY KEY, tenant_id TEXT, name TEXT, enabled BOOLEAN, trigger_type TEXT,
                               graph TEXT, webhook_secret TEXT, created_at TIMESTAMP, updated_at TIMESTAMP)""",
    """CREATE TABLE workflow_runs (run_id TEXT PRIMARY KEY, workflow_id TEXT, tenant_id TEXT, status TEXT, is_test BOOLEAN,
                                   graph TEXT, context TEXT, pending TEXT, log TEXT, next_run_at TIMESTAMP, locked_until TIMESTAMP,
                                   created_at TIMESTAMP, updated_at TIMESTAMP)""",
    """CREATE TABLE workflow_waits (wait_id TEXT PRIMARY KEY, request_id TEXT, run_id TEXT, node_id TEXT, outcome TEXT,
                                    result TEXT, created_at TIMESTAMP)""",
    """CREATE TABLE crm_call_requests (request_id TEXT PRIMARY KEY, tenant_id TEXT, external_id TEXT, phone TEXT, lead_name TEXT,
                                       lead_context TEXT, agent_id TEXT, status TEXT, attempts INTEGER, max_attempts INTEGER,
                                       next_attempt_at TIMESTAMP, call_id TEXT, last_error TEXT, result TEXT, callback_status TEXT,
                                       created_at TIMESTAMP, updated_at TIMESTAMP)""",
    """CREATE TABLE calls (call_id TEXT PRIMARY KEY, tenant_id TEXT, caller_number TEXT, duration REAL, start_time TIMESTAMP,
                           transferred BOOLEAN)""",
]


@pytest.fixture
def db(tmp_path, monkeypatch):
    eng = create_engine(f"sqlite:///{tmp_path / 'wf.db'}", connect_args={"check_same_thread": False})
    with eng.begin() as conn:
        for s in SCHEMA:
            conn.execute(text(s))
    monkeypatch.setattr(engine, "sync_engine", eng)
    monkeypatch.setattr(crm, "sync_engine", eng)
    monkeypatch.setattr(crm, "read_engine", eng)
    monkeypatch.setattr(crm, "get_crm_settings", lambda tid: {"max_attempts": 2, "call_window_start": "00:00",
                                                               "call_window_end": "23:59", "timezone_offset_minutes": 330})
    monkeypatch.setattr(crm, "send_callback_async", lambda *a, **k: None)
    monkeypatch.setattr(engine, "_business", lambda tid: {"name": "Acme Academy", "tenant_id": tid})
    from app.config import settings
    monkeypatch.setattr(settings, "REDIS_URL", "")  # session lookups stay in local memory
    from app.services.tenant import entitlements
    monkeypatch.setattr(entitlements, "feature_enabled", lambda tid, f: True)
    rate_limit._BUCKETS.clear()
    return eng


@pytest.fixture
def recorder(monkeypatch):
    calls = []

    def make(name):
        async def act(cfg, ctx, tenant_id):
            calls.append({"step": name, "cfg": cfg, "call": dict(ctx.get("call") or {}), "lead": dict(ctx.get("lead") or {})})
            return "ok", name
        return act
    monkeypatch.setattr(actions, "ACTIONS", {k: make(k) for k in actions.ACTIONS})
    return calls


def _run(coro):
    return asyncio.run(coro)


def _flow(**trigger_cfg):
    return {
        "nodes": [
            {"id": "t", "type": "trigger.lead_webhook", "config": {}},
            {"id": "confirm", "type": "send.email", "config": {"to": "{{lead.email}}", "subject": "Hi", "body": "Thanks"}},
            {"id": "call", "type": "call.ai_call", "config": {}},
            {"id": "crm", "type": "crm.webhook", "config": {"url": "https://crm.example.com/hook", "auth_header": "Bearer s3cret"}},
            {"id": "sheet", "type": "sheets.append", "config": {"sheet_url": "https://docs.google.com/spreadsheets/d/abcdefghijklmnopqrstuvwxyz/edit"}},
            {"id": "wait", "type": "logic.wait", "config": {"minutes": 5}},
            {"id": "sorry", "type": "send.email", "config": {"to": "{{lead.email}}", "subject": "Missed you", "body": "x"}},
        ],
        "edges": [
            {"from": "t", "to": "confirm", "handle": "out"}, {"from": "t", "to": "call", "handle": "out"},
            {"from": "call", "to": "crm", "handle": "completed"}, {"from": "call", "to": "sheet", "handle": "completed"},
            {"from": "call", "to": "wait", "handle": "not_completed"}, {"from": "wait", "to": "sorry", "handle": "out"},
        ],
    }


LEAD = {"name": "Priya Sharma", "phone": "9876543210", "email": "priya@example.com", "course": "SFDC"}


def _start(tenant="t1", graph=None):
    wf = engine.create_workflow(tenant, "Lead flow", graph or _flow())
    row = engine._load(tenant, wf["workflow_id"])
    wf["_graph"] = engine._j(row[4], {})
    return wf, engine.start_run(wf, tenant, engine.lead_from_payload(LEAD))


def _status(run_id):
    return engine.get_run("t1", run_id)


# --------------------------------------------------------------------------- validation & secrets

@pytest.mark.parametrize("mutate,msg", [
    (lambda g: g["edges"].append({"from": "sorry", "to": "call", "handle": "out"}), "loop"),
    (lambda g: g["nodes"].append({"id": "t2", "type": "trigger.call_ended", "config": {}}), "exactly one trigger"),
    (lambda g: g["edges"].append({"from": "call", "to": "crm", "handle": "out"}), "not an output"),
    (lambda g: g["edges"].append({"from": "crm", "to": "t", "handle": "out"}), "into the trigger"),
    (lambda g: g["nodes"].append({"id": "x", "type": "shell.exec", "config": {}}), "Unknown step type"),
])
def test_invalid_graphs_are_rejected(mutate, msg):
    g = _flow()
    mutate(g)
    with pytest.raises(engine.GraphError, match=msg):
        engine.validate_graph(g)


def test_secrets_are_encrypted_masked_and_kept_when_unchanged(db):
    wf, _ = _start()
    stored = engine._j(engine._load("t1", wf["workflow_id"])[4], {})
    crm_node = next(n for n in stored["nodes"] if n["id"] == "crm")
    assert crm_node["config"]["auth_header"] and "s3cret" not in crm_node["config"]["auth_header"]
    shown = engine.get_workflow("t1", wf["workflow_id"])["graph"]
    assert next(n for n in shown["nodes"] if n["id"] == "crm")["config"]["auth_header"] == SECRET_MASK
    engine.update_workflow("t1", wf["workflow_id"], graph=shown)  # browser sends the mask back unchanged
    again = engine._j(engine._load("t1", wf["workflow_id"])[4], {})
    assert engine._decrypted_config(next(n for n in again["nodes"] if n["id"] == "crm"))["auth_header"] == "Bearer s3cret"


def test_cannot_enable_incomplete_workflow(db):
    g = _flow()
    g["nodes"][3]["config"]["url"] = ""
    wf = engine.create_workflow("t1", "x", g)
    with pytest.raises(engine.GraphError, match="Webhook URL"):
        engine.update_workflow("t1", wf["workflow_id"], enabled=True)


def test_other_tenants_cannot_see_workflows(db):
    wf, run_id = _start()
    assert engine.get_workflow("t2", wf["workflow_id"]) is None
    assert engine.get_run("t2", run_id) is None
    assert engine.delete_workflow("t2", wf["workflow_id"]) is False


def test_templates_are_valid():
    for tpl in templates():
        engine.validate_graph(tpl["graph"])


# --------------------------------------------------------------------------- execution

def test_completed_call_runs_crm_and_sheet_with_summary(db, recorder):
    _, run_id = _start()
    _run(engine.run_due_once())
    assert [c["step"] for c in recorder] == ["send.email"]          # confirmation went out right away
    assert _status(run_id)["status"] == "waiting"                   # parked on the AI call
    with db.connect() as conn:
        rid = conn.execute(text("SELECT request_id FROM crm_call_requests")).scalar()
        ctx = json.loads(conn.execute(text("SELECT lead_context FROM crm_call_requests")).scalar())
    assert ctx["source"] == "workflow"

    crm._update(rid, status="completed", result={"call_id": "sip_out_1", "summary": "Wants weekend batch",
                                                 "lead_temperature": "hot", "duration_seconds": 120})
    assert _status(run_id)["status"] == "running"
    _run(engine.run_due_once())
    steps = [c["step"] for c in recorder]
    assert sorted(steps[1:]) == ["crm.webhook", "sheets.append"]
    assert recorder[1]["call"]["summary"] == "Wants weekend batch" and recorder[1]["call"]["temperature"] == "hot"
    assert recorder[1]["cfg"]["auth_header"] == "Bearer s3cret"      # decrypted only at execution time
    run = _status(run_id)
    assert run["status"] == "completed"
    assert "sorry" not in {e["node"] for e in run["log"]}


def test_missed_call_waits_then_follows_up(db, recorder):
    _, run_id = _start()
    _run(engine.run_due_once())
    with db.connect() as conn:
        rid = conn.execute(text("SELECT request_id FROM crm_call_requests")).scalar()
    crm._update(rid, status="no_answer", last_error="No answer")
    _run(engine.run_due_once())
    run = _status(run_id)
    assert run["status"] == "running" and "sorry" not in [c["cfg"].get("subject") for c in recorder]
    assert datetime.fromisoformat(run["next_step_at"].rstrip("Z")) > datetime.utcnow() + timedelta(minutes=4)

    # Time passes: make the wait due
    past = (datetime.utcnow() - timedelta(seconds=1)).isoformat()
    with db.begin() as conn:
        pending = [dict(p, due=past) for p in json.loads(conn.execute(text("SELECT pending FROM workflow_runs")).scalar())]
        conn.execute(text("UPDATE workflow_runs SET pending = :p, next_run_at = :n"), {"p": json.dumps(pending), "n": datetime.utcnow() - timedelta(seconds=1)})
    _run(engine.run_due_once())
    assert recorder[-1]["cfg"]["subject"] == "Missed you"
    assert _status(run_id)["status"] == "completed"


def test_condition_routes_yes_and_no(db, recorder):
    g = {"nodes": [
        {"id": "t", "type": "trigger.call_ended", "config": {"min_duration_seconds": 0}},
        {"id": "c", "type": "logic.condition", "config": {"field": "call.temperature", "operator": "equals", "value": "hot"}},
        {"id": "yes", "type": "notify.slack", "config": {"webhook_url": "https://hooks.slack.com/x", "text": "hot"}},
        {"id": "no", "type": "send.email", "config": {"to": "a@b.co", "subject": "cold", "body": "x"}},
    ], "edges": [{"from": "t", "to": "c", "handle": "out"}, {"from": "c", "to": "yes", "handle": "yes"},
                 {"from": "c", "to": "no", "handle": "no"}]}
    wf = engine.create_workflow("t1", "inbound", g)
    wf["_graph"] = engine._j(engine._load("t1", wf["workflow_id"])[4], {})
    engine.start_run(wf, "t1", {"phone": "+919876543210"}, engine.call_from_result("completed", {"lead_temperature": "hot"}))
    engine.start_run(wf, "t1", {"phone": "+919876543211"}, engine.call_from_result("completed", {"lead_temperature": "cold"}))
    _run(engine.run_due_once())
    assert sorted(c["step"] for c in recorder) == ["notify.slack", "send.email"]


def test_lead_without_phone_takes_not_completed_branch(db, recorder):
    wf = engine.create_workflow("t1", "x", _flow())
    wf["_graph"] = engine._j(engine._load("t1", wf["workflow_id"])[4], {})
    run_id = engine.start_run(wf, "t1", engine.lead_from_payload({"name": "No Phone", "email": "np@example.com"}))
    _run(engine.run_due_once())
    run = _status(run_id)
    assert any(e["node"] == "call" and "No valid phone" in e["detail"] for e in run["log"])
    assert run["status"] == "running"  # now on the 5-minute wait of the Not completed branch


def test_inbound_call_trigger_respects_min_duration(db, recorder):
    g = {"nodes": [{"id": "t", "type": "trigger.call_ended", "config": {"min_duration_seconds": 30}},
                   {"id": "s", "type": "send.email", "config": {"to": "team@acme.in", "subject": "Call {{lead.phone}}", "body": "{{call.summary}}"}}],
         "edges": [{"from": "t", "to": "s", "handle": "out"}]}
    wf = engine.create_workflow("t1", "inbound", g)
    engine.update_workflow("t1", wf["workflow_id"], enabled=True)
    with db.begin() as conn:
        conn.execute(text("INSERT INTO calls VALUES ('c_short', 't1', '+919800000001', 8, :n, 0)"), {"n": datetime.utcnow()})
        conn.execute(text("INSERT INTO calls VALUES ('c_long', 't1', '+919800000002', 95, :n, 0)"), {"n": datetime.utcnow()})
    engine.on_inbound_call_ended("c_short", "t1", {"summary": "x"}, [], "completed")
    engine.on_inbound_call_ended("c_long", "t1", {"summary": "Asked about fees", "caller_sentiment": "Interested"}, [], "completed")
    engine.on_inbound_call_ended("sim_abc", "t1", {"summary": "x"}, [], "completed")
    _run(engine.run_due_once())
    assert len(recorder) == 1
    assert recorder[0]["lead"]["phone"] == "+919800000002" and recorder[0]["call"]["summary"] == "Asked about fees"


# --------------------------------------------------------------------------- webhook endpoint

def test_lead_webhook_requires_token_and_enabled_workflow(db, recorder, monkeypatch):
    from app.main import app
    client = TestClient(app)
    wf = engine.create_workflow("t1", "x", _flow())
    secret = engine.webhook_secret("t1", wf["workflow_id"])
    url = f"/api/v1/workflows/hook/{wf['workflow_id']}"
    assert client.post(url, json=LEAD).status_code == 401
    assert client.post(url + "?token=wrong", json=LEAD).status_code == 401
    assert client.post(url + f"?token={secret}", json=LEAD).status_code == 409  # still switched off
    engine.update_workflow("t1", wf["workflow_id"], enabled=True)
    r = client.post(url, json=LEAD, headers={"X-QwickCall-Token": secret})
    assert r.status_code == 202 and r.json()["accepted"] == 1
    assert client.post(url + f"?token={secret}", json={"hello": "world"}).status_code == 422
    other = client.get(f"/api/v1/workflows/{wf['workflow_id']}",
                       headers={"Authorization": f"Bearer {create_access_token({'sub': 't2', 'tenant_id': 't2', 'role': 'tenant'})}"})
    assert other.status_code == 404


# --------------------------------------------------------------------------- step safety

def test_templating_is_plain_substitution():
    ctx = {"lead": {"name": 'Ravi "R" <x>'}, "call": {"summary": "line1\nline2"}}
    assert actions.render("Hi {{lead.name}} {{ unknown.key }}!", ctx) == 'Hi Ravi "R" <x> !'
    assert json.loads('{"s": "%s"}' % actions.render("{{call.summary}} {{lead.name}}", ctx, json_safe=True))["s"].startswith("line1\nline2")
    assert actions.render("{{__class__}}", ctx) == ""


def test_webhook_step_blocks_internal_addresses():
    st, detail = asyncio.run(actions.crm_webhook({"url": "http://127.0.0.1:8001/admin"}, {}, "t1"))
    assert st == "error"
    st, detail = asyncio.run(actions.notify_slack({"webhook_url": "https://evil.example.com/x", "text": "x"}, {}, "t1"))
    assert st == "error" and "hooks.slack.com" in detail
