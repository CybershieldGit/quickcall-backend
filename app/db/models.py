import uuid
from datetime import datetime
from sqlalchemy import (
    Column, String, Text, Boolean, Integer, DateTime, ForeignKey, Float
)
from sqlalchemy.dialects.postgresql import JSONB
from app.db.session import Base

class Reseller(Base):
    __tablename__ = "resellers"

    reseller_id = Column(String(64), primary_key=True, index=True)
    name = Column(String(255), nullable=False)
    company_name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=False, unique=True, index=True)
    password_hash = Column(String(255), nullable=True)
    api_key = Column(String(128), nullable=True, unique=True, index=True)
    status = Column(String(32), default="active")  # active | suspended
    wholesale_rate_per_min = Column(Float, default=3.00)  # INR / min cost charged by Owner
    wallet_balance = Column(Float, default=1000.0)  # INR prepaid credits
    branding = Column(JSONB, default=dict)  # {portal_title, logo_url, support_email}
    created_at = Column(DateTime, default=datetime.utcnow)

class AdminUser(Base):
    __tablename__ = "admin_users"

    admin_id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    email = Column(String(255), nullable=False, unique=True, index=True)
    password_hash = Column(String(255), nullable=False)
    name = Column(String(128), default="Platform Owner")
    role = Column(String(32), default="superadmin")
    created_at = Column(DateTime, default=datetime.utcnow)

