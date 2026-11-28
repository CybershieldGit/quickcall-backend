# QwickCall: UAT handover notes

Prepared 23 Nov 2026, after an end-to-end audit before handover. Domains, hosting and infrastructure belong to the deployment team and are not covered here.

## 1. Before UAT starts (required)

| # | Action | Why |
|---|--------|-----|
| 1 | Run `python3 -c "from app.db.init_db import init_database; init_database()"` against the UAT database once, before first start, and again after each release. | The app does not create or migrate tables on startup. This release also updates the schema: wallet and rate defaults, filling empty wallets with ₹0, and reserving the platform's own number. |
| 2 | Decide on `DEFAULT_TENANT_ID`. To keep today's behaviour, set `DEFAULT_TENANT_ID=cloudintellect`. | Calls to numbers that no client owns, public chat requests with no `tenant_id`, and WhatsApp messages to unknown business numbers used to go silently to the Cloud Intellect pilot. They now go to `DEFAULT_TENANT_ID`, or are refused if it is empty. If Cloud Intellect's number or WhatsApp number isn't mapped to it in `tenant_phone_numbers`, its line stops answering unless this is set. |
| 3 | Run the app as one process (no `--workers N`, one container replica). | SIP line registration, simultaneous-call counts, CRM call context and rate limits are held in memory. A second process registers the same SIP extensions again. |
| 4 | Set `EXOTEL_WEBHOOK_TOKEN`, `JWT_SECRET_KEY` (32+ characters), `SECRETS_ENCRYPTION_KEY`, `ADMIN_PASSWORD`, `ENVIRONMENT=production`. | Production refuses to start without `JWT_SECRET_KEY`. Without the Exotel token, all Exotel traffic is rejected in production. |
| 5 | Set the RP Digital variables, which are missing from `.env.example`: `RPDIGITAL_SIP_USER`, `RPDIGITAL_SIP_PASSWORD`, `RPDIGITAL_ASTERISK_HOST`, `RPDIGITAL_ASTERISK_PORT`, `RPDIGITAL_ASTERISK_PATH`, `RPDIGITAL_DID_NUMBER`. Also `REDIS_URL`. | RP Digital is the production carrier. |
| 6a | **Fix voice provider credit first.** On 24 Nov 2026, Sarvam returned 402 "credits exhausted", ElevenLabs was out of quota (1–17 credits left), and the free Edge voice was blocked (403). Only Deepgram worked. Either top up Sarvam (the production default for speech-to-text and voice, hosted in India), or set `STT_ENGINE=deepgram` and `TTS_ENGINE=deepgram`. Also upgrade Groq from the free tier, which fits only ~2 AI turns per minute across all calls. | Without this, calls either can't speak or fall back silently to slower engines and canned answers. |
| 6 | Set `WHATSAPP_PROVIDER` and `EMAIL_PROVIDER` to real providers (`meta`/`twilio`, `smtp`/`sendgrid`). | Both default to `mock`, which reports "sent" without delivering anything. |

## 2. What changed in this release (behaviour changes to test)

| Area | Before | Now |
|------|--------|-----|
| Exotel legacy URLs `/voicebot-connect`, `/passthru` (and the `/api/v1/` versions) | Answered without the webhook token. `/voicebot-connect` returned the secret token in its response. | `403` unless `?token=` matches. Exotel applets pointed at these URLs must include the token. |
| Public sign-up `POST /api/v1/tenant/register` | Caller could choose any plan, including `enterprise`, and BYOC. Wallet was left empty: the dashboard showed ₹500, but calls were refused. | Always `trial` plan, `master_pool` mode, wallet ₹0, rate = `DEFAULT_DIRECT_RETAIL_RATE_PER_MIN`. An admin upgrades the plan and tops up the wallet. |
| Platform number `+917935486072` (and `RPDIGITAL_DID_NUMBER`) | `available` in the number pool, so any client could claim it. | Marked `reserved` by `init_db` if not already assigned. |
| CRM webhook `POST /api/v1/crm/webhook/{tenant_id}` | Any reseller login could queue AI calls for any client. | A reseller can only do this for its own clients. Otherwise the tenant's webhook secret is required. |
| Voice preview `/api/sim/preview-tts` | No limits on paid TTS. | 300 characters max; 20 per 10 minutes per IP, 300 per hour overall. |
| Simulator test chats (`sim_…`) | Charged to the client's wallet like a phone call. | Recorded, never charged. |
| Call billing | "Call ended" was saved before the charge; a crash in between left the call permanently unbilled. | Both are saved together. On failure both roll back, and the next call-end event bills it. |
| WhatsApp bot | Every message went to Cloud Intellect. | Goes to the client that owns the receiving business number (matched against client numbers), else `DEFAULT_TENANT_ID`, else ignored and logged. |
| Public chat `tenant_id` omitted | Treated as Cloud Intellect. | Uses `DEFAULT_TENANT_ID`, or returns `400` if unset. |
| Active calls list | Showed chat, WhatsApp and simulator sessions as live calls. Sessions with no tenant appeared for every client. | Phone calls only, and only the client's own. |
| **New: Workflows** (sidebar → Workflows, or `/portal/workflows`) | Not available. | Clients build what happens after a lead or call on a canvas. A trigger ("New lead from your form/CRM" via its own webhook URL, or "After an inbound call") is followed by steps: call the lead with AI (branches on Completed / Not completed), wait, if/else, any CRM by webhook, HubSpot, LeadSquared, Google Sheets, email / WhatsApp / Slack to the team, and email / WhatsApp to the lead. There are three ready-made templates, test runs, and a step-by-step run history. Plan feature `workflows` is on for Growth, Business, Enterprise and Legacy clients. |

