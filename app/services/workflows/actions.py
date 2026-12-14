"""
Workflow step implementations (everything except "Call the lead" and "Wait", which the engine handles because
they pause the run). Each action returns (status, detail): status is "ok", "error" or "skipped".
"""
import json
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import httpx

from app.config import settings

Result = Tuple[str, str]
_VAR_RE = re.compile(r"\{\{\s*([\w.]+)\s*\}\}")
_EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[A-Za-z]{2,}$")
_LSQ_HOST_RE = re.compile(r"^api[\w-]*\.leadsquared\.com$")
_SHEET_ID_RE = re.compile(r"/spreadsheets/d/([A-Za-z0-9_-]{20,})")
IST = timezone(timedelta(hours=5, minutes=30))
MAX_RECIPIENTS = 10
HTTP_TIMEOUT = 12.0


# ----------------------------------------------------------------------------------------------- templating

def lookup(ctx: Dict[str, Any], path: str) -> Any:
    cur: Any = ctx
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return ""
    return "" if cur is None else cur


def _as_text(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False, default=str)
    return str(value)


def render(template: Optional[str], ctx: Dict[str, Any], json_safe: bool = False) -> str:
    """Replaces {{lead.name}}-style placeholders. Unknown placeholders become empty. Never evaluates code."""
    def sub(m):
        text = _as_text(lookup(ctx, m.group(1)))
        return json.dumps(text, ensure_ascii=False)[1:-1] if json_safe else text
    return _VAR_RE.sub(sub, template or "")


def evaluate_condition(cfg: Dict[str, Any], ctx: Dict[str, Any]) -> bool:
    actual = _as_text(lookup(ctx, cfg.get("field") or "")).strip()
    expected = render(str(cfg.get("value") or ""), ctx).strip()
    op = cfg.get("operator") or "equals"
    a, e = actual.lower(), expected.lower()
    if op == "equals":
        return a == e
    if op == "not_equals":
        return a != e
    if op == "contains":
        return bool(e) and e in a
    if op == "not_contains":
        return not e or e not in a
    if op == "is_empty":
        return a == ""
    if op == "is_not_empty":
        return a != ""
    if op in ("greater_than", "less_than"):
        try:
            x, y = float(actual), float(expected)
        except ValueError:
            return False
        return x > y if op == "greater_than" else x < y
    return False


def _recipients(raw: str, kind: str) -> List[str]:
    out = []
    for part in re.split(r"[,;\n]", raw or ""):
        p = part.strip()
        if not p:
            continue
        if kind == "email":
            if _EMAIL_RE.match(p):
                out.append(p)
        else:
            from app.services.integrations.crm import normalize_phone
            ph = normalize_phone(p)
            if ph:
                out.append(ph)
    return list(dict.fromkeys(out))[:MAX_RECIPIENTS]


def full_payload(ctx: Dict[str, Any], event: str = "workflow.step") -> Dict[str, Any]:
    return {"event": event, "lead": ctx.get("lead", {}), "call": ctx.get("call", {}),
            "business": ctx.get("business", {}), "workflow": ctx.get("workflow", {}), "sent_at": datetime.utcnow().isoformat() + "Z"}


# ----------------------------------------------------------------------------------------------- messages

