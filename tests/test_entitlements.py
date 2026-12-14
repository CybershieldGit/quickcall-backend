"""Client plans, feature switches, limits, approval requests and the admin/client APIs."""
import os
import sys

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from fastapi import HTTPException
from app.services.tenant import entitlements as ent


@pytest.fixture
def db(monkeypatch):
    from sqlalchemy import create_engine, text
    from sqlalchemy.pool import StaticPool
    eng = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
    with eng.connect() as c:
        for ddl in [
            "CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, business_name TEXT, email TEXT, status TEXT, reseller_id TEXT, plan TEXT)",
            "CREATE TABLE tenant_entitlements (tenant_id TEXT PRIMARY KEY, plan TEXT, limits TEXT, features TEXT, notes TEXT, updated_by TEXT, updated_at TIMESTAMP)",
            "CREATE TABLE feature_requests (request_id TEXT PRIMARY KEY, tenant_id TEXT, feature TEXT, requested_value TEXT, note TEXT, status TEXT, decided_by TEXT, decided_at TIMESTAMP, created_at TIMESTAMP)",
            "CREATE TABLE agents (agent_id TEXT, tenant_id TEXT, is_active BOOLEAN)",
            "CREATE TABLE tenant_phone_numbers (number TEXT, tenant_id TEXT, is_active BOOLEAN)",
            "CREATE TABLE knowledge_chunks (chunk_id TEXT, tenant_id TEXT, source_doc TEXT)",
            "CREATE TABLE calls (call_id TEXT, tenant_id TEXT, start_time TIMESTAMP, duration REAL)",
        ]:
            c.execute(text(ddl))
        c.execute(text("INSERT INTO tenants VALUES ('acme','Acme Pvt Ltd','a@x.com','active',NULL,'starter'), ('old','Old Client','o@x.com','active',NULL,'starter')"))
        c.execute(text("INSERT INTO agents VALUES ('a1','acme',1)"))
        c.commit()
    monkeypatch.setattr(ent, "sync_engine", eng)
    monkeypatch.setattr(ent, "read_engine", eng)
    ent.invalidate()
    ent._ACTIVE.clear()
    yield eng
    ent.invalidate()


def test_existing_clients_are_legacy_and_unrestricted(db):
    e = ent.get_entitlements("old")
    assert e["plan"] == "legacy" and all(e["features"].values())
    assert all(v is None for v in e["limits"].values())
    ent.require_capacity("old", "max_agents", 500)        # no exception
    ent.require_feature("old", "byoc")


def test_plan_limits_and_feature_switches(db):
    e = ent.set_entitlements("acme", "starter", {}, {}, "admin@x")
    assert e["limits"]["max_agents"] == 1 and e["features"]["crm_webhook"] is False
    with pytest.raises(HTTPException) as ex:
        ent.require_capacity("acme", "max_agents", ent.count("acme", "max_agents"))
    assert ex.value.status_code == 403 and ex.value.headers["X-QwickCall-Error"] == "limit_reached" and "QwickCall team" in ex.value.detail
    with pytest.raises(HTTPException) as ex:
        ent.require_feature("acme", "crm_webhook")
    assert ex.value.headers["X-QwickCall-Error"] == "feature_not_enabled" and "Contact the QwickCall team" in ex.value.detail
    # admin overrides: more agents + CRM webhook on, on top of Starter
    e = ent.set_entitlements("acme", None, {"max_agents": 3}, {"crm_webhook": True}, "admin@x")
    assert e["plan"] == "starter" and e["limits"]["max_agents"] == 3 and e["features"]["crm_webhook"] is True
    ent.require_capacity("acme", "max_agents", 1)
    ent.require_feature("acme", "crm_webhook")


def test_overrides_equal_to_plan_are_not_stored(db):
    e = ent.set_entitlements("acme", "growth", {"max_agents": 3, "max_phone_numbers": 4}, {"crm_webhook": True}, "admin")
    assert e["overrides"] == {"limits": {"max_phone_numbers": 4}, "features": {}}


def test_unlimited_override(db):
    e = ent.set_entitlements("acme", "starter", {"max_agents": None}, {}, "admin")
    assert e["limits"]["max_agents"] is None
    ent.require_capacity("acme", "max_agents", 99)


def test_feature_request_approve_and_limit_request(db):
    ent.set_entitlements("acme", "starter", {}, {}, "admin")
    r = ent.create_request("acme", "crm_webhook", "Need HubSpot", None)
    assert ent.create_request("acme", "crm_webhook", "again", None)["duplicate"] is True
    pending = ent.list_requests(status="pending")
    assert len(pending) == 1 and pending[0]["business_name"] == "Acme Pvt Ltd" and pending[0]["label"] == "CRM webhook"
    ent.decide_request(r["request_id"], True, "admin@x")
    assert ent.get_entitlements("acme")["features"]["crm_webhook"] is True
    lr = ent.create_request("acme", "max_agents", "Hiring", "4")
    ent.decide_request(lr["request_id"], True, "admin@x")
    assert ent.get_entitlements("acme")["limits"]["max_agents"] == 4
    rr = ent.create_request("acme", "byoc", None, None)
    ent.decide_request(rr["request_id"], False, "admin@x")
    assert ent.get_entitlements("acme")["features"]["byoc"] is False
    with pytest.raises(HTTPException):
        ent.decide_request(rr["request_id"], True, "admin@x")      # already decided
    with pytest.raises(HTTPException):
        ent.create_request("acme", "teleport", None, None)          # unknown feature


