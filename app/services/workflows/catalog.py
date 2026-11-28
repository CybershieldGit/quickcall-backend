"""
Workflow step catalog: every trigger and action a client can place on the canvas.

The builder page renders its palette and settings forms from this catalog, and the server validates saved
graphs against it, so the two can't drift apart. Field types: text, textarea, number, select, secret, agent.
Secret fields are encrypted at rest and never sent back to the browser.
"""
from typing import Any, Dict, List

# Placeholders the client can use in any text field, e.g. "Hi {{lead.name}}"
VARIABLES: List[Dict[str, str]] = [
    {"key": "lead.name", "label": "Lead name"},
    {"key": "lead.first_name", "label": "Lead first name"},
    {"key": "lead.phone", "label": "Lead phone"},
    {"key": "lead.email", "label": "Lead email"},
    {"key": "lead.interest", "label": "What they enquired about"},
    {"key": "lead.notes", "label": "Notes from the form"},
    {"key": "lead.source", "label": "Lead source"},
    {"key": "call.status", "label": "Call status (completed / no_answer / failed)"},
    {"key": "call.summary", "label": "Call summary"},
    {"key": "call.concern", "label": "Caller's main question"},
    {"key": "call.sentiment", "label": "Caller sentiment"},
    {"key": "call.next_step", "label": "Recommended next step"},
    {"key": "call.temperature", "label": "Lead temperature (hot / warm / cold)"},
    {"key": "call.duration_seconds", "label": "Call length (seconds)"},
    {"key": "call.transcript", "label": "Full call transcript"},
    {"key": "business.name", "label": "Your business name"},
    {"key": "now", "label": "Date and time (IST)"},
]

_TEAM_EMAIL_BODY = (
    "New lead: {{lead.name}} ({{lead.phone}}, {{lead.email}})\n"
    "Interested in: {{lead.interest}}\n\n"
    "Call status: {{call.status}}\nLead temperature: {{call.temperature}}\n"
    "Summary: {{call.summary}}\nNext step: {{call.next_step}}"
)
_LEAD_EMAIL_BODY = (
    "Hi {{lead.first_name}},\n\nThank you for your interest in {{business.name}}. "
    "We've received your enquiry about {{lead.interest}} and our team will be in touch shortly.\n\n"
    "Regards,\n{{business.name}}"
)
_SLACK_TEXT = (
    ":telephone_receiver: *New lead: {{lead.name}}* ({{lead.phone}})\n"
    "Call: {{call.status}} · {{call.temperature}}\n{{call.summary}}"
)
_SHEET_COLUMNS = "{{now}}\n{{lead.name}}\n{{lead.phone}}\n{{lead.email}}\n{{lead.interest}}\n{{call.status}}\n{{call.temperature}}\n{{call.summary}}\n{{call.next_step}}"

