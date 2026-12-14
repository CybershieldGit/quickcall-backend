"""
Regression tests for the pre-UAT handover audit fixes (Nov 2026).
None of these need an external database: billing and sign-up run against throwaway SQLite files,
and the HTTP checks stop at the auth / validation layer before any database access.
"""
import os
import sys
from datetime import datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.config import settings  # noqa: E402
from app.core import auth as auth_module  # noqa: E402
from app.core import rate_limit  # noqa: E402
from app.core.auth import create_access_token  # noqa: E402
from app.main import app  # noqa: E402

client = TestClient(app)


def _bearer(payload):
    return {"Authorization": f"Bearer {create_access_token(payload)}"}


@pytest.fixture(autouse=True)
def _fresh_rate_limits():
    rate_limit._BUCKETS.clear()
    yield
    rate_limit._BUCKETS.clear()


# --------------------------------------------------------------------------- 1. Exotel alias routes

@pytest.mark.parametrize("path", ["/voicebot-connect", "/api/v1/voicebot-connect", "/passthru", "/api/v1/passthru"])
def test_legacy_exotel_aliases_require_token_and_never_leak_it(path, monkeypatch):
    monkeypatch.setattr(settings, "EXOTEL_WEBHOOK_TOKEN", "uat_secret_token_value")
    r = client.get(f"{path}?CallSid=x&From=9999999999&To=8888888888")
    assert r.status_code == 403
    assert "uat_secret_token_value" not in r.text

    if "passthru" in path:  # passthru only reads in-memory sessions; voicebot-connect would query the DB
        ok = client.get(f"{path}?CallSid=x&From=9999999999&To=8888888888&token=uat_secret_token_value")
        assert ok.status_code != 403


# --------------------------------------------------------------------------- 2. Self sign-up

_SIGNUP_SCHEMA = [
    """CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, business_name TEXT, email TEXT, password_hash TEXT, api_key TEXT,
                             plan TEXT, telephony_mode TEXT, status TEXT, rate_per_min REAL, wallet_balance REAL)""",
    """CREATE TABLE tenant_config (config_id TEXT PRIMARY KEY, tenant_id TEXT, version INTEGER, persona TEXT,
                                   business_rules TEXT, escalation_number TEXT, is_active BOOLEAN)""",
    """CREATE TABLE tenant_phone_numbers (number TEXT PRIMARY KEY, tenant_id TEXT, vendor TEXT, is_active BOOLEAN)""",
    """CREATE TABLE phone_number_pool (number TEXT PRIMARY KEY, vendor TEXT, status TEXT, assigned_tenant_id TEXT)""",
]


def test_self_signup_is_trial_with_empty_wallet_even_if_enterprise_requested(tmp_path, monkeypatch):
    from app.api.v1.portals import tenant_portal
    engine = create_engine(f"sqlite:///{tmp_path / 'signup.db'}")
    with engine.begin() as conn:
        for stmt in _SIGNUP_SCHEMA:
            conn.execute(text(stmt))
    plans = []
    monkeypatch.setattr(tenant_portal, "sync_engine", engine)
    monkeypatch.setattr(tenant_portal, "read_engine", engine)
    monkeypatch.setattr(tenant_portal.ent, "assign_plan_for_new_tenant", lambda tid, plan, **kw: plans.append(plan))

    r = client.post("/api/v1/tenant/register", json={
        "business_name": "UAT Clinic", "email": "uat-clinic@example.com", "password": "Str0ng-Passw0rd!",
        "plan": "enterprise", "telephony_mode": "byoc",
    })
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["plan"] == "trial" and body["telephony_mode"] == "master_pool"
    assert plans == ["trial"]
    with engine.connect() as conn:
        plan, mode, wallet, rate = conn.execute(
            text("SELECT plan, telephony_mode, wallet_balance, rate_per_min FROM tenants WHERE tenant_id = :t"),
            {"t": body["tenant_id"]}).fetchone()
    assert (plan, mode, wallet) == ("trial", "master_pool", 0.0)
    assert rate == settings.DEFAULT_DIRECT_RETAIL_RATE_PER_MIN


# --------------------------------------------------------------------------- 3. CRM webhook tenant scope

