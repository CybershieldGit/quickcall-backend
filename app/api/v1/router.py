"""
QwickCall Enterprise API Router (v1)
Consolidates Telephony WebSockets, Conversational Chat, Portals, Analytics & Simulator
"""
from fastapi import APIRouter

from app.api.v1.telephony import exotel_voice, exotel_stream, sip_stream, outbound
from app.api.v1.chat import chat_router, whatsapp_webhook, demo_personas
from app.api.v1.portals import tenant_portal, admin_portal, reseller_portal
from app.api.v1.analytics import analytics
from app.api.v1.simulator import simulator
from app.api.v1.integrations import crm_router
from app.api.v1.portals import entitlements_router, credits_router
from app.api.v1.workflows import router as workflows_router

api_router = APIRouter()

# 1. Telephony WebSockets & Webhooks
api_router.include_router(exotel_voice.router)
api_router.include_router(exotel_stream.router)
api_router.include_router(sip_stream.router)
api_router.include_router(outbound.router)

# 2. Conversational Chat Agent & WhatsApp Webhook
api_router.include_router(chat_router.router)
api_router.include_router(whatsapp_webhook.router)
api_router.include_router(demo_personas.router)  # landing-page sample counselors

# 3. Management & Partner Portals
# (plan/feature routes first so their fixed paths win over the portals' parameterised ones)
api_router.include_router(entitlements_router.admin_router)
api_router.include_router(entitlements_router.tenant_router)
api_router.include_router(credits_router.router)
api_router.include_router(tenant_portal.router)
api_router.include_router(admin_portal.router)
api_router.include_router(reseller_portal.router)

# 4. Telemetry & Analytics
api_router.include_router(analytics.router)

# 5. Testing Simulator Sandbox
api_router.include_router(simulator.router)

# 6. CRM integration (lead webhook -> AI call -> result callback)
api_router.include_router(crm_router.router)

# 7. Client workflows (lead/call -> AI call -> CRM, Sheets, email, WhatsApp, Slack)
api_router.include_router(workflows_router.router)
