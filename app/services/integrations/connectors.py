"""
CRM connectors: plug-and-play setup for the CRMs Indian businesses use most.

Every CRM can send leads in (its own workflow/automation posts to our webhook with ?crm=<key>; the payload is read
with that CRM's field preset). "Two-way" CRMs also get the call result written back onto the same record as a note
or timeline entry, using credentials the client connects once in the Integrations panel.

Credentials are stored encrypted in the tenant's CRM settings (business_rules.crm.connectors.<key>.creds).
Outbound requests only go to that CRM's own domains (no free-form hosts: SSRF guard).
"""
import json
import re
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from app.core.secrets_box import decrypt_secret, encrypt_secret

TIMEOUT = 12.0


class ConnectorError(Exception):
    """A message that is safe to show the client (no secrets)."""


def _field(key: str, label: str, secret: bool = False, help: str = "", placeholder: str = "",
           options: Optional[List[Tuple[str, str]]] = None, default: str = "") -> Dict[str, Any]:
    out = {"key": key, "label": label, "secret": secret, "help": help, "placeholder": placeholder, "default": default}
    if options:
        out["options"] = [{"value": v, "label": l} for v, l in options]
    return out


def _check(r: httpx.Response, what: str) -> Any:
    if r.status_code in (401, 403):
        raise ConnectorError(f"{what}: the CRM rejected the credentials ({r.status_code}). Check the key and its permissions.")
    if r.status_code == 404:
        raise ConnectorError(f"{what}: not found (404). Check the account address and that the record exists.")
    if r.status_code == 429:
        raise ConnectorError(f"{what}: the CRM's rate limit was hit; it will work again shortly.")
    if r.status_code >= 400:
        raise ConnectorError(f"{what}: the CRM answered {r.status_code}: {r.text[:160]}")
    try:
        return r.json()
    except Exception:
        return {}


def _host_ok(url: str, pattern: str) -> str:
    """Returns the https base URL if its host belongs to the CRM (regex on the hostname), else raises."""
    url = (url or "").strip()
    if url and "://" not in url:
        url = "https://" + url
    p = urlparse(url)
    if p.scheme != "https" or not p.hostname or not re.fullmatch(pattern, p.hostname.lower()):
        raise ConnectorError("That address doesn't look like this CRM's own https address.")
    return f"https://{p.hostname}" + (p.path.rstrip("/") if p.path not in ("", "/") else "")


def result_text(req: Dict[str, Any], event: str, html: bool = False) -> str:
    """The note written into the CRM after a call."""
    res = req.get("result") or {}
    if event == "call.completed":
        mins = res.get("duration_seconds")
        lines = [
            "QwickCall AI call",
            f"Outcome: {res.get('outcome') or 'completed'}" + (f" ({round(mins / 60, 1)} min)" if mins else ""),
            f"Lead temperature: {res.get('lead_temperature') or '-'}",
            f"Summary: {res.get('summary') or '-'}",
        ]
        if res.get("primary_concern"):
            lines.append(f"Main question: {res['primary_concern']}")
        if res.get("action_required"):
            lines.append(f"Next step: {res['action_required']}")
        if res.get("sentiment"):
            lines.append(f"Sentiment: {res['sentiment']}")
        if res.get("transferred_to_human"):
            lines.append("The caller was transferred to a person.")
    else:
        lines = ["QwickCall AI call: not connected",
                 f"Status: {req.get('status')} after {req.get('attempts')} attempt(s)",
                 f"Reason: {req.get('last_error') or 'no answer'}"]
    text = "\n".join(lines)[:3000]
    if html:
        from html import escape
        return "<br>".join(escape(l) for l in text.split("\n"))
    return text


# ----------------------------------------------------------------------------------------------- two-way connectors

class Connector:
    key = ""
    name = ""
    fields: List[Dict[str, Any]] = []

    def test(self, creds: Dict[str, Any]) -> str:
        """Checks the credentials; returns a short account label. May add derived values to creds (e.g. tokens)."""
        raise NotImplementedError

    def push(self, creds: Dict[str, Any], record_id: str, text: str, html: str) -> None:
        raise NotImplementedError

    def fetch_lead(self, creds: Dict[str, Any], record_id: str) -> Optional[Dict[str, Any]]:
        """For CRMs whose webhooks only send a record id: returns a flat lead dict, or None."""
        return None