def test_reseller_cannot_queue_crm_calls_for_a_tenant_it_does_not_own(tmp_path, monkeypatch):
    from app.api.v1.integrations import crm_router
    engine = create_engine(f"sqlite:///{tmp_path / 'crm.db'}")
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, reseller_id TEXT)"))
        conn.execute(text("INSERT INTO tenants VALUES ('someone_elses_client', 'res_other')"))
    monkeypatch.setattr(auth_module, "sync_engine", engine)
    monkeypatch.setattr(auth_module, "read_engine", engine)
    monkeypatch.setattr(crm_router.crm, "verify_webhook_token", lambda tid, tok: False)
    queued = []
    monkeypatch.setattr(crm_router.crm, "enqueue_lead", lambda *a, **kw: queued.append(a))

    r = client.post("/api/v1/crm/webhook/someone_elses_client", json={"phone": "+919876543210"},
                    headers=_bearer({"sub": "res_mine", "reseller_id": "res_mine", "role": "reseller"}))
    assert r.status_code == 401
    assert queued == []


# --------------------------------------------------------------------------- 4. Public TTS preview

def test_preview_tts_caps_text_and_rate_limits(monkeypatch):
    from app.services.ai import tts_engine
    calls = []

    async def fake_preview(**kw):
        calls.append(kw)
        return b"RIFF-fake-wav"

    monkeypatch.setattr(tts_engine, "preview_voice_speech", fake_preview)
    long = client.get("/api/sim/preview-tts", params={"text": "x" * 301})
    assert long.status_code == 400 and calls == []

    limit = 20 if settings.IS_PRODUCTION else 120  # the endpoint's per-IP limit for this environment
    codes = [client.get("/api/sim/preview-tts", params={"text": "Hello"}).status_code for _ in range(limit + 1)]
    assert codes[:limit] == [200] * limit
    assert codes[limit] == 429


# --------------------------------------------------------------------------- 5 & 8. Billing

_BILLING_SCHEMA = [
    """CREATE TABLE tenants (tenant_id TEXT PRIMARY KEY, reseller_id TEXT, rate_per_min REAL, wallet_balance REAL)""",
    """CREATE TABLE resellers (reseller_id TEXT PRIMARY KEY, wholesale_rate_per_min REAL, wallet_balance REAL)""",
    """CREATE TABLE calls (call_id TEXT PRIMARY KEY, tenant_id TEXT, start_time TIMESTAMP, end_time TIMESTAMP,
                           duration REAL, outcome_tag TEXT, transferred BOOLEAN)""",
    """CREATE TABLE billing_transactions (transaction_id TEXT PRIMARY KEY, call_id TEXT, tenant_id TEXT, reseller_id TEXT,
                           duration_seconds REAL, billable_minutes REAL, rate_per_min REAL, wholesale_rate_per_min REAL,
                           client_charged REAL, reseller_cost REAL, reseller_profit REAL, owner_net_profit REAL,
                           notes TEXT, timestamp TIMESTAMP)""",
    """CREATE TABLE credit_transactions (txn_id TEXT PRIMARY KEY, tenant_id TEXT, kind TEXT, credits REAL, balance_after REAL,
                           call_id TEXT, reference TEXT, note TEXT, actor TEXT, created_at TIMESTAMP)""",
]


def _billing_db(tmp_path, monkeypatch, call_id):
    from app.services.telemetry import call_logger, summarizer
    engine = create_engine(f"sqlite:///{tmp_path / 'billing.db'}")
    with engine.begin() as conn:
        for stmt in _BILLING_SCHEMA:
            conn.execute(text(stmt))
        conn.execute(text("INSERT INTO tenants VALUES ('t1', NULL, 5.0, 100.0)"))
        conn.execute(text("INSERT INTO calls (call_id, tenant_id, start_time) VALUES (:c, 't1', :st)"),
                     {"c": call_id, "st": datetime.utcnow() - timedelta(minutes=2)})
    monkeypatch.setattr(call_logger, "sync_engine", engine)
    monkeypatch.setattr(call_logger, "submit_bg_db", lambda fn, *a, **kw: fn())
    monkeypatch.setattr(call_logger, "log_raw_operational_cost", lambda *a, **kw: None)
    monkeypatch.setattr(summarizer, "schedule_executive_summary", lambda *a, **kw: None)
    return call_logger, engine