Each change has a regression test in `tests/test_uat_handover_fixes.py` (workflows: `tests/test_workflows.py`). Run the suite with `pytest -q`; it needs no external services.

## 3. UAT checklist for these changes

- [ ] Exotel inbound call connects with the token in the applet URL. Without the token, the call is refused.
- [ ] RP Digital inbound call to a client's number is answered as that client. A call to an unassigned number follows the `DEFAULT_TENANT_ID` decision.
- [ ] A new sign-up gets the trial plan and ₹0 wallet, and its calls are refused until an admin tops up. After a top-up, calls work and the wallet goes down by the call charge.
- [ ] A simulator conversation that ends with "bye" leaves the wallet unchanged.
- [ ] A reseller can queue a CRM call for its own client but not for another reseller's client.
- [ ] A WhatsApp message to a client's business number is answered as that client.
- [ ] The active calls screen shows only phone calls in progress.
- [ ] **Workflows setup:** set `GOOGLE_SERVICE_ACCOUNT_JSON` (a Google Cloud service account with the Sheets API enabled). The builder then shows its email for clients to share their sheet with. WhatsApp messages to leads need the Meta provider and an approved template. Emails need a real `EMAIL_PROVIDER`.
- [ ] **Workflows UAT:**
  - Create a workflow from the "Call every new lead…" template, fill in the highlighted steps, and switch it on.
  - Post a lead to its webhook URL (JSON or form fields with phone, name, email). The AI calls the lead.
  - When the call ends, the CRM webhook, Sheet row and team email all receive the call summary.
  - For an unanswered call, the follow-up email goes out after the wait.
  - Check that each step appears under Runs.
- [ ] **Workflows, inbound:** an "After an inbound call" workflow runs once per inbound call longer than its minimum duration. It does not run for simulator chats or outbound calls.

## 4. Known open items (not fixed; need a decision or more work)

| Item | Impact | Suggested owner |
|------|--------|-----------------|
| Frontend source code is not in the repository, only the compiled bundle in `static/assets/`. | The main dashboard can't be changed or rebuilt. This also blocks the proper fix for the voice preview below. | Product owner: commit the source |
| Workflows: the HubSpot, LeadSquared, Google Sheets and Meta-template steps follow each vendor's API documentation, but they haven't been run against live accounts (tests use mocks). | Test them in UAT with real client accounts first. Zoho, Salesforce, Pipedrive and others connect through the webhook step (directly or via Zapier/Make). | Dev + UAT |
| The **Workflows** sidebar item is added by `static/js/qwickcall-nav.js`, loaded from `static/index.html`, because the dashboard's source isn't in the repo. It sits under "Leads CRM Pipeline" (clients), "Sub-Client Accounts" (resellers) or "All Tenants" (admins); admins and resellers then pick a client. | If the dashboard is rebuilt, keep the `<script src="/js/qwickcall-nav.js">` line in `index.html`, or move the item into the dashboard source. The Workflows page uses the dashboard's own stylesheet: the server copies the `<link>` tags from `index.html` into it on every request, so it keeps matching after a rebuild. | Frontend, once source is available |
| Voice preview is rate-limited but still needs no login, because the compiled dashboard calls it without the login header. | Some paid-TTS exposure remains (capped). | Frontend, once source is available |
| No self-service payments, invoices or password reset. Admins can't suspend or delete clients or resellers, or remove pool numbers. A suspended client's login keeps working for up to 24h. | Manual operations during UAT. | Product decision |
| Pilot wording is hardcoded. Clients with no topic configured hear "Salesforce courses" on a language switch, and fallback names are "Cloud Intellect" / "Riya". iDigital Studies and Phono Tel facts live in code, not in their knowledge base. | New clients may hear pilot wording. Set `business_rules.topic_en` / `topic_hi` and `business_name` for every UAT client. | Dev |
| Outbound calls for a client with no number use the platform number as caller ID. | Wrong caller ID for those clients. | Dev |
| Own-carrier (BYOC) is partly built. "sip_trunk" mode does nothing. A client's own Exotel credentials are only used for transfers. Saving telephony settings without re-entering credentials erases them. | Don't put BYOC in UAT scope. | Dev |
| Exotel inbound doesn't check the inbound-calls feature or the simultaneous-call limit, and its "line unavailable" message is cut off. | Exotel is the secondary carrier. | Dev (low) |
| `/api/v1/chat/send-brochure` ignores the brochure plan features and always reports success. | Misleading result. | Dev |
| Minutes after a transfer to a human are not billed (the AI leg is). | Business decision. | Product owner |
| Two clients claiming the same free number at the same instant can overwrite each other. | Rare. | Dev (low) |