class Zoho(Connector):
    key, name = "zoho", "Zoho CRM"
    DCS = [("in", "India (zoho.in)"), ("com", "US / global (zoho.com)"), ("eu", "Europe (zoho.eu)"),
           ("com.au", "Australia (zoho.com.au)"), ("jp", "Japan (zoho.jp)"), ("ca", "Canada (zohocloud.ca)"),
           ("sa", "Saudi Arabia (zoho.sa)")]
    fields = [
        _field("dc", "Zoho data centre", options=DCS, default="in",
               help="The domain you sign in to Zoho with. Most Indian accounts are zoho.in."),
        _field("client_id", "Client ID", help="api-console.zoho.in → Add Client → Self Client → Client ID"),
        _field("client_secret", "Client Secret", secret=True),
        _field("grant_code", "Grant code", secret=True,
               help="Self Client → Generate Code, scope ZohoCRM.modules.ALL, duration 10 minutes. Paste it here within 10 minutes."),
        _field("module", "Record type", options=[("Leads", "Leads"), ("Contacts", "Contacts"), ("Deals", "Deals")],
               default="Leads", help="Where your leads live; call results are added as notes on these records."),
    ]
    _tokens: Dict[str, Tuple[str, float]] = {}

    def _accounts(self, dc: str) -> str:
        dc = dc if dc in dict(self.DCS) else "in"
        return "https://accounts.zohocloud.ca" if dc == "ca" else f"https://accounts.zoho.{dc}"

    def _api_domain(self, creds: Dict[str, Any]) -> str:
        d = creds.get("api_domain") or ""
        _host_ok(d, r"(www\.)?zohoapis\.(in|com|eu|com\.au|jp|ca|sa|com\.cn)")
        return d.rstrip("/")

    def _access_token(self, creds: Dict[str, Any]) -> str:
        cache_key = creds.get("refresh_token", "")
        tok = self._tokens.get(cache_key)
        if tok and tok[1] > time.time() + 60:
            return tok[0]
        r = httpx.post(f"{self._accounts(creds.get('dc', 'in'))}/oauth/v2/token", data={
            "grant_type": "refresh_token", "refresh_token": creds.get("refresh_token"),
            "client_id": creds.get("client_id"), "client_secret": creds.get("client_secret")}, timeout=TIMEOUT)
        data = _check(r, "Zoho sign-in")
        if not data.get("access_token"):
            raise ConnectorError(f"Zoho sign-in failed: {data.get('error') or 'no access token'}. Reconnect Zoho.")
        self._tokens[cache_key] = (data["access_token"], time.time() + float(data.get("expires_in", 3600)))
        return data["access_token"]

    def test(self, creds: Dict[str, Any]) -> str:
        if not creds.get("refresh_token"):
            if not (creds.get("client_id") and creds.get("client_secret") and creds.get("grant_code")):
                raise ConnectorError("Fill in the Client ID, Client Secret and a fresh grant code.")
            r = httpx.post(f"{self._accounts(creds.get('dc', 'in'))}/oauth/v2/token", data={
                "grant_type": "authorization_code", "code": creds["grant_code"].strip(),
                "client_id": creds["client_id"].strip(), "client_secret": creds["client_secret"].strip()}, timeout=TIMEOUT)
            data = _check(r, "Zoho")
            if not data.get("refresh_token"):
                err = data.get("error") or "no refresh token returned"
                hint = " The grant code has expired or was already used: generate a new one." if "invalid_code" in str(err) else ""
                raise ConnectorError(f"Zoho didn't accept the grant code ({err}).{hint} Also check the data centre.")
            creds["refresh_token"] = data["refresh_token"]
            creds["api_domain"] = data.get("api_domain") or f"https://www.zohoapis.{creds.get('dc', 'in')}"
            creds.pop("grant_code", None)
            self._tokens[data["refresh_token"]] = (data["access_token"], time.time() + float(data.get("expires_in", 3600)))
        module = creds.get("module") or "Leads"
        r = httpx.get(f"{self._api_domain(creds)}/crm/v2/{module}", params={"per_page": 1, "fields": "id"},
                      headers={"Authorization": f"Zoho-oauthtoken {self._access_token(creds)}"}, timeout=TIMEOUT)
        _check(r, f"Zoho {module}")
        return f"Zoho CRM ({creds.get('api_domain', '').replace('https://', '')}, {module})"

    def push(self, creds, record_id, text, html):
        module = creds.get("module") or "Leads"
        r = httpx.post(f"{self._api_domain(creds)}/crm/v2/{module}/{record_id}/Notes",
                       headers={"Authorization": f"Zoho-oauthtoken {self._access_token(creds)}"},
                       json={"data": [{"Note_Title": "QwickCall AI call", "Note_Content": text}]}, timeout=TIMEOUT)
        data = _check(r, "Zoho note")
        row = (data.get("data") or [{}])[0]
        if row.get("status") == "error":
            raise ConnectorError(f"Zoho note: {row.get('message') or row.get('code')}")