def test_simulator_session_is_recorded_but_never_charged(tmp_path, monkeypatch):
    call_logger, engine = _billing_db(tmp_path, monkeypatch, "sim_0123456789abcdef")
    call_logger.log_call_end("sim_0123456789abcdef", "completed_graceful_exit", False)
    with engine.connect() as conn:
        ended = conn.execute(text("SELECT end_time FROM calls WHERE call_id = 'sim_0123456789abcdef'")).scalar()
        txs = conn.execute(text("SELECT COUNT(*) FROM billing_transactions")).scalar()
        wallet = conn.execute(text("SELECT wallet_balance FROM tenants WHERE tenant_id = 't1'")).scalar()
    assert ended is not None
    assert txs == 0 and wallet == 100.0


def test_failed_charge_leaves_call_open_for_retry_instead_of_unbilled(tmp_path, monkeypatch):
    call_logger, engine = _billing_db(tmp_path, monkeypatch, "c_real")
    with engine.begin() as conn:
        conn.execute(text("DROP TABLE billing_transactions"))  # make the billing insert fail mid-settlement
    call_logger.log_call_end("c_real", "completed", False)
    with engine.connect() as conn:
        ended = conn.execute(text("SELECT end_time FROM calls WHERE call_id = 'c_real'")).scalar()
        wallet = conn.execute(text("SELECT wallet_balance FROM tenants WHERE tenant_id = 't1'")).scalar()
    assert ended is None, "end_time must roll back with the failed charge so a later call-end path can bill it"
    assert wallet == 100.0

    with engine.begin() as conn:
        conn.execute(text(_BILLING_SCHEMA[3]))
    call_logger.log_call_end("c_real", "completed", False)
    with engine.connect() as conn:
        txs = conn.execute(text("SELECT COUNT(*) FROM billing_transactions WHERE call_id = 'c_real'")).scalar()
        wallet = conn.execute(text("SELECT wallet_balance FROM tenants WHERE tenant_id = 't1'")).scalar()
    assert txs == 1 and wallet < 100.0


# --------------------------------------------------------------------------- 10. WhatsApp routing

def _meta_message(business_number):
    return {"entry": [{"changes": [{"value": {
        "metadata": {"display_phone_number": business_number, "phone_number_id": "123"},
        "messages": [{"from": "919876543210", "type": "text", "text": {"body": "fees?"}}],
    }}]}]}


def test_whatsapp_message_goes_to_the_tenant_owning_the_business_number(monkeypatch):
    from app.api.v1.chat import whatsapp_webhook as wa
    from app.services.tenant import tenant_service
    monkeypatch.setattr(settings, "WHATSAPP_PROVIDER", "mock")
    monkeypatch.setattr(settings, "IS_PRODUCTION", False)
    monkeypatch.setattr(settings, "DEFAULT_TENANT_ID", "")
    monkeypatch.setattr(tenant_service, "resolve_did_route",
                        lambda num: ("clinic_tenant", None) if num == "+918000000001" else ("", None))
    seen = []

    async def fake_reply(from_number, user_text, tenant_id):
        seen.append(tenant_id)

    monkeypatch.setattr(wa, "_process_and_reply_whatsapp", fake_reply)
    assert client.post("/api/v1/whatsapp/webhook", json=_meta_message("918000000001")).status_code == 200
    assert client.post("/api/v1/whatsapp/webhook", json=_meta_message("917777777777")).status_code == 200
    assert seen == ["clinic_tenant"], "unknown business numbers must be ignored, not sent to a pilot tenant"


# --------------------------------------------------------------------------- 11. Public chat tenant

def test_public_chat_without_tenant_is_rejected_when_no_default_tenant(monkeypatch):
    monkeypatch.setattr(settings, "DEFAULT_TENANT_ID", "")
    r = client.post("/api/v1/chat/start", json={"language": "en-IN"})
    assert r.status_code == 400


# --------------------------------------------------------------------------- Active calls list

def test_active_calls_lists_only_phone_calls(monkeypatch):
    from app.core.session_store import save_session, delete_session
    monkeypatch.setattr(settings, "REDIS_URL", "")  # keep sessions in local memory only
    ids = ["uat_real_call_1", "sim_aaaaaaaaaaaaaaaa", "chat_bbbb", "wa_919876543210", "+919876543210"]
    for cid in ids:
        save_session(cid, {"tenant_id": "t_uat", "state": "MAIN_LOOP"})
    try:
        r = client.get("/api/call/active-calls", params={"tenant_id": "t_uat"},
                       headers=_bearer({"sub": "admin", "role": "superadmin"}))
        assert r.status_code == 200
        assert [c["call_id"] for c in r.json()["calls"]] == ["uat_real_call_1"]
    finally:
        for cid in ids:
            delete_session(cid)