class Tenant(Base):
    __tablename__ = "tenants"

    tenant_id = Column(String(64), primary_key=True, index=True)
    business_name = Column(String(255), nullable=False)
    email = Column(String(255), nullable=True)
    password_hash = Column(String(255), nullable=True)
    api_key = Column(String(128), nullable=True, unique=True, index=True)
    status = Column(String(32), default="active")
    plan = Column(String(64), default="starter")  # starter, growth, enterprise
    telephony_mode = Column(String(32), default="master_pool")  # master_pool | byoc
    reseller_id = Column(String(64), ForeignKey("resellers.reseller_id"), nullable=True, index=True)
    rate_per_min = Column(Float, default=5.00)  # Retail rate in INR charged to this tenant
    wallet_balance = Column(Float, default=500.0)  # Prepaid talktime balance in INR
    exotel_account_sid = Column(String(64), nullable=True)
    exotel_api_key = Column(String(128), nullable=True)
    exotel_api_token = Column(String(128), nullable=True)
    exotel_caller_id = Column(String(32), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

class PhoneNumberPool(Base):
    __tablename__ = "phone_number_pool"

    number = Column(String(32), primary_key=True, index=True)
    vendor = Column(String(32), default="rpdigital")
    sip_extension = Column(String(32), nullable=True)
    sip_password = Column(String(256), nullable=True)
    status = Column(String(32), default="available")  # available | assigned | reserved
    assigned_tenant_id = Column(String(64), nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

class Agent(Base):
    __tablename__ = "agents"

    agent_id = Column(String(64), primary_key=True, default=lambda: f"ag_{uuid.uuid4().hex[:12]}", index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    name = Column(String(128), nullable=False)
    role_title = Column(String(128), default="Admissions Counselor")
    persona = Column(Text, nullable=False)
    greeting = Column(Text, nullable=False)
    escalation_number = Column(String(32), nullable=True)
    voice_id = Column(String(64), default="default")
    language = Column(String(32), default="hi-IN")
    is_default = Column(Boolean, default=False)
    is_active = Column(Boolean, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

class TenantPhoneNumber(Base):
    __tablename__ = "tenant_phone_numbers"

    number = Column(String(32), primary_key=True, index=True)  # E.164 e.g. +917316902643
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    vendor = Column(String(32), default="rpdigital")
    sip_extension = Column(String(32), nullable=True)
    sip_password = Column(String(256), nullable=True)
    is_active = Column(Boolean, default=True)
    assigned_agent_id = Column(String(64), nullable=True, index=True)

class TenantConfig(Base):
    __tablename__ = "tenant_config"

    config_id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    version = Column(Integer, default=1)
    persona = Column(Text, nullable=False)
    business_rules = Column(JSONB, default=dict)
    escalation_number = Column(String(32), nullable=False)
    guardrail_topics = Column(JSONB, default=list)
    is_active = Column(Boolean, default=True)

class KnowledgeChunk(Base):
    __tablename__ = "knowledge_chunks"

    chunk_id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    source_doc = Column(String(255), nullable=False)
    chunk_text = Column(Text, nullable=False)
    embedding = Column(JSONB, nullable=True)  # Stored as float array in JSONB for universal compatibility

class Call(Base):
    __tablename__ = "calls"

    call_id = Column(String(64), primary_key=True, index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    agent_id = Column(String(64), nullable=True, index=True)
    caller_number = Column(String(32), nullable=True)
    start_time = Column(DateTime, default=datetime.utcnow)
    end_time = Column(DateTime, nullable=True)
    duration = Column(Float, default=0.0)
    outcome_tag = Column(String(64), default="completed")  # completed, transferred, escalation_failed_lead_captured, dropped
    transferred = Column(Boolean, default=False)
    # Executive Brief & Summarization fields
    summary = Column(Text, nullable=True)
    primary_concern = Column(String(255), nullable=True)
    caller_sentiment = Column(String(64), nullable=True)
    action_required = Column(Text, nullable=True)
    executive_notes = Column(Text, nullable=True)

class CallTranscript(Base):
    __tablename__ = "call_transcripts"

    transcript_id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    call_id = Column(String(64), ForeignKey("calls.call_id"), nullable=False, index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    turn_index = Column(Integer, nullable=False)
    speaker = Column(String(16), nullable=False)  # agent | caller
    text = Column(Text, nullable=False)
    timestamp = Column(DateTime, default=datetime.utcnow)

class Lead(Base):
    __tablename__ = "leads"

    lead_id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    call_id = Column(String(64), ForeignKey("calls.call_id"), nullable=True, index=True)
    name = Column(String(128), nullable=True)
    phone = Column(String(32), nullable=False)
    reason = Column(Text, nullable=True)
    status = Column(String(32), default="hot")  # hot, warm, cold, callback, converted
    captured_at = Column(DateTime, default=datetime.utcnow)

class BillingTransaction(Base):
    __tablename__ = "billing_transactions"

    transaction_id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    call_id = Column(String(64), ForeignKey("calls.call_id"), nullable=True, index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    reseller_id = Column(String(64), ForeignKey("resellers.reseller_id"), nullable=True, index=True)
    duration_seconds = Column(Float, default=0.0)
    billable_minutes = Column(Float, default=0.0)
    rate_per_min = Column(Float, default=0.0)
    wholesale_rate_per_min = Column(Float, default=0.0)
    client_charged = Column(Float, default=0.0)  # INR deducted from tenant
    reseller_cost = Column(Float, default=0.0)   # INR deducted from reseller
    reseller_profit = Column(Float, default=0.0) # INR profit kept by reseller
    owner_net_profit = Column(Float, default=0.0)# INR net platform profit
    notes = Column(String(255), nullable=True)
    timestamp = Column(DateTime, default=datetime.utcnow)


class CreditTransaction(Base):
    """Every change to a client's credits (1 credit = ₹1): recharges, top-ups, call charges, adjustments."""
    __tablename__ = "credit_transactions"

    txn_id = Column(String(64), primary_key=True, default=lambda: uuid.uuid4().hex)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    kind = Column(String(24), nullable=False)          # recharge, topup, call, adjustment, opening
    credits = Column(Float, nullable=False)            # + added, - used
    balance_after = Column(Float, nullable=False)
    call_id = Column(String(64), nullable=True, index=True)
    reference = Column(String(128), nullable=True)     # Razorpay payment id, etc.
    note = Column(String(255), nullable=True)
    actor = Column(String(128), nullable=True)         # who made the change (admin, partner, client, system)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class PasswordLink(Base):
    """A one-time email link that lets a client set their password: the welcome link when an admin or partner
    creates the account (no password is set for them), and the forgot-password link. Only a hash is stored."""
    __tablename__ = "password_links"

    token_hash = Column(String(64), primary_key=True)  # sha256 of the token in the link
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    purpose = Column(String(16), nullable=False)       # invite, reset
    expires_at = Column(DateTime, nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_by = Column(String(128), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class CreditOrder(Base):
    """A Razorpay order for an online credit recharge. Credits are added once, when it is paid."""
    __tablename__ = "credit_orders"

    order_id = Column(String(64), primary_key=True)    # Razorpay order id
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    amount_inr = Column(Float, nullable=False)
    status = Column(String(16), default="created")     # created, paid, failed
    payment_id = Column(String(64), nullable=True)
    created_by = Column(String(128), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    paid_at = Column(DateTime, nullable=True)


class CrmCallRequest(Base):
    """A call requested by a client's CRM via the CRM webhook; dialed by the CRM call worker."""
    __tablename__ = "crm_call_requests"

    request_id = Column(String(64), primary_key=True, default=lambda: f"crm_{uuid.uuid4().hex[:16]}", index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    external_id = Column(String(128), nullable=True, index=True)   # lead/record id in the client's CRM
    phone = Column(String(32), nullable=False, index=True)
    lead_name = Column(String(255), nullable=True)
    lead_context = Column(JSONB, default=dict)                      # name, email, interest, notes, extra CRM fields
    agent_id = Column(String(64), nullable=True)
    status = Column(String(32), default="queued", index=True)      # queued|dialing|in_progress|completed|no_answer|failed|cancelled
    attempts = Column(Integer, default=0)
    max_attempts = Column(Integer, default=3)
    next_attempt_at = Column(DateTime, default=datetime.utcnow, index=True)
    call_id = Column(String(64), nullable=True, index=True)
    last_error = Column(String(500), nullable=True)
    result = Column(JSONB, nullable=True)
    callback_status = Column(String(64), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class TenantEntitlement(Base):
    """Per-client plan + admin overrides for limits and features. No row = legacy (unlimited, pre-plans behaviour)."""
    __tablename__ = "tenant_entitlements"

    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), primary_key=True, index=True)
    plan = Column(String(32), nullable=False, default="starter")
    limits = Column(JSONB, default=dict)      # overrides, e.g. {"max_agents": 5}; null value = unlimited
    features = Column(JSONB, default=dict)    # overrides, e.g. {"crm_webhook": true}
    notes = Column(Text, nullable=True)
    updated_by = Column(String(255), nullable=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


class FeatureRequest(Base):
    """A client asking the platform admin to enable a feature or raise a limit."""
    __tablename__ = "feature_requests"

    request_id = Column(String(64), primary_key=True, default=lambda: f"fr_{uuid.uuid4().hex[:12]}", index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    feature = Column(String(64), nullable=False)       # feature key or limit key
    requested_value = Column(String(64), nullable=True)  # for limits, e.g. "5"
    note = Column(Text, nullable=True)
    status = Column(String(16), default="pending", index=True)  # pending | approved | rejected
    decided_by = Column(String(255), nullable=True)
    decided_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class Workflow(Base):
    """A client's automation: one trigger (new lead / call ended) followed by a graph of steps."""
    __tablename__ = "workflows"

    workflow_id = Column(String(64), primary_key=True, default=lambda: f"wf_{uuid.uuid4().hex[:16]}", index=True)
    tenant_id = Column(String(64), ForeignKey("tenants.tenant_id"), nullable=False, index=True)
    name = Column(String(120), nullable=False)
    enabled = Column(Boolean, default=False)
    trigger_type = Column(String(32), nullable=False, index=True)   # trigger.lead_webhook | trigger.call_ended
    graph = Column(JSONB, default=dict)                              # {"nodes": [...], "edges": [...]}, secrets encrypted
    webhook_secret = Column(String(256), nullable=True)              # encrypted; authenticates the lead webhook
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow)


class WorkflowRun(Base):
    """One execution of a workflow for one lead/call. The graph is snapshotted so later edits don't break it."""
    __tablename__ = "workflow_runs"

    run_id = Column(String(64), primary_key=True, default=lambda: f"run_{uuid.uuid4().hex[:16]}", index=True)
    workflow_id = Column(String(64), nullable=False, index=True)
    tenant_id = Column(String(64), nullable=False, index=True)
    status = Column(String(16), default="running", index=True)     # running | waiting | completed | failed
    is_test = Column(Boolean, default=False)
    graph = Column(JSONB, default=dict)
    context = Column(JSONB, default=dict)                            # lead, call, business
    pending = Column(JSONB, default=list)                            # [{"node": id, "due": iso, "wait_for": request_id}]
    log = Column(JSONB, default=list)                                # [{"t", "node", "label", "status", "detail"}]
    next_run_at = Column(DateTime, nullable=True, index=True)
    locked_until = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)
    updated_at = Column(DateTime, default=datetime.utcnow)


class WorkflowWait(Base):
    """A run paused on an AI call (crm_call_requests row) until that call reaches a final status."""
    __tablename__ = "workflow_waits"

    wait_id = Column(String(64), primary_key=True, default=lambda: f"ww_{uuid.uuid4().hex[:16]}")
    request_id = Column(String(64), nullable=False, index=True)
    run_id = Column(String(64), nullable=False, index=True)
    node_id = Column(String(64), nullable=False)
    outcome = Column(String(32), nullable=True)   # set when the call finishes: completed | no_answer | failed | cancelled
    result = Column(JSONB, nullable=True)         # call result (summary, temperature, transcript...)
    created_at = Column(DateTime, default=datetime.utcnow)