class LeadSquared(Connector):
    key, name = "leadsquared", "LeadSquared"
    fields = [
        _field("host", "API host", placeholder="https://api-in21.leadsquared.com",
               help="LeadSquared → My Profile → Settings → API and Webhooks: the 'API Host' shown there."),
        _field("access_key", "Access key"),
        _field("secret_key", "Secret key", secret=True),
    ]

    def _base(self, creds):
        return _host_ok(creds.get("host", ""), r"[a-z0-9\-]+\.leadsquared\.com")

    def _auth(self, creds):
        return {"accessKey": creds.get("access_key", "").strip(), "secretKey": creds.get("secret_key", "").strip()}

    def test(self, creds):
        r = httpx.get(f"{self._base(creds)}/v2/LeadManagement.svc/LeadsMetaData.Get", params=self._auth(creds), timeout=TIMEOUT)
        _check(r, "LeadSquared")
        return f"LeadSquared ({urlparse(self._base(creds)).hostname})"

    def push(self, creds, record_id, text, html):
        r = httpx.post(f"{self._base(creds)}/v2/LeadManagement.svc/CreateNote", params=self._auth(creds),
                       json={"RelatedProspectId": record_id, "Note": text}, timeout=TIMEOUT)
        _check(r, "LeadSquared note")


class Freshsales(Connector):
    key, name = "freshsales", "Freshsales (Freshworks CRM)"
    fields = [
        _field("domain", "Account address", placeholder="yourcompany.myfreshworks.com",
               help="The address you open Freshsales at."),
        _field("api_key", "API key", secret=True, help="Profile picture → Settings → API Settings → Your API key."),
        _field("record_type", "Record type", options=[("Contact", "Contacts"), ("Lead", "Leads (classic Freshsales)"),
                                                      ("Deal", "Deals")], default="Contact"),
    ]

    def _base(self, creds):
        base = _host_ok(creds.get("domain", ""), r"[a-z0-9\-]+\.(myfreshworks\.com|freshsales\.io)")
        host = urlparse(base).hostname
        return f"https://{host}/crm/sales/api" if host.endswith("myfreshworks.com") else f"https://{host}/api"

    def _headers(self, creds):
        return {"Authorization": f"Token token={creds.get('api_key', '').strip()}", "Content-Type": "application/json"}

    def test(self, creds):
        r = httpx.get(f"{self._base(creds)}/selector/owners", headers=self._headers(creds), timeout=TIMEOUT)
        _check(r, "Freshsales")
        return f"Freshsales ({urlparse(self._base(creds)).hostname})"

    def push(self, creds, record_id, text, html):
        if not str(record_id).isdigit():
            raise ConnectorError("Freshsales record id must be a number; check the webhook's lead_id field.")
        r = httpx.post(f"{self._base(creds)}/notes", headers=self._headers(creds), timeout=TIMEOUT, json={
            "note": {"description": text, "targetable_type": creds.get("record_type") or "Contact",
                     "targetable_id": int(record_id)}})
        _check(r, "Freshsales note")


class HubSpot(Connector):
    key, name = "hubspot", "HubSpot"
    fields = [
        _field("token", "Private app access token", secret=True,
               help="Settings → Integrations → Private Apps → Create. Scopes: crm.objects.contacts.read and crm.objects.contacts.write."),
    ]

    def _headers(self, creds):
        return {"Authorization": f"Bearer {creds.get('token', '').strip()}"}

    def test(self, creds):
        r = httpx.get("https://api.hubapi.com/crm/v3/objects/contacts", params={"limit": 1},
                      headers=self._headers(creds), timeout=TIMEOUT)
        _check(r, "HubSpot")
        return "HubSpot"

    def push(self, creds, record_id, text, html):
        r = httpx.post("https://api.hubapi.com/crm/v3/objects/notes", headers=self._headers(creds), timeout=TIMEOUT, json={
            "properties": {"hs_timestamp": datetime.now(timezone.utc).isoformat(), "hs_note_body": html},
            "associations": [{"to": {"id": str(record_id)},
                              "types": [{"associationCategory": "HUBSPOT_DEFINED", "associationTypeId": 202}]}]})
        _check(r, "HubSpot note")