NODE_TYPES: Dict[str, Dict[str, Any]] = {
    # ------------------------------------------------------------------ triggers
    "trigger.lead_webhook": {
        "category": "trigger", "label": "New lead from your form or CRM", "icon": "bolt",
        "desc": "Starts when your website form, landing page or CRM sends a lead to this workflow's webhook URL.",
        "outputs": ["out"],
        "fields": [],
    },
    "trigger.call_ended": {
        "category": "trigger", "label": "After an inbound call", "icon": "phone-in",
        "desc": "Starts when someone calls your number and the AI call ends (summary included).",
        "outputs": ["out"],
        "fields": [
            {"key": "min_duration_seconds", "label": "Ignore calls shorter than (seconds)", "type": "number", "default": 10,
             "help": "Skips hang-ups and wrong numbers."},
        ],
    },
    # ------------------------------------------------------------------ AI calling
    "call.ai_call": {
        "category": "calling", "label": "Call the lead with AI", "icon": "phone",
        "desc": "Your AI agent calls the lead. Uses your calling hours and retry settings from Integrations.",
        "outputs": ["completed", "not_completed"],
        "output_labels": {"completed": "Completed", "not_completed": "Not completed"},
        "fields": [
            {"key": "agent_id", "label": "AI agent", "type": "agent", "default": "",
             "help": "Leave empty to use your default agent."},
            {"key": "delay_minutes", "label": "Call after (minutes)", "type": "number", "default": 0},
        ],
    },
    # ------------------------------------------------------------------ logic
    "logic.wait": {
        "category": "logic", "label": "Wait", "icon": "clock",
        "desc": "Pauses this branch before the next step.",
        "outputs": ["out"],
        "fields": [{"key": "minutes", "label": "Wait (minutes)", "type": "number", "default": 5, "required": True}],
    },
    "logic.condition": {
        "category": "logic", "label": "If / else", "icon": "branch",
        "desc": "Sends the lead down the Yes or No branch.",
        "outputs": ["yes", "no"],
        "output_labels": {"yes": "Yes", "no": "No"},
        "fields": [
            {"key": "field", "label": "Check", "type": "select", "default": "call.temperature", "required": True,
             "options": [v["key"] for v in VARIABLES if v["key"] != "now"]},
            {"key": "operator", "label": "Condition", "type": "select", "default": "equals", "required": True,
             "options": ["equals", "not_equals", "contains", "not_contains", "is_empty", "is_not_empty", "greater_than", "less_than"]},
            {"key": "value", "label": "Value", "type": "text", "default": "hot"},
        ],
    },
    # ------------------------------------------------------------------ CRM & data
    "crm.webhook": {
        "category": "crm", "label": "Send to CRM (webhook)", "icon": "webhook",
        "desc": "POSTs the lead and call result to any CRM or tool: Zoho, Salesforce, Pipedrive, Zapier, Make, n8n...",
        "outputs": ["out"],
        "fields": [
            {"key": "url", "label": "Webhook URL (https)", "type": "text", "required": True},
            {"key": "method", "label": "Method", "type": "select", "default": "POST", "options": ["POST", "PUT", "PATCH"]},
            {"key": "auth_header", "label": "Authorization header (optional)", "type": "secret",
             "help": "e.g. Bearer abc123 or Zoho-oauthtoken ..."},
            {"key": "body", "label": "JSON body (optional)", "type": "textarea", "default": "",
             "help": "Leave empty to send everything (lead, call, summary, transcript) as JSON."},
        ],
    },
    "crm.hubspot": {
        "category": "crm", "label": "HubSpot", "icon": "hubspot",
        "desc": "Creates or updates the HubSpot contact and adds the call summary as a note.",
        "outputs": ["out"],
        "fields": [
            {"key": "token", "label": "HubSpot private app token", "type": "secret", "required": True,
             "help": "HubSpot → Settings → Integrations → Private apps. Scopes: crm.objects.contacts.write, crm.objects.contacts.read."},
        ],
    },
    "crm.leadsquared": {
        "category": "crm", "label": "LeadSquared", "icon": "crm",
        "desc": "Creates or updates the lead in LeadSquared (matched by email/phone) with the call summary.",
        "outputs": ["out"],
        "fields": [
            {"key": "host", "label": "API host", "type": "text", "default": "api-in21.leadsquared.com", "required": True,
             "help": "Settings → API and Webhooks → API host."},
            {"key": "access_key", "label": "Access key", "type": "secret", "required": True},
            {"key": "secret_key", "label": "Secret key", "type": "secret", "required": True},
            {"key": "source", "label": "Lead source", "type": "text", "default": "QwickCall AI"},
            {"key": "notes_field", "label": "Field for the call summary", "type": "text", "default": "mx_Notes",
             "help": "Schema name of a text field on the lead."},
        ],
    },
    "sheets.append": {
        "category": "crm", "label": "Add row to Google Sheet", "icon": "sheet",
        "desc": "Appends one row per lead. Share your sheet (Editor) with the QwickCall service account email first.",
        "outputs": ["out"],
        "fields": [
            {"key": "sheet_url", "label": "Google Sheet URL", "type": "text", "required": True},
            {"key": "tab", "label": "Tab name", "type": "text", "default": "Sheet1"},
            {"key": "columns", "label": "Columns (one per line)", "type": "textarea", "default": _SHEET_COLUMNS},
        ],
    },
    # ------------------------------------------------------------------ Calendar plugins
    "calendar.google": {
        "category": "calendar", "label": "Google Calendar", "icon": "calendar",
        "desc": "Creates a Google Calendar event/follow-up meeting for the lead.",
        "outputs": ["out"],
        "fields": [
            {"key": "calendar_id", "label": "Calendar ID", "type": "text", "default": "primary", "required": True,
             "help": "Use 'primary' or the calendar email/ID. Share calendar with the QwickCall service account (or provide OAuth token below)."},
            {"key": "oauth_token", "label": "Google OAuth access token (optional)", "type": "secret",
             "help": "Optional: leave empty to use the platform Google service account."},
            {"key": "title", "label": "Event title", "type": "text", "default": "Follow-up call: {{lead.name}}", "required": True},
            {"key": "description", "label": "Description", "type": "textarea", "default": _TEAM_EMAIL_BODY},
            {"key": "start_offset_minutes", "label": "Start after (minutes from now)", "type": "number", "default": 60},
            {"key": "duration_minutes", "label": "Duration (minutes)", "type": "number", "default": 30},
            {"key": "attendee_email", "label": "Invite attendee email (optional)", "type": "text", "default": "{{lead.email}}"},
        ],
    },
    "calendar.notion": {
        "category": "calendar", "label": "Notion Calendar", "icon": "notion",
        "desc": "Adds a dated entry to your Notion database (automatically appears in Notion Calendar).",
        "outputs": ["out"],
        "fields": [
            {"key": "token", "label": "Notion integration secret", "type": "secret", "required": True,
             "help": "Notion → Settings → Connections → Develop or manage integrations."},
            {"key": "database_id", "label": "Notion database ID", "type": "text", "required": True,
             "help": "32-character database ID from the Notion database URL. Share the database with your integration."},
            {"key": "title_property", "label": "Title property name", "type": "text", "default": "Name", "required": True},
            {"key": "date_property", "label": "Date property name", "type": "text", "default": "Date", "required": True},
            {"key": "title", "label": "Event title", "type": "text", "default": "{{lead.name}} · {{lead.interest}}", "required": True},
            {"key": "start_offset_minutes", "label": "Start after (minutes from now)", "type": "number", "default": 60},
            {"key": "duration_minutes", "label": "Duration (minutes)", "type": "number", "default": 30},
        ],
    },
    "calendar.calcom": {
        "category": "calendar", "label": "Cal.com Booking", "icon": "calendar",
        "desc": "Books a calendar slot via Cal.com (syncs with Google, Outlook & Notion Calendar).",
        "outputs": ["out"],
        "fields": [
            {"key": "api_key", "label": "Cal.com API key", "type": "secret", "required": True},
            {"key": "event_type_id", "label": "Event Type ID", "type": "number", "required": True,
             "help": "Numeric ID from your Cal.com event type URL."},
            {"key": "attendee_name", "label": "Attendee name", "type": "text", "default": "{{lead.name}}", "required": True},
            {"key": "attendee_email", "label": "Attendee email", "type": "text", "default": "{{lead.email}}", "required": True},
            {"key": "start_offset_minutes", "label": "Start after (minutes from now)", "type": "number", "default": 120},
            {"key": "timezone", "label": "Timezone", "type": "text", "default": "Asia/Kolkata"},
        ],
    },
    # ------------------------------------------------------------------ messages
    "send.email": {
        "category": "message", "label": "Send email", "icon": "mail",
        "desc": "Sends an email from your business (uses your email settings).",
        "outputs": ["out"],
        "fields": [
            {"key": "to", "label": "To", "type": "text", "required": True, "help": "Addresses or {{lead.email}}, comma-separated."},
            {"key": "subject", "label": "Subject", "type": "text", "required": True},
            {"key": "body", "label": "Message", "type": "textarea", "required": True},
        ],
    },
    "send.whatsapp": {
        "category": "message", "label": "Send WhatsApp", "icon": "whatsapp",
        "desc": "Sends a WhatsApp message. Messages to leads need a Meta-approved template.",
        "outputs": ["out"],
        "fields": [
            {"key": "to", "label": "To", "type": "text", "required": True, "help": "Numbers or {{lead.phone}}, comma-separated."},
            {"key": "template_name", "label": "Approved template name", "type": "text", "default": "",
             "help": "Required by WhatsApp for messages you start (e.g. to a new lead)."},
            {"key": "template_language", "label": "Template language", "type": "text", "default": "en"},
            {"key": "template_params", "label": "Template values (one per line)", "type": "textarea", "default": "{{lead.first_name}}"},
            {"key": "text", "label": "Message (no template)", "type": "textarea", "default": "",
             "help": "Plain text only reaches people who messaged you in the last 24 hours."},
        ],
    },
    "notify.slack": {
        "category": "message", "label": "Slack message", "icon": "slack",
        "desc": "Posts to a Slack channel through an incoming webhook.",
        "outputs": ["out"],
        "fields": [
            {"key": "webhook_url", "label": "Slack incoming webhook URL", "type": "secret", "required": True,
             "help": "Slack → Apps → Incoming Webhooks → Add to channel."},
            {"key": "text", "label": "Message", "type": "textarea", "default": _SLACK_TEXT, "required": True},
        ],
    },
}

