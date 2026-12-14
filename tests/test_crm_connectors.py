"""CRM connectors: presets, host guards, note text and the connect/write-back flow (CRM calls are stubbed)."""
import json

import httpx
import pytest

from app.services.integrations import connectors as cx
from app.services.integrations import crm


class _Resp:
    def __init__(self, status=200, data=None):
        self.status_code, self._data, self.text = status, data or {}, json.dumps(data or {})

    def json(self):
        return self._data


def test_presets_pick_record_id_per_crm():
    lsq = {"ProspectID": "abc-123", "FirstName": "Rahul", "Phone": "9876543210"}
    lead = crm.extract_lead(lsq, cx.mapping_for("leadsquared", lsq, {}))
    assert lead["external_id"] == "abc-123" and lead["phone"] == "+919876543210"

    pd = {"current": {"id": 42, "name": "Asha", "phone": [{"value": "9876500000", "primary": True}]}, "meta": {"id": 999}}
    lead = crm.extract_lead(pd, cx.mapping_for("pipedrive", pd, {}))
    assert lead["external_id"] == "42" and lead["name"] == "Asha"

    bx = {"event": "ONCRMLEADADD", "data[FIELDS][ID]": "77"}
    assert cx.mapping_for("bitrix24", bx, {})["external_id"] == "data[FIELDS][ID]"


def test_client_mapping_overrides_preset():
    p = {"lead_id": "1", "my_id": "Z-9", "phone": "9876543210"}
    assert crm.extract_lead(p, cx.mapping_for("zoho", p, {"external_id": "my_id"}))["external_id"] == "Z-9"


def test_hosts_are_limited_to_the_crms_own_domains():
    assert cx.LeadSquared()._base({"host": "api-in21.leadsquared.com"}) == "https://api-in21.leadsquared.com"
    for bad in ("https://evil.com", "https://leadsquared.com.evil.com", "http://api-in21.leadsquared.com", "https://127.0.0.1"):
        with pytest.raises(cx.ConnectorError):
            cx.LeadSquared()._base({"host": bad})
    assert cx.Freshsales()._base({"domain": "acme.myfreshworks.com"}) == "https://acme.myfreshworks.com/crm/sales/api"
    with pytest.raises(cx.ConnectorError):
        cx.Bitrix24()._base({"webhook_url": "https://acme.bitrix24.in/no-rest"})
    with pytest.raises(cx.ConnectorError):
        cx.Zoho()._api_domain({"api_domain": "https://zohoapis.in.attacker.io"})
    with pytest.raises(cx.ConnectorError):
        cx.Bitrix24()._base({"webhook_url": "https://acme.bitrix24.evil.io/rest/1/x/"})
    assert cx.Zoho()._api_domain({"api_domain": "https://www.zohoapis.in"}) == "https://www.zohoapis.in"


def test_note_text():
    req = {"status": "completed", "attempts": 1, "result": {"outcome": "completed", "duration_seconds": 90,
           "lead_temperature": "hot", "summary": "Wants the weekend batch.", "action_required": "Send fee details"}}
    t = cx.result_text(req, "call.completed")
    assert "hot" in t and "weekend batch" in t and "Send fee details" in t and "1.5 min" in t
    assert "not connected" in cx.result_text({"status": "failed", "attempts": 3, "last_error": "No answer"}, "call.failed")
    assert "<br>" in cx.result_text(req, "call.completed", html=True)


def test_connect_stores_encrypted_creds_and_write_back(monkeypatch):
    store = {}
    monkeypatch.setattr(crm, "get_crm_settings", lambda tid: {**crm.DEFAULT_SETTINGS, **store})
    monkeypatch.setattr(crm, "save_crm_settings", lambda tid, upd: store.update(upd) or store)
    calls = []

    def fake_get(url, **kw):
        calls.append(("GET", url, kw))
        return _Resp(200, {"data": {"company_name": "Acme"}})

    def fake_post(url, **kw):
        calls.append(("POST", url, kw))
        return _Resp(201, {"success": True})

    monkeypatch.setattr(httpx, "get", fake_get)
    monkeypatch.setattr(httpx, "post", fake_post)

    res = cx.connect("t1", "pipedrive", {"api_token": "tok_123", "junk": "ignored"})
    assert res["account"] == "Pipedrive (Acme)"
    saved = store["connectors"]["pipedrive"]
    assert "tok_123" not in json.dumps(saved)                      # encrypted at rest
    assert cx.creds_for(store, "pipedrive") == {"api_token": "tok_123"}
    state = cx.public_state(store)["pipedrive"]
    assert state["connected"] and "tok_123" not in json.dumps(state)
    assert "connectors" not in crm.public_settings(store)          # never returned by /crm/settings

    req = {"request_id": "crm_x", "tenant_id": "t1", "external_id": "42", "status": "completed", "attempts": 1,
           "result": {"summary": "Interested", "lead_temperature": "warm"}}
    monkeypatch.setattr(crm, "get_request", lambda rid, tid=None: req)
    updates = {}
    monkeypatch.setattr(crm, "_update", lambda rid, **f: updates.update(f))

    class _Conn:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, *a, **k):
            class R:
                def fetchone(self_inner): return (json.dumps({"source_crm": "pipedrive"}),)
            return R()

    monkeypatch.setattr("app.db.session.sync_engine.connect", lambda: _Conn())
    status = cx.push_result("crm_x", "call.completed")
    assert status == "Pipedrive: note added"
    note = [c for c in calls if c[0] == "POST" and c[1].endswith("/v1/notes")][-1]
    assert note[2]["json"]["person_id"] == 42 and "Interested" in note[2]["json"]["content"]
    assert updates["result"]["crm_write_back"] == "Pipedrive: note added"

    # Write-back off: nothing is sent
    cx.update("t1", "pipedrive", push_results=False)
    n = len(calls)
    assert cx.push_result("crm_x", "call.completed") is None and len(calls) == n


def test_bad_credentials_give_a_clear_message(monkeypatch):
    monkeypatch.setattr(crm, "get_crm_settings", lambda tid: dict(crm.DEFAULT_SETTINGS))
    monkeypatch.setattr(httpx, "get", lambda url, **kw: _Resp(401, {"error": "unauthorized"}))
    with pytest.raises(cx.ConnectorError, match="rejected the credentials"):
        cx.connect("t1", "hubspot", {"token": "bad"})
    with pytest.raises(cx.ConnectorError):
        cx.connect("t1", "salesforce", {})                         # webhook-only CRM