class Pipedrive(Connector):
    key, name = "pipedrive", "Pipedrive"
    fields = [
        _field("api_token", "Personal API token", secret=True,
               help="Profile → Personal preferences → API → Your personal API token."),
    ]
    _UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.I)

    def test(self, creds):
        r = httpx.get("https://api.pipedrive.com/v1/users/me", params={"api_token": creds.get("api_token", "").strip()},
                      timeout=TIMEOUT)
        data = _check(r, "Pipedrive")
        company = ((data or {}).get("data") or {}).get("company_name")
        return f"Pipedrive ({company})" if company else "Pipedrive"

    def push(self, creds, record_id, text, html):
        rid = str(record_id)
        target = {"lead_id": rid} if self._UUID.match(rid) else {"person_id": int(rid)} if rid.isdigit() else None
        if not target:
            raise ConnectorError("Pipedrive record id must be a person id or a lead id.")
        r = httpx.post("https://api.pipedrive.com/v1/notes", params={"api_token": creds.get("api_token", "").strip()},
                       json={"content": html, **target}, timeout=TIMEOUT)
        _check(r, "Pipedrive note")


class Bitrix24(Connector):
    key, name = "bitrix24", "Bitrix24"
    fields = [
        _field("webhook_url", "Inbound webhook URL", secret=True, placeholder="https://yourcompany.bitrix24.in/rest/1/abc123xyz/",
               help="Applications → Developer resources → Other → Inbound webhook, with the CRM permission. Copy the URL."),
    ]

    def _base(self, creds):
        base = _host_ok(creds.get("webhook_url", ""), r"[a-z0-9\-]+\.bitrix24\.(in|com|ru|de|eu|es|fr|it|pl|ua|kz|by|uk|br|cn|jp|tr|vn|id|co|com\.br|com\.tr|com\.vn)")
        if "/rest/" not in base:
            raise ConnectorError("Paste the full inbound webhook URL (it contains /rest/).")
        return base.rstrip("/")

    def _call(self, creds, method, payload):
        r = httpx.post(f"{self._base(creds)}/{method}.json", json=payload, timeout=TIMEOUT)
        data = _check(r, "Bitrix24")
        if isinstance(data, dict) and data.get("error"):
            raise ConnectorError(f"Bitrix24: {data.get('error_description') or data['error']}")
        return data

    def test(self, creds):
        self._call(creds, "crm.lead.fields", {})
        return f"Bitrix24 ({urlparse(self._base(creds)).hostname})"

    def push(self, creds, record_id, text, html):
        self._call(creds, "crm.timeline.comment.add",
                   {"fields": {"ENTITY_ID": int(record_id), "ENTITY_TYPE": "lead", "COMMENT": text}})

    def fetch_lead(self, creds, record_id):
        lead = (self._call(creds, "crm.lead.get", {"id": int(record_id)}) or {}).get("result") or {}
        if not lead:
            return None
        first = lambda key: ((lead.get(key) or [{}])[0] or {}).get("VALUE")  # noqa: E731
        return {"lead_id": str(lead.get("ID") or record_id),
                "name": " ".join(p for p in (lead.get("NAME"), lead.get("LAST_NAME")) if p) or lead.get("TITLE"),
                "phone": first("PHONE"), "email": first("EMAIL"), "interest": lead.get("TITLE"),
                "notes": lead.get("COMMENTS"), "source": lead.get("SOURCE_ID")}


TWO_WAY: Dict[str, Connector] = {c.key: c for c in (Zoho(), LeadSquared(), Freshsales(), HubSpot(), Pipedrive(), Bitrix24())}

# ----------------------------------------------------------------------------------------------- catalog

_STD_BODY = ("Body fields: lead_id = the record's ID, name = full name, phone = mobile number, email, "
             "interest = course/product/service they enquired about, notes (optional).")