async def send_email(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    from app.services.messaging.brochure_service import send_email_message
    to = _recipients(render(cfg.get("to"), ctx), "email")
    if not to:
        return "skipped", "No valid email address (is {{lead.email}} empty?)"
    subject = render(cfg.get("subject"), ctx)[:200]
    body = render(cfg.get("body"), ctx)[:20000]
    results = []
    for addr in to:
        res = await send_email_message(addr, subject, body, tenant_id=tenant_id) or {}
        results.append((addr, res.get("status"), res.get("provider"), res.get("error")))
    failed = [r for r in results if r[1] != "delivered"]
    mock = [r for r in results if r[2] == "mock"]
    if failed:
        return "error", "; ".join(f"{a}: {e or s}" for a, s, _, e in failed)[:400]
    if mock:
        return "ok", f"Email provider is in mock mode: nothing was really sent to {', '.join(a for a, *_ in mock)}"
    return "ok", f"Emailed {', '.join(a for a, *_ in results)}"


async def _meta_template(to: str, name: str, lang: str, params: List[str]) -> Dict[str, Any]:
    url = f"https://graph.facebook.com/v18.0/{settings.WHATSAPP_PHONE_NUMBER_ID}/messages"
    template: Dict[str, Any] = {"name": name, "language": {"code": lang or "en"}}
    if params:
        template["components"] = [{"type": "body", "parameters": [{"type": "text", "text": p[:1000] or "-"} for p in params]}]
    payload = {"messaging_product": "whatsapp", "to": to.lstrip("+"), "type": "template", "template": template}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        r = await client.post(url, json=payload, headers={"Authorization": f"Bearer {settings.WHATSAPP_META_TOKEN}"})
    if r.status_code < 300:
        return {"status": "delivered"}
    return {"status": "failed", "error": f"Meta {r.status_code}: {r.text[:200]}"}


async def send_whatsapp(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    from app.services.messaging.brochure_service import send_whatsapp_message
    to = _recipients(render(cfg.get("to"), ctx), "phone")
    if not to:
        return "skipped", "No valid phone number"
    provider = (settings.WHATSAPP_PROVIDER or "mock").lower()
    template = (cfg.get("template_name") or "").strip()
    text = render(cfg.get("text"), ctx).strip()[:4000]
    if not template and not text:
        return "error", "Set an approved template name or a message"
    sent, errors = [], []
    for num in to:
        if template:
            if provider == "mock":
                sent.append(num)
                continue
            if provider != "meta" or not (settings.WHATSAPP_META_TOKEN and settings.WHATSAPP_PHONE_NUMBER_ID):
                errors.append(f"{num}: WhatsApp templates need the Meta WhatsApp provider")
                continue
            params = [render(line, ctx).strip() for line in (cfg.get("template_params") or "").splitlines() if line.strip()]
            res = await _meta_template(num, template, cfg.get("template_language") or "en", params)
        else:
            res = await send_whatsapp_message(num, text, tenant_id=tenant_id) or {}
        if res.get("status") == "delivered":
            sent.append(num)
        else:
            errors.append(f"{num}: {res.get('error') or res.get('status')}")
    if errors:
        return "error", "; ".join(errors)[:400]
    if provider == "mock":
        return "ok", f"WhatsApp provider is in mock mode: nothing was really sent to {', '.join(sent)}"
    return "ok", f"WhatsApp sent to {', '.join(sent)}"


async def notify_slack(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    url = (cfg.get("webhook_url") or "").strip()
    if not url.startswith("https://hooks.slack.com/"):
        return "error", "Slack webhook URL must start with https://hooks.slack.com/"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=False) as client:
        r = await client.post(url, json={"text": render(cfg.get("text"), ctx)[:3500]})
    return ("ok", "Posted to Slack") if r.status_code < 300 else ("error", f"Slack {r.status_code}: {r.text[:200]}")


# ----------------------------------------------------------------------------------------------- CRM

async def crm_webhook(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    import asyncio
    from app.services.integrations.crm import is_safe_callback_url
    url = (cfg.get("url") or "").strip()
    ok, why = await asyncio.to_thread(is_safe_callback_url, url)
    if not ok:
        return "error", why
    template = (cfg.get("body") or "").strip()
    if template:
        try:
            body = json.loads(render(template, ctx, json_safe=True))
        except ValueError as e:
            return "error", f"JSON body is not valid JSON after filling in values: {e}"
    else:
        body = full_payload(ctx, "lead.updated")
    headers = {"Content-Type": "application/json", "User-Agent": "QwickCall-Workflows/1.0"}
    if cfg.get("auth_header"):
        headers["Authorization"] = cfg["auth_header"].strip()
    method = (cfg.get("method") or "POST").upper()
    if method not in ("POST", "PUT", "PATCH"):
        method = "POST"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT, follow_redirects=False) as client:
        r = await client.request(method, url, json=body, headers=headers)
    if 200 <= r.status_code < 300:
        return "ok", f"{method} {url} → {r.status_code}"
    return "error", f"{method} {url} → {r.status_code}: {r.text[:200]}"


def _split_name(name: str) -> Tuple[str, str]:
    parts = (name or "").strip().split()
    return (parts[0] if parts else "", " ".join(parts[1:]))


def _summary_note(ctx: Dict[str, Any]) -> str:
    call = ctx.get("call") or {}
    lines = [f"QwickCall AI call: {call.get('status') or 'not called'}"]
    for label, key in (("Temperature", "temperature"), ("Summary", "summary"), ("Main question", "concern"),
                       ("Next step", "next_step"), ("Duration (s)", "duration_seconds")):
        if call.get(key) not in (None, ""):
            lines.append(f"{label}: {call[key]}")
    lead = ctx.get("lead") or {}
    if lead.get("interest"):
        lines.append(f"Enquired about: {lead['interest']}")
    return "\n".join(lines)


async def crm_hubspot(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    token = (cfg.get("token") or "").strip()
    if not token:
        return "error", "HubSpot token missing"
    lead = ctx.get("lead") or {}
    first, last = _split_name(lead.get("name") or "")
    props = {k: v for k, v in {"firstname": first, "lastname": last, "phone": lead.get("phone"),
                               "email": lead.get("email")}.items() if v}
    if not (props.get("email") or props.get("phone")):
        return "skipped", "Lead has no email or phone"
    h = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    base = "https://api.hubapi.com/crm/v3/objects"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        if props.get("email"):
            r = await client.post(f"{base}/contacts/batch/upsert", headers=h,
                                  json={"inputs": [{"idProperty": "email", "id": props["email"], "properties": props}]})
            if r.status_code >= 300:
                return "error", f"HubSpot contact {r.status_code}: {r.text[:200]}"
            contact_id = (r.json().get("results") or [{}])[0].get("id")
        else:
            r = await client.post(f"{base}/contacts", headers=h, json={"properties": props})
            if r.status_code >= 300:
                return "error", f"HubSpot contact {r.status_code}: {r.text[:200]}"
            contact_id = r.json().get("id")
        note = {"properties": {"hs_timestamp": datetime.utcnow().isoformat() + "Z", "hs_note_body": _summary_note(ctx)},
                "associations": [{"to": {"id": contact_id}, "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 202}]}]}
        n = await client.post(f"{base}/notes", headers=h, json=note)
    if n.status_code >= 300:
        return "error", f"Contact {contact_id} saved, but the note failed ({n.status_code}): {n.text[:160]}"
    return "ok", f"HubSpot contact {contact_id} updated with call note"


async def crm_leadsquared(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    host = (cfg.get("host") or "").strip().lower().replace("https://", "").strip("/")
    if not _LSQ_HOST_RE.match(host):
        return "error", "API host must look like api-in21.leadsquared.com"
    if not (cfg.get("access_key") and cfg.get("secret_key")):
        return "error", "Access key and secret key are required"
    lead = ctx.get("lead") or {}
    first, last = _split_name(lead.get("name") or "")
    attrs = {"FirstName": first, "LastName": last, "EmailAddress": lead.get("email"), "Phone": lead.get("phone"),
             "Source": cfg.get("source") or "QwickCall AI"}
    notes_field = (cfg.get("notes_field") or "").strip()
    if notes_field:
        attrs[notes_field] = _summary_note(ctx)[:1900]
    body = [{"Attribute": k, "Value": str(v)} for k, v in attrs.items() if v]
    if not lead.get("email"):
        if not lead.get("phone"):
            return "skipped", "Lead has no email or phone"
        body.append({"Attribute": "SearchBy", "Value": "Phone"})
    url = f"https://{host}/v2/LeadManagement.svc/Lead.Capture"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        r = await client.post(url, params={"accessKey": cfg["access_key"], "secretKey": cfg["secret_key"]}, json=body)
    if r.status_code < 300:
        return "ok", "LeadSquared lead saved"
    return "error", f"LeadSquared {r.status_code}: {r.text[:200]}"


# ----------------------------------------------------------------------------------------------- Google Sheets

_GTOKEN: Dict[str, Any] = {}
_GLOCK = threading.Lock()


def _service_account() -> Optional[Dict[str, Any]]:
    raw = (settings.GOOGLE_SERVICE_ACCOUNT_JSON or "").strip()
    if not raw:
        return None
    try:
        if not raw.startswith("{"):
            with open(raw) as fh:
                raw = fh.read()
        info = json.loads(raw)
        return info if info.get("client_email") and info.get("private_key") else None
    except Exception as e:  # noqa: BLE001
        print(f"[Workflows] GOOGLE_SERVICE_ACCOUNT_JSON is not usable: {e}")
        return None


def service_account_email() -> Optional[str]:
    info = _service_account()
    return info["client_email"] if info else None


async def _google_token(scope: str = "https://www.googleapis.com/auth/spreadsheets") -> str:
    with _GLOCK:
        cached = _GTOKEN.get(scope)
        if cached and cached.get("token") and cached.get("exp", 0) > time.time() + 60:
            return cached["token"]
    import jwt
    info = _service_account()
    if not info:
        raise RuntimeError("Google integration isn't set up on this platform (GOOGLE_SERVICE_ACCOUNT_JSON).")
    now = int(time.time())
    assertion = jwt.encode({"iss": info["client_email"], "scope": scope,
                            "aud": info.get("token_uri", "https://oauth2.googleapis.com/token"), "iat": now, "exp": now + 3600},
                           info["private_key"], algorithm="RS256")
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        r = await client.post(info.get("token_uri", "https://oauth2.googleapis.com/token"),
                              data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion})
    if r.status_code >= 300:
        raise RuntimeError(f"Google auth failed ({r.status_code}): {r.text[:160]}")
    data = r.json()
    with _GLOCK:
        _GTOKEN[scope] = {"token": data["access_token"], "exp": now + int(data.get("expires_in", 3600))}
    return data["access_token"]


async def sheets_append(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    m = _SHEET_ID_RE.search(cfg.get("sheet_url") or "")
    if not m:
        return "error", "Paste the full Google Sheet URL (https://docs.google.com/spreadsheets/d/...)"
    try:
        token = await _google_token()
    except RuntimeError as e:
        return "error", str(e)
    tab = (cfg.get("tab") or "Sheet1").replace("'", "")[:100]
    row = [render(line, ctx)[:5000] for line in (cfg.get("columns") or "").splitlines() if line.strip()]
    if not row:
        return "error", "Add at least one column"
    from urllib.parse import quote
    url = (f"https://sheets.googleapis.com/v4/spreadsheets/{m.group(1)}/values/{quote(f'{tab}!A1')}:append"
           "?valueInputOption=RAW&insertDataOption=INSERT_ROWS")  # RAW: lead text is never run as a formula
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        r = await client.post(url, json={"values": [row]}, headers={"Authorization": f"Bearer {token}"})
    if r.status_code < 300:
        return "ok", f"Row added to '{tab}'"
    if r.status_code in (403, 404):
        return "error", (f"Google can't open that sheet ({r.status_code}). Share it as Editor with "
                         f"{service_account_email()} and check the tab name.")
    return "error", f"Google Sheets {r.status_code}: {r.text[:200]}"


# ----------------------------------------------------------------------------------------------- Calendar plugins

async def calendar_google(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    from urllib.parse import quote
    cal_id = (cfg.get("calendar_id") or "primary").strip()
    token = (cfg.get("oauth_token") or "").strip()
    if not token:
        try:
            token = await _google_token("https://www.googleapis.com/auth/calendar.events")
        except RuntimeError as e:
            return "error", str(e)
    offset = max(0, int(cfg.get("start_offset_minutes") or 60))
    duration = max(5, int(cfg.get("duration_minutes") or 30))
    start_dt = datetime.now(IST) + timedelta(minutes=offset)
    end_dt = start_dt + timedelta(minutes=duration)
    event: Dict[str, Any] = {
        "summary": render(cfg.get("title") or "Follow-up call", ctx)[:250],
        "description": render(cfg.get("description") or "", ctx)[:4000],
        "start": {"dateTime": start_dt.isoformat()},
        "end": {"dateTime": end_dt.isoformat()},
    }
    attendee = render(cfg.get("attendee_email") or "", ctx).strip()
    if attendee and _EMAIL_RE.match(attendee):
        event["attendees"] = [{"email": attendee}]
    url = f"https://www.googleapis.com/calendar/v3/calendars/{quote(cal_id, safe='')}/events"
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        r = await client.post(url, json=event, headers={"Authorization": f"Bearer {token}"})
    if r.status_code < 300:
        return "ok", f"Google Calendar event created ({start_dt.strftime('%d %b %I:%M %p IST')})"
    return "error", f"Google Calendar {r.status_code}: {r.text[:200]}"


async def calendar_notion(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    token = (cfg.get("token") or "").strip()
    db_id = (cfg.get("database_id") or "").strip().replace("-", "")
    if not token or not db_id:
        return "error", "Notion integration secret and database ID are required"
    title_prop = (cfg.get("title_property") or "Name").strip()
    date_prop = (cfg.get("date_property") or "Date").strip()
    offset = max(0, int(cfg.get("start_offset_minutes") or 60))
    duration = max(5, int(cfg.get("duration_minutes") or 30))
    start_dt = datetime.now(IST) + timedelta(minutes=offset)
    end_dt = start_dt + timedelta(minutes=duration)
    title_text = render(cfg.get("title") or "Follow-up", ctx)[:200]
    payload = {
        "parent": {"database_id": db_id},
        "properties": {
            title_prop: {"title": [{"text": {"content": title_text}}]},
            date_prop: {"date": {"start": start_dt.isoformat(), "end": end_dt.isoformat()}},
        },
    }
    headers = {
        "Authorization": f"Bearer {token}",
        "Notion-Version": "2022-06-28",
        "Content-Type": "application/json",
    }
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        r = await client.post("https://api.notion.com/v1/pages", json=payload, headers=headers)
    if r.status_code < 300:
        return "ok", f"Notion Calendar entry created ({start_dt.strftime('%d %b %I:%M %p IST')})"
    return "error", f"Notion {r.status_code}: {r.text[:200]}"


async def calendar_calcom(cfg: Dict[str, Any], ctx: Dict[str, Any], tenant_id: str) -> Result:
    api_key = (cfg.get("api_key") or "").strip()
    event_type_id = int(cfg.get("event_type_id") or 0)
    if not api_key or not event_type_id:
        return "error", "Cal.com API key and Event Type ID are required"
    email = render(cfg.get("attendee_email") or "", ctx).strip()
    if not email or not _EMAIL_RE.match(email):
        return "skipped", "No valid attendee email for Cal.com booking"
    name = render(cfg.get("attendee_name") or "Lead", ctx).strip() or "Lead"
    offset = max(5, int(cfg.get("start_offset_minutes") or 120))
    start_utc = (datetime.now(timezone.utc) + timedelta(minutes=offset)).strftime("%Y-%m-%dT%H:%M:%SZ")
    tz = (cfg.get("timezone") or "Asia/Kolkata").strip()
    payload = {
        "start": start_utc,
        "eventTypeId": event_type_id,
        "attendee": {"name": name, "email": email, "timeZone": tz},
    }
    headers = {"Authorization": f"Bearer {api_key}", "cal-api-version": "2024-08-13", "Content-Type": "application/json"}
    async with httpx.AsyncClient(timeout=HTTP_TIMEOUT) as client:
        r = await client.post("https://api.cal.com/v2/bookings", json=payload, headers=headers)
    if r.status_code < 300:
        return "ok", f"Cal.com booking created for {email}"
    return "error", f"Cal.com {r.status_code}: {r.text[:200]}"


ACTIONS = {
    "send.email": send_email,
    "send.whatsapp": send_whatsapp,
    "notify.slack": notify_slack,
    "crm.webhook": crm_webhook,
    "crm.hubspot": crm_hubspot,
    "crm.leadsquared": crm_leadsquared,
    "sheets.append": sheets_append,
    "calendar.google": calendar_google,
    "calendar.notion": calendar_notion,
    "calendar.calcom": calendar_calcom,
}


def now_ist() -> str:
    return datetime.now(IST).strftime("%d %b %Y, %I:%M %p")