# Palette entries: several are the same step with sensible defaults (e.g. "Email the lead" = send.email to {{lead.email}})
PALETTE: List[Dict[str, Any]] = [
    {"group": "Triggers", "type": "trigger.lead_webhook", "label": "New lead (form / CRM)"},
    {"group": "Triggers", "type": "trigger.call_ended", "label": "After inbound call"},
    {"group": "AI calling", "type": "call.ai_call", "label": "Call the lead"},
    {"group": "Logic", "type": "logic.wait", "label": "Wait"},
    {"group": "Logic", "type": "logic.condition", "label": "If / else"},
    {"group": "CRM & data", "type": "crm.webhook", "label": "Any CRM (webhook)"},
    {"group": "CRM & data", "type": "crm.hubspot", "label": "HubSpot"},
    {"group": "CRM & data", "type": "crm.leadsquared", "label": "LeadSquared"},
    {"group": "CRM & data", "type": "sheets.append", "label": "Google Sheets"},
    {"group": "Calendar", "type": "calendar.google", "label": "Google Calendar"},
    {"group": "Calendar", "type": "calendar.notion", "label": "Notion Calendar"},
    {"group": "Calendar", "type": "calendar.calcom", "label": "Cal.com Booking"},
    {"group": "Notify your team", "type": "send.email", "label": "Email the team",
     "config": {"to": "", "subject": "New lead: {{lead.name}} ({{call.temperature}})", "body": _TEAM_EMAIL_BODY}},
    {"group": "Notify your team", "type": "send.whatsapp", "label": "WhatsApp the team",
     "config": {"to": "", "template_name": "", "template_params": "",
                "text": "New lead {{lead.name}} {{lead.phone}}: {{call.status}}, {{call.temperature}}. {{call.summary}}"}},
    {"group": "Notify your team", "type": "notify.slack", "label": "Slack"},
    {"group": "Message the lead", "type": "send.email", "label": "Email the lead",
     "config": {"to": "{{lead.email}}", "subject": "Thanks for your enquiry, {{lead.first_name}}", "body": _LEAD_EMAIL_BODY}},
    {"group": "Message the lead", "type": "send.whatsapp", "label": "WhatsApp the lead",
     "config": {"to": "{{lead.phone}}", "template_name": "", "template_params": "{{lead.first_name}}", "text": ""}},
]