CATALOG: List[Dict[str, Any]] = [
    {"key": "zoho", "region": "India & global", "presets": {"external_id": ["lead_id", "id", "data.0.id"]},
     "steps": [
         "Zoho CRM → Setup → Automation → Actions → Webhooks → Configure Webhook.",
         "Method POST, URL = your QwickCall webhook URL below, Body type: Form-Data (or JSON).",
         "Add parameters from the Leads module: lead_id = Lead Id, name = Full Name, phone = Mobile, email = Email, "
         "interest = the course/product field, notes = Description.",
         "Setup → Automation → Workflow Rules → New rule on Leads, 'On record create' → Instant action: the webhook above.",
     ]},
    {"key": "leadsquared", "region": "India", "presets": {"external_id": ["ProspectID", "Current.ProspectID", "ProspectId", "lead_id"]},
     "steps": [
         "LeadSquared → Workflow → Automation → Create Automation → trigger 'New Lead' (or 'Lead Stage change').",
         "Add action Webhook: POST, URL = your QwickCall webhook URL below, content type JSON.",
         "Keep LeadSquared's default lead payload: QwickCall reads ProspectID, FirstName/LastName, Phone/Mobile and EmailAddress.",
         "Publish the automation.",
     ]},
    {"key": "freshsales", "region": "India & global", "presets": {"external_id": ["lead_id", "contact.id", "id"]},
     "steps": [
         "Freshsales → Admin settings → Workflows → New workflow on Contacts, 'when a contact is created'.",
         "Action: Trigger webhook. Method POST, URL = your QwickCall webhook URL below, content type JSON.",
         "Use placeholders in the JSON body: " + _STD_BODY,
         "Save and activate.",
     ]},
    {"key": "hubspot", "region": "Global", "presets": {"external_id": ["objectId", "vid", "hs_object_id", "properties.hs_object_id.value", "lead_id"]},
     "steps": [
         "HubSpot → Automation → Workflows → Contact-based workflow, enrolment 'Contact is created' (or a lifecycle stage).",
         "Add action 'Send a webhook' (needs Operations Hub Professional): POST, URL = your QwickCall webhook URL below.",
         "HubSpot sends the contact's properties; QwickCall reads phone/mobilephone, firstname/lastname and email automatically.",
         "No Operations Hub? Use Pabbly Connect, Zapier or Make: trigger 'New contact' → Webhook POST to the same URL.",
     ]},
    {"key": "pipedrive", "region": "Global", "presets": {"external_id": ["current.id", "data.id", "lead_id"]},
     "steps": [
         "Pipedrive → Tools and apps → Webhooks → Create new webhook.",
         "Event action 'added', event object 'person' (or 'lead'). Endpoint URL = your QwickCall webhook URL below.",
         "QwickCall reads the person's name and phone list from Pipedrive's payload automatically.",
     ]},
    {"key": "bitrix24", "region": "India & global", "presets": {"external_id": ["data[FIELDS][ID]", "data.FIELDS.ID", "lead_id"]},
     "steps": [
         "Connect Bitrix24 above first: its lead webhook only sends the lead ID, and QwickCall fetches the name and phone with it.",
         "Bitrix24 → Applications → Developer resources → Other → Outbound webhook.",
         "Handler address = your QwickCall webhook URL below; event 'Lead created (ONCRMLEADADD)'. Save.",
     ]},
    {"key": "salesforce", "name": "Salesforce", "region": "Global", "presets": {"external_id": ["lead_id", "Id", "id"]},
     "steps": [
         "Salesforce Setup → Named Credentials: add your QwickCall webhook URL below.",
         "Flow Builder → Record-Triggered Flow on Lead (created) → Action: HTTP Callout (POST, JSON) to that credential.",
         "JSON body: " + _STD_BODY,
         "For results, set the 'Call results URL' below to a Salesforce endpoint, or use Pabbly/Zapier to update the lead.",
     ]},
    {"key": "kylas", "name": "Kylas CRM", "region": "India", "presets": {"external_id": ["lead_id", "entity.id", "id"]},
     "steps": [
         "Kylas → Settings → Workflows (or Integrations → Webhooks) → New webhook on Lead created.",
         "URL = your QwickCall webhook URL below, method POST.",
         "Include: " + _STD_BODY,
     ]},
    {"key": "telecrm", "name": "TeleCRM", "region": "India", "presets": {"external_id": ["lead_id", "id"]},
     "steps": [
         "TeleCRM → Settings → Integrations → Webhooks (or Workflows) → new webhook on lead created.",
         "URL = your QwickCall webhook URL below, method POST, JSON.",
         "Include: " + _STD_BODY,
     ]},
    {"key": "meritto", "name": "Meritto (NoPaperForms)", "region": "India, education", "presets": {"external_id": ["lead_id", "id"]},
     "steps": [
         "Ask your Meritto account manager to enable a 'Push lead via API/webhook' rule for new leads.",
         "Destination URL = your QwickCall webhook URL below, method POST, JSON.",
         "Include: " + _STD_BODY,
     ]},
    {"key": "extraaedge", "name": "ExtraaEdge", "region": "India, education", "presets": {"external_id": ["lead_id", "id"]},
     "steps": [
         "ExtraaEdge → Settings → Integrations / Webhooks → new outgoing webhook on lead created.",
         "URL = your QwickCall webhook URL below, method POST, JSON.",
         "Include: " + _STD_BODY,
     ]},
    {"key": "pabbly", "name": "Pabbly Connect / Zapier / Make", "region": "Any app", "presets": {"external_id": ["lead_id", "id"]},
     "steps": [
         "Use this for Facebook / Instagram lead ads, Google Sheets, website forms, IndiaMART, JustDial or any CRM not listed.",
         "Trigger: the new lead in your app. Action: Webhook / API request, POST, JSON, URL = your QwickCall webhook URL below.",
         "Map: " + _STD_BODY,
     ]},
]
for _c in CATALOG:
    _c.setdefault("name", TWO_WAY[_c["key"]].name if _c["key"] in TWO_WAY else _c["key"])
    _c["two_way"] = _c["key"] in TWO_WAY
    _c["fields"] = TWO_WAY[_c["key"]].fields if _c["key"] in TWO_WAY else []