def test_simultaneous_call_limit(db):
    ent.set_entitlements("acme", "trial", {}, {}, "admin")         # 1 simultaneous call
    assert ent.call_started("acme", "c1") is True
    assert ent.call_started("acme", "c2") is False
    ent.call_ended("acme", "c1")
    assert ent.call_started("acme", "c2") is True
    assert ent.call_started("old", "x1") and ent.call_started("old", "x2")   # legacy: unlimited


def test_api_auth_boundaries_and_pages(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.v1.portals import entitlements_router as er
    from app.core.auth import create_access_token
    monkeypatch.setattr(er, "sync_engine", db)
    app = FastAPI(); app.include_router(er.admin_router); app.include_router(er.tenant_router)
    c = TestClient(app)
    admin = {"Authorization": "Bearer " + create_access_token({"sub": "admin_root", "email": "boss@x", "role": "superadmin"})}
    client = {"Authorization": "Bearer " + create_access_token({"sub": "acme", "tenant_id": "acme", "role": "tenant"})}
    monkeypatch.setattr(ent, "ensure_tables", lambda: None)

    assert c.get("/api/v1/admin/entitlements", headers=client).status_code == 401          # clients can't reach admin
    r = c.put("/api/v1/admin/entitlements/acme", headers=admin, json={"plan": "growth", "limits": {"max_agents": 5}, "features": {"byoc": True}})
    assert r.status_code == 200 and r.json()["limits"]["max_agents"] == 5 and r.json()["updated_by"] == "boss@x"
    assert c.put("/api/v1/admin/entitlements/acme", headers=admin, json={"plan": "platinum"}).status_code == 400
    assert c.put("/api/v1/admin/entitlements/ghost", headers=admin, json={"plan": "growth"}).status_code == 404

    mine = c.get("/api/v1/tenant/entitlements", headers=client).json()
    assert mine["plan"] == "growth" and mine["features"]["byoc"] is True and mine["usage"]["max_agents"] == 1
    assert c.get("/api/v1/tenant/entitlements?tenant_id=old", headers=client).status_code == 403   # can't read others
    rq = c.post("/api/v1/tenant/feature-requests", headers=client, json={"feature": "whatsapp_bot", "note": "pls"})
    assert rq.status_code == 200
    lst = c.get("/api/v1/admin/feature-requests", headers=admin).json()["requests"]
    assert lst[0]["feature"] == "whatsapp_bot"
    assert c.post(f"/api/v1/admin/feature-requests/{lst[0]['request_id']}/approve", headers=admin, json={}).status_code == 200
    assert c.get("/api/v1/tenant/entitlements", headers=client).json()["features"]["whatsapp_bot"] is True

    import app.main as main
    tc = TestClient(main.app)
    for path in ("/portal/integrations", "/admin/features"):
        page = tc.get(path)
        assert page.status_code == 200 and "<title>" in page.text


def test_admin_controls_one_feature_across_clients(db, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from app.api.v1.portals import entitlements_router as er
    from app.core.auth import create_access_token
    monkeypatch.setattr(er, "sync_engine", db)
    monkeypatch.setattr(ent, "ensure_tables", lambda: None)
    app = FastAPI(); app.include_router(er.admin_router)
    c = TestClient(app)
    admin = {"Authorization": "Bearer " + create_access_token({"sub": "admin_root", "role": "superadmin"})}
    ent.set_entitlements("acme", "starter", {}, {}, "admin")
    view = c.get("/api/v1/admin/entitlements/feature/crm_webhook", headers=admin).json()
    state = {x["tenant_id"]: (x["enabled"], x["source"]) for x in view["clients"]}
    assert state["acme"] == (False, "plan") and state["old"] == (True, "plan")
    assert c.post("/api/v1/admin/entitlements/feature/crm_webhook", headers=admin, json={"tenant_ids": ["acme", "old"], "value": False}).json()["updated"] == 2
    state = {x["tenant_id"]: (x["enabled"], x["source"]) for x in c.get("/api/v1/admin/entitlements/feature/crm_webhook", headers=admin).json()["clients"]}
    assert state == {"acme": (False, "plan"), "old": (False, "custom")}
    c.post("/api/v1/admin/entitlements/feature/crm_webhook", headers=admin, json={"tenant_ids": ["acme"], "value": True})
    assert ent.get_entitlements("acme")["features"]["crm_webhook"] is True
    c.post("/api/v1/admin/entitlements/feature/crm_webhook", headers=admin, json={"tenant_ids": ["acme"], "value": None})
    assert ent.get_entitlements("acme")["features"]["crm_webhook"] is False
    assert c.get("/api/v1/admin/entitlements/feature/teleport", headers=admin).status_code == 404