TRIGGER_TYPES = {k for k, v in NODE_TYPES.items() if v["category"] == "trigger"}
SECRET_FIELDS = {k: [f["key"] for f in v["fields"] if f["type"] == "secret"] for k, v in NODE_TYPES.items()}
SECRET_MASK = "••••••••"

MAX_NODES = 40
MAX_WORKFLOWS_PER_TENANT = 25


def default_config(node_type: str) -> Dict[str, Any]:
    return {f["key"]: f.get("default", "") for f in NODE_TYPES[node_type]["fields"]}


def public_catalog() -> Dict[str, Any]:
    return {"node_types": NODE_TYPES, "palette": PALETTE, "variables": VARIABLES, "secret_mask": SECRET_MASK}


def _node(nid: str, ntype: str, x: int, y: int, config: Dict[str, Any] = None, label: str = "") -> Dict[str, Any]:
    cfg = default_config(ntype)
    cfg.update(config or {})
    return {"id": nid, "type": ntype, "label": label, "config": cfg, "position": {"x": x, "y": y}}


def templates() -> List[Dict[str, Any]]:
    """Ready-made workflows the client can start from."""
    lead_flow = {
        "nodes": [
            _node("n1", "trigger.lead_webhook", 300, 30, label="New lead from your form"),
            _node("n2", "send.whatsapp", 20, 170, {"to": "{{lead.phone}}", "template_params": "{{lead.first_name}}"},
                  label="Confirm to the lead on WhatsApp"),
            _node("n3", "call.ai_call", 300, 170, label="Call the lead"),
            _node("n4", "crm.webhook", 0, 350, label="Save to CRM"),
            _node("n5", "sheets.append", 250, 350, label="Add to Google Sheet"),
            _node("n6", "send.email", 500, 350, {"to": "", "subject": "New lead: {{lead.name}} ({{call.temperature}})",
                                                 "body": _TEAM_EMAIL_BODY}, label="Email the sales team"),
            _node("n7", "logic.wait", 750, 350, {"minutes": 30}, label="Wait 30 minutes"),
            _node("n8", "send.email", 750, 500, {"to": "{{lead.email}}", "subject": "Sorry we missed you, {{lead.first_name}}",
                                                  "body": "Hi {{lead.first_name}},\n\nWe tried calling you about {{lead.interest}}. "
                                                          "Reply to this email or call us back whenever it suits you.\n\n{{business.name}}"},
                  label="Email the lead we missed them"),
        ],
        "edges": [
            {"from": "n1", "to": "n2", "handle": "out"},
            {"from": "n1", "to": "n3", "handle": "out"},
            {"from": "n3", "to": "n4", "handle": "completed"},
            {"from": "n3", "to": "n5", "handle": "completed"},
            {"from": "n3", "to": "n6", "handle": "completed"},
            {"from": "n3", "to": "n7", "handle": "not_completed"},
            {"from": "n7", "to": "n8", "handle": "out"},
        ],
    }
    missed = {
        "nodes": [
            _node("n1", "trigger.lead_webhook", 300, 40, label="New lead from your form"),
            _node("n2", "call.ai_call", 300, 190, label="Call the lead"),
            _node("n3", "notify.slack", 40, 360, label="Tell the sales team"),
            _node("n4", "logic.wait", 560, 360, {"minutes": 5}, label="Wait 5 minutes"),
            _node("n5", "send.whatsapp", 560, 520, {"to": "{{lead.phone}}", "template_name": "missed_call_followup",
                                                    "template_params": "{{lead.first_name}}"}, label="Send a WhatsApp follow-up"),
        ],
        "edges": [
            {"from": "n1", "to": "n2", "handle": "out"},
            {"from": "n2", "to": "n3", "handle": "completed"},
            {"from": "n2", "to": "n4", "handle": "not_completed"},
            {"from": "n4", "to": "n5", "handle": "out"},
        ],
    }
    inbound = {
        "nodes": [
            _node("n1", "trigger.call_ended", 300, 40, label="After an inbound call"),
            _node("n2", "sheets.append", 40, 200, label="Log the call in Google Sheets"),
            _node("n3", "logic.condition", 380, 200, {"field": "call.temperature", "operator": "equals", "value": "hot"},
                  label="Hot lead?"),
            _node("n4", "send.email", 260, 380, {"to": "", "subject": "Hot lead called: {{lead.phone}}", "body": _TEAM_EMAIL_BODY},
                  label="Email the team right away"),
        ],
        "edges": [
            {"from": "n1", "to": "n2", "handle": "out"},
            {"from": "n1", "to": "n3", "handle": "out"},
            {"from": "n3", "to": "n4", "handle": "yes"},
        ],
    }
    return [
        {"key": "lead_full", "name": "Call every new lead, update CRM and notify the team",
         "desc": "Confirm on WhatsApp, AI calls the lead, then CRM + Google Sheet + team email. Missed calls get a follow-up email.",
         "trigger_type": "trigger.lead_webhook", "graph": lead_flow},
        {"key": "missed_call", "name": "Follow up every missed call on WhatsApp",
         "desc": "AI calls the lead; Slack the team when it connects, WhatsApp the lead 5 minutes after a missed call.",
         "trigger_type": "trigger.lead_webhook", "graph": missed},
        {"key": "inbound_log", "name": "Log inbound calls and flag hot leads",
         "desc": "Every inbound call goes to Google Sheets; hot leads are emailed to the team.",
         "trigger_type": "trigger.call_ended", "graph": inbound},
    ]