CATALOG_BY_KEY = {c["key"]: c for c in CATALOG}


# ----------------------------------------------------------------------------------------------- tenant state

def _state(cfg: Dict[str, Any], key: str) -> Dict[str, Any]:
    return dict((cfg.get("connectors") or {}).get(key) or {})


def creds_for(cfg: Dict[str, Any], key: str) -> Dict[str, Any]:
    enc = _state(cfg, key).get("creds")
    if not enc:
        return {}
    try:
        return json.loads(decrypt_secret(enc) or "{}")
    except Exception:
        return {}


def public_state(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    for key in CATALOG_BY_KEY:
        st = _state(cfg, key)
        creds = creds_for(cfg, key) if st.get("creds") else {}
        out[key] = {
            "connected": bool(st.get("creds")),
            "account": st.get("account"),
            "connected_at": st.get("connected_at"),
            "push_results": bool(st.get("push_results", True)),
            # Non-secret settings shown back in the form (record type, data centre, host...)
            "settings": {f["key"]: creds.get(f["key"]) for f in CATALOG_BY_KEY[key]["fields"] if not f["secret"] and creds.get(f["key"])},
        }
    return out


def connect(tenant_id: str, key: str, values: Dict[str, Any]) -> Dict[str, Any]:
    from app.services.integrations import crm
    if key not in TWO_WAY:
        raise ConnectorError("This CRM sends leads by webhook only; there is nothing to connect.")
    conn = TWO_WAY[key]
    cfg = crm.get_crm_settings(tenant_id)
    allowed = {f["key"] for f in conn.fields}
    creds = creds_for(cfg, key)
    for k, v in (values or {}).items():
        if k in allowed and isinstance(v, (str, int)) and str(v).strip():
            creds[k] = str(v).strip()[:500]
    if key == "zoho" and values.get("grant_code"):
        creds.pop("refresh_token", None)  # a new grant code means a fresh connection
    try:
        account = conn.test(creds)
    except ConnectorError:
        raise
    except httpx.HTTPError as e:
        raise ConnectorError(f"Couldn't reach {conn.name}: {type(e).__name__}.")
    connectors = dict(cfg.get("connectors") or {})
    prev = dict(connectors.get(key) or {})
    connectors[key] = {**prev, "creds": encrypt_secret(json.dumps(creds)), "account": account,
                       "connected_at": datetime.utcnow().isoformat() + "Z", "push_results": prev.get("push_results", True)}
    crm.save_crm_settings(tenant_id, {"connectors": connectors})
    return {"account": account}


def update(tenant_id: str, key: str, push_results: Optional[bool] = None, disconnect: bool = False) -> None:
    from app.services.integrations import crm
    cfg = crm.get_crm_settings(tenant_id)
    connectors = dict(cfg.get("connectors") or {})
    if disconnect:
        connectors.pop(key, None)
    else:
        st = dict(connectors.get(key) or {})
        if push_results is not None:
            st["push_results"] = bool(push_results)
        connectors[key] = st
    crm.save_crm_settings(tenant_id, {"connectors": connectors})


def retest(tenant_id: str, key: str) -> str:
    from app.services.integrations import crm
    creds = creds_for(crm.get_crm_settings(tenant_id), key)
    if not creds or key not in TWO_WAY:
        raise ConnectorError("Not connected.")
    try:
        return TWO_WAY[key].test(creds)
    except httpx.HTTPError as e:
        raise ConnectorError(f"Couldn't reach {TWO_WAY[key].name}: {type(e).__name__}.")


# ----------------------------------------------------------------------------------------------- inbound

def _get(payload: Any, path: str) -> Any:
    if isinstance(payload, dict) and path in payload:  # flat keys such as "data[FIELDS][ID]" from form posts
        return payload[path]
    from app.services.integrations.crm import get_path
    return get_path(payload, path)


def mapping_for(key: Optional[str], payload: Any, tenant_mapping: Dict[str, str]) -> Dict[str, str]:
    """The CRM's preset field paths that exist in this payload, overridden by the client's own mapping."""
    out: Dict[str, str] = {}
    for field, paths in ((CATALOG_BY_KEY.get(key or "") or {}).get("presets") or {}).items():
        for p in paths:
            v = _get(payload, p)
            if v not in (None, "", [], {}):
                out[field] = p
                break
    out.update(tenant_mapping or {})
    return out


def enrich(tenant_id: str, key: Optional[str], payload: Any, cfg: Dict[str, Any]) -> Any:
    """For CRMs whose webhook only carries a record id (Bitrix24), fetch the lead from the CRM."""
    if key != "bitrix24" or not isinstance(payload, dict):
        return payload
    rid = _get(payload, "data[FIELDS][ID]") or _get(payload, "data.FIELDS.ID")
    creds = creds_for(cfg, key)
    if not rid or not creds:
        return payload
    try:
        lead = TWO_WAY[key].fetch_lead(creds, str(rid))
    except Exception as e:  # noqa: BLE001
        print(f"[CRM] {key} lead fetch failed for {tenant_id}: {e}")
        return payload
    return lead or payload


# ----------------------------------------------------------------------------------------------- write-back

def push_result(request_id: str, event: str) -> Optional[str]:
    """Writes the call result onto the CRM record the lead came from. Returns a status string, or None if not applicable."""
    from app.services.integrations import crm
    from sqlalchemy import text as sql
    from app.db.session import sync_engine
    with sync_engine.connect() as c:
        row = c.execute(sql("SELECT lead_context FROM crm_call_requests WHERE request_id = :rid"), {"rid": request_id}).fetchone()
    ctx = row[0] if row and isinstance(row[0], dict) else json.loads((row[0] if row else None) or "{}")
    key = ctx.get("source_crm")
    req = crm.get_request(request_id)
    if not req or key not in TWO_WAY:
        return None
    cfg = crm.get_crm_settings(req["tenant_id"])
    st = _state(cfg, key)
    creds = creds_for(cfg, key)
    if not creds or not st.get("push_results", True):
        return None
    if not req.get("external_id"):
        status = f"{TWO_WAY[key].name}: skipped (the webhook didn't include the record id)"
    else:
        try:
            TWO_WAY[key].push(creds, req["external_id"], result_text(req, event), result_text(req, event, html=True))
            status = f"{TWO_WAY[key].name}: note added"
        except ConnectorError as e:
            status = f"{TWO_WAY[key].name}: {e}"
        except Exception as e:  # noqa: BLE001
            status = f"{TWO_WAY[key].name}: failed ({type(e).__name__})"
    print(f"[CRM] Write-back {event} for {request_id}: {status}")
    result = dict(req.get("result") or {})
    result["crm_write_back"] = status[:300]
    crm._safe(crm._update, request_id, result=result)
    return status


def crm_safe_push(request_id: str, event: str) -> None:
    try:
        push_result(request_id, event)
    except Exception as e:  # noqa: BLE001
        print(f"[CRM] Write-back error for {request_id}: {e}")
