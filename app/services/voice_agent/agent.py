"""
Enterprise Voice Agent — State Machine & Call Orchestrator
States: GREETING -> MAIN_LOOP -> ESCALATION_ATTEMPT -> LEAD_CAPTURE -> COMPLETED
"""
import logging
import re
from typing import Dict, Any, Optional, Tuple, List

from app.config import settings

logger = logging.getLogger("qwickcall.voice_agent")
from app.services.tenant.tenant_service import (
    load_tenant_config, load_agent_config, resolve_tenant_from_did, resolve_did_route,
    get_current_escalation_number, get_tenant_escalation_target,
    normalize_tenant_id
)
from app.services.telemetry.call_logger import (
    log_call_start, log_call_end, log_transcript, log_lead
)
from app.services.voice_agent.intent_detector import (
    detect_escalation_intent, check_repeated_confusion, is_farewell_utterance, is_agent_farewell,
    GUARDRAIL_KEYWORDS, is_off_topic_or_troll_query, get_tenant_off_topic_reply,
    detect_brochure_intent, detect_confirmation_intent, agent_asked_wrap_up
)
from app.services.messaging.brochure_service import (
    extract_phone_number, extract_email_address, format_phone_for_speech, format_email_for_speech,
    send_brochure
)
from app.services.ai.llm_service import call_llm, call_llm_stream
from app.services.telemetry.summarizer import generate_executive_summary

from app.core.session_store import (
    DISTRIBUTED_SESSIONS, save_session, get_session, update_session
)

# Distributed session store proxy (persisted to Redis, compatible with SESSIONS dict)
SESSIONS: Dict[str, Dict[str, Any]] = DISTRIBUTED_SESSIONS

# Backward-compatible alias exports for routers
_resolve_tenant_from_did = resolve_tenant_from_did
_resolve_did_route = resolve_did_route
_log_call_end = log_call_end


def _get_business_info(tenant_id: str, config: Optional[Dict] = None) -> tuple:
    """Extracts (business_name, advisor_name) dynamically from tenant config."""
    cfg = config or load_tenant_config(tenant_id) or {}
    b_name = cfg.get("business_name")
    tid = normalize_tenant_id(tenant_id)

    if not b_name:
        if tid in ("cloudintellect", "ci"):
            b_name = "Cloud Intellect"
        elif tid == "phonotel":
            b_name = "Phono Tel"
        else:
            b_name = "Cloud Intellect"

    advisor = cfg.get("advisor_name") or cfg.get("agent_name") or cfg.get("business_rules", {}).get("agent_name") or cfg.get("business_rules", {}).get("advisor_name")
    if not advisor:
        persona = cfg.get("persona", "")
        import re
        m = re.search(r"You are (?:named |called )?['\"]?([A-Z][a-z]+)['\"]?", persona)
        if m and m.group(1).lower() not in ("a", "an", "the", "helpful", "friendly", "professional", "polite"):
            advisor = m.group(1)
        elif tid == "phonotel":
            advisor = "Rohan"
        else:
            advisor = "Riya"

    return b_name, advisor


def _is_ids_tenant(tenant_id: str) -> bool:
    tid = normalize_tenant_id(tenant_id)
    return False


def _tenant_topic(tenant_id: str, config: Optional[Dict], lang: str) -> str:
    """Spoken phrase for what this tenant's line is about (never leaks another tenant's domain)."""
    cfg = config or {}
    rules = cfg.get("business_rules", {}) or {}
    key = "topic_en" if (lang or "").startswith("en") else "topic_hi"
    if rules.get(key):
        return rules[key]
    tid = normalize_tenant_id(tenant_id)
    if tid in ("cloudintellect", "ci"):
        return "our Salesforce programs" if key == "topic_en" else "Salesforce courses"
    if tid in ("idigitalstudies", "cl_idigitalstudie_82d5", "ids"):
        return "our digital marketing courses" if key == "topic_en" else "digital marketing courses"
    context_text = f"{cfg.get('business_name', '')} {cfg.get('persona', '')} {cfg.get('greeting', '')}".lower()
    if "digital marketing" in context_text:
        return "our digital marketing courses" if key == "topic_en" else "digital marketing courses"
    if "salesforce" in context_text:
        return "our Salesforce programs" if key == "topic_en" else "Salesforce courses"
    return "our programs and services" if key == "topic_en" else "hamare programs aur services"


def get_tenant_greeting(tenant_id: str, config: Optional[Dict] = None) -> str:
    cfg = config or load_tenant_config(tenant_id) or {}
    custom_greeting = cfg.get("greeting") or cfg.get("business_rules", {}).get("greeting")
    if custom_greeting:
        return custom_greeting.strip()
    b_name, advisor = _get_business_info(tenant_id, cfg)
    tid = normalize_tenant_id(tenant_id)
    if tid in ("cloudintellect", "ci"):
        return "Hi, thanks for calling Cloud Intellect, this is Riya. How can I help you today?"
    return f"Hi, thanks for calling {b_name}, this is {advisor}. How can I help you today?"


def get_outbound_greeting(tenant_id: str, config: Optional[Dict], lead: Optional[Dict] = None) -> str:
    """
    Opener for calls WE place (inbound greeting says "thanks for calling", which is wrong here).
    Asks permission to talk, as a person would. Tenants can override with business_rules['outbound_greeting'],
    using {first_name}, {name}, {advisor}, {business}, {interest}.
    """
    cfg = config or {}
    lead = lead or {}
    b_name, advisor = _get_business_info(tenant_id, cfg)
    name = re.sub(r"[^\w .'-]", "", str(lead.get("name") or "")).strip()[:60]
    first = name.split()[0] if name else ""
    interest = re.sub(r"[^\w .,&'+-]", "", str(lead.get("interest") or "")).strip()[:80]
    template = (cfg.get("business_rules", {}) or {}).get("outbound_greeting")
    if template:
        try:
            return template.format(first_name=first or "there", name=name or "there", advisor=advisor,
                                   business=b_name, interest=interest or "our programs").strip()
        except (KeyError, IndexError, ValueError):
            pass
    hello = f"Hi {first}, this is {advisor}" if first else f"Hi, this is {advisor}"
    if interest:
        return f"{hello} from {b_name}. You'd shown interest in {interest}, so I thought I'd give you a quick call. Is this a good time to talk?"
    return f"{hello} calling from {b_name}. You'd enquired with us recently. Is this a good time to talk for a couple of minutes?"


LANGUAGE_CONFIRMATIONS = {
    "hi-IN": "Haan ji, bilkul! Hindi mein baat karte hain. Bataiye, kya jaanna chahenge?",
    "en-IN": "Of course, let's continue in English. How can I help you today?"
}

INDIC_SCRIPTS = {
    "hi-IN": ["हिंदी", "हिन्दी"]
}

LATIN_PATTERNS = [
    ("hi-IN", [r"\bhindi\b", r"\bhinglish\b", r"hindi\s*me(?:in)?\s*(?:bolo|baat)", r"hindi\s*mai", r"speak.*hindi", r"talk.*hindi", r"hindi\s*please"]),
    ("en-IN", [r"\benglish\b", r"\bangrezi\b", r"\bangreji\b", r"speak.*english", r"talk.*english", r"in\s*english", r"only\s*english", r"english\s*please"])
]


def detect_language_switch_intent(user_text: str, tenant_id: str = "", config: Optional[Dict] = None) -> Optional[Tuple[str, str]]:
    """
    Bilingual intent detector for caller language selection between Hindi and English.
    Protects substantive syllabus questions from false switches.
    """
    import re
    clean = user_text.lower().strip()
    words = clean.split()
    if not words:
        return None

    # Protect questions about syllabus / course medium of instruction
    teaching_markers = {"taught", "teach", "sikhate", "padhate", "sikhaya", "sikhaoge", "curriculum", "syllabus", "available in"}
    if any(m in clean for m in teaching_markers) and any(w in clean for w in ["in english", "in hindi"]):
        return None

    # 1. Native Indic Script Check (Hindi)
    def _confirm(lang: str) -> str:
        if not config or _is_ids_tenant(tenant_id):
            return LANGUAGE_CONFIRMATIONS[lang]
        topic = _tenant_topic(tenant_id, config, lang)
        if lang.startswith("en"):
            return f"Of course, let's continue in English. What would you like to know about {topic}?"
        return f"Haan ji, bilkul! Hindi mein baat karte hain. Bataiye, {topic} ke baare mein kya jaanna hai?"

    # Other languages: "Tamil please", "Telugu mein baat karo"; and English/Hindi asked for in another script
    from app.services.ai import languages as _langs
    other = _langs.requested_language(user_text)
    if other:
        return other, _langs.CONFIRMATIONS[other]
    core = _langs.native_core_request(user_text)
    if core:
        return core, _confirm(core)

    for lang, markers in INDIC_SCRIPTS.items():
        if any(m in clean for m in markers):
            return lang, _confirm(lang)

    # 2. Latin / Hinglish requests. The caller must be asking the AGENT to use a language: either a bare short
    # reply ("English", "Hindi please") or a speak/talk/explain verb aimed at it. Previously any mention plus a
    # common word ("want", "please", "can you") switched language, so "I want to know if classes are in English"
    # or "Do you have Hindi speaking trainers?" got "Of course, let's continue in English" instead of an answer.
    lang_word = {"hindi": "hi-IN", "hinglish": "hi-IN", "english": "en-IN", "angrezi": "en-IN", "angreji": "en-IN"}
    words = re.findall(r"[a-z]+", clean)
    found = [lang_word[w] for w in words if w in lang_word]
    if not found:
        return None
    lang = found[-1]
    # "English nahi aati" / "I don't know English" means: switch to the OTHER language
    m = re.search(r"\b(hindi|english|angrezi|angreji)\s+(?:nahi|nhi)\s+(?:aati|aata|aate|samajh)|"
                  r"\b(?:don'?t|do\s+not|can'?t)\s+(?:know|understand|speak)\s+(hindi|english)\b", clean)
    if m:
        named = lang_word[(m.group(1) or m.group(2))]
        other = "hi-IN" if named == "en-IN" else "en-IN"
        return other, _confirm(other)
    verbs = r"(?:speak|talk|switch|continue|converse|reply|answer|explain|tell)\w*|baat|bol\w*|samjha\w*|bata\w*"
    asked = (
        (len(words) <= 3 and all(w in lang_word or w in {"please", "plz", "only", "in", "me", "mein", "ok", "okay", "ji", "haan", "yes", "sir", "madam"} for w in words))
        or re.search(rf"\b(?:{verbs})\b(?:\s+\w+){{0,3}}?\s+(?:in\s+)?(?:hindi|hinglish|english|angrezi|angreji)\b", clean)
        or re.search(rf"\b(?:hindi|hinglish|english|angrezi|angreji)\s+(?:me|mein|mai|main)\s+(?:hi\s+)?(?:{verbs})", clean)
        or re.search(r"\b(?:in\s+)?(?:hindi|english)\s+(?:please|plz)\s*$", clean)
    )
    if asked:
        return lang, _confirm(lang)
    return None


def detect_direct_language_choice(user_text: str, tenant_id: str = "", config: Optional[Dict] = None) -> Optional[Tuple[str, str]]:
    """Backwards-compatible wrapper delegating to universal detector."""
    return detect_language_switch_intent(user_text, tenant_id=tenant_id, config=config)


def detect_explicit_language_switch(user_text: str) -> Optional[Tuple[str, str]]:
    """Backwards-compatible wrapper delegating to universal detector."""
    return detect_language_switch_intent(user_text)


def get_tenant_audible_reply(tenant_id: str, config: Optional[Dict] = None, session_lang: str = "hi-IN") -> str:
    lang = session_lang or "hi-IN"
    if lang.startswith("en"):
        return "Yes, I can hear you perfectly! Go ahead."
    return "Haan ji, aapki aawaz bilkul clear aa rahi hai. Boliye!"


def get_tenant_identity_reply(tenant_id: str, config: Optional[Dict] = None, session_lang: str = "hi-IN",
                              session: Optional[Dict] = None, user_text: str = "") -> str:
    """Who-am-I answer. Sincere 'are you an AI / real person?' questions get an honest, relaxed answer."""
    from app.services.voice_agent.intent_detector import is_ai_identity_question
    b_name, advisor = _get_business_info(tenant_id, config)
    lang = session_lang or "hi-IN"
    is_en = lang.startswith("en")
    cfg = config or {}
    topic = _tenant_topic(tenant_id, cfg, lang)

    count = 0
    if session is not None:
        count = session.get("identity_query_count", 0)
        session["identity_query_count"] = count + 1

    if user_text and is_ai_identity_question(user_text):
        if is_en:
            replies = [
                f"Good question! I'm {advisor}, {b_name}'s AI assistant. I can help with pretty much anything about {topic}, "
                "and if you'd rather speak to one of our human counselors, just say so and I'll connect you.",
                f"Yes, I'm an AI assistant for {b_name}. Happy to keep helping, or I can get a human counselor on the line for you.",
            ]
        else:
            replies = [
                f"Accha sawal hai! Main {advisor} hoon, {b_name} ki AI assistant. {topic} ke baare mein main poori help kar sakti hoon, "
                "aur agar aap human counselor se baat karna chahein toh bas boliye, main connect kar dungi.",
                f"Haan ji, main {b_name} ki AI assistant hoon. Main help karti rahun, ya aapko human counselor se connect kar doon?",
            ]
        return replies[min(count, len(replies) - 1)]

    role = (cfg.get("role_title") or cfg.get("business_rules", {}).get("role_title") or "advisor").strip()
    if is_en:
        replies = [
            f"This is {advisor}, {role} here at {b_name}. I help people figure out the right path with {topic}. What can I help you with?",
            f"It's {advisor} from {b_name}! Tell me what you're looking for and we'll take it from there.",
        ]
    else:
        replies = [
            f"Main {advisor} hoon, {b_name} se {role}. {topic} mein sahi direction chunne mein main help karti hoon. Bataiye, kya jaanna hai?",
            f"Main {b_name} se {advisor} bol rahi hoon! Bataiye aap kya dhoondh rahe hain, wahi se shuru karte hain.",
        ]
    return replies[min(count, len(replies) - 1)]


def get_tenant_affirmative_reply(tenant_id: str, config: Optional[Dict] = None, session_lang: str = "hi-IN") -> str:
    lang = session_lang or "hi-IN"
    topic = _tenant_topic(tenant_id, config, lang)
    if lang.startswith("en"):
        return "Hi! Yes, I'm right here. What can I help you with?"
    return "Haan ji, main sun rahi hoon. Bataiye, kya help kar sakti hoon?"


def get_tenant_farewell_reply(tenant_id: str, config: Optional[Dict] = None, session_lang: str = "hi-IN") -> str:
    b_name, _ = _get_business_info(tenant_id, config)
    lang = session_lang or "hi-IN"
    if lang.startswith("en"):
        return "It was really nice talking to you! If anything else comes up, just give us a call anytime. Take care, bye!"
    return "Aapse baat karke accha laga! Kuch bhi aur poochna ho toh kabhi bhi call kar lijiye. Take care, bye!"


_HEARD_BADLY = [
    r"\brepeat\s+(?:that|it|again|please|once|the\s+last)\b", r"^(?:please\s+)?repeat$", r"\bsay\s+(?:that|it)\s+again\b",
    r"\bsay\s+again\b", r"\bcome\s+again\b", r"^pardon\b", r"\bwhat\s+did\s+you\s+(?:just\s+)?say\b(?!\s+about)",
    r"\b(?:didn\'?t|couldn\'?t|did\s+not|could\s+not|can\'?t)\s+(?:hear|catch)\b", r"\bkya\s*(?:bola|bole|kaha)\b",
    r"\b(?:dobara|phir\s*se|phirse)\s*(?:bolo|boliye|bolna|bata|batao|bataiye)\b", r"\b(?:awaz|aawaz)\s*(?:cut|kat|nahi|nhi)\b",
    r"\bsunai\s+nahi\b",
]
_DID_NOT_UNDERSTAND = [
    r"(?:kuch\s+)?(?:bhi\s+)?(?:nahi|nhi)\s+(?:kuch\s+)?(?:bhi\s+)?samajh", r"samajh\s*(?:mein|me)?\s*(?:nahi|nhi)",
    r"samjha\s*(?:nahi|nhi)", r"samjhe\s*(?:nahi|nhi)", r"(?:nahi|nhi)\s+samjh", r"palle\s*(?:nahi|nhi)\s*pad",
    r"\b(?:didn\'?t|did\s+not|don\'?t|do\s+not|couldn\'?t)\s+(?:understand|get\s+(?:it|that|you))\b", r"\bnot\s+clear\b", r"\bconfus",
]


def classify_repeat_request(clean_text: str) -> Optional[str]:
    """
    'repeat'   -> caller didn't HEAR it: replay the last line.
    'rephrase' -> caller didn't UNDERSTAND it: let the LLM re-explain simply with full context.
    None       -> a normal utterance. Long sentences that merely contain these words ("Can I repeat the course?",
                  "I'm not able to understand coding, can I still join?") are real questions, not repeat requests.
    """
    t = (clean_text or "").lower().strip()
    if not t:
        return None
    words = re.findall(r"[a-z0-9']+", t)
    short = len(words) <= 6
    if any(re.search(p, t) for p in _HEARD_BADLY) and (short or re.search(r"\b(?:that|again|aapne|you\s+said)\b", t)):
        return "repeat"
    if short and any(re.search(p, t) for p in _DID_NOT_UNDERSTAND):
        return "rephrase"
    return None


def is_repeat_or_clarify_request(clean_text: str) -> bool:
    """Backwards-compatible: True for both 'didn't hear' and 'didn't understand'."""
    return classify_repeat_request(clean_text) is not None


def is_inaudible_or_noisy_utterance(user_clean: str) -> bool:
    """Detects if caller audio is pure line noise, breathing, or inaudible fragments."""
    clean = user_clean.lower().strip()
    if not clean:
        return True
    noise_markers = {"[noise]", "[inaudible]", "(noise)", "(inaudible)", "[music]", "[cough]", "[laughter]"}
    if any(m in clean for m in noise_markers):
        return True
    words = clean.split()
    if len(words) == 1 and words[0] in {"uh", "um", "ah", "er", "mm", "mmm", "shh", "huh", "ohh"}:
        return True
    return False


def get_tenant_repeat_reply(tenant_id: str, config: Optional[Dict], session: Dict) -> str:
    """Repeats the last substantive message spoken by the AI advisor with a simple, polite intro."""
    last_msg = ""
    for h in reversed(session.get("history", [])):
        if h.get("role") == "assistant" and h.get("content"):
            c = h["content"].strip()
            if not c.startswith("Maaf kijiye") and not c.startswith("Sorry") and not c.startswith("I'm sorry"):
                last_msg = c
                break
    curr_lang = session.get("language", "en-IN")
    topic = _tenant_topic(tenant_id, config, curr_lang)
    if curr_lang.startswith("en"):
        return f"Sure, no problem. {last_msg}" if last_msg else f"I'm right here. What would you like to know about {topic}?"
    return f"Haan ji, main phir se batati hoon. {last_msg}" if last_msg else f"Main sun rahi hoon, bataiye {topic} ke baare mein kya jaanna hai?"


def get_tenant_noise_reply(tenant_id: str, config: Optional[Dict], session: Dict) -> str:
    """Politely informs the caller about heavy background noise and asks them to move to a quiet place."""
    curr_lang = session.get("language", "en-IN")
    if curr_lang.startswith("en"):
        return "Sorry, there's a bit of background noise on your side. Could you move somewhere a little quieter and say that again?"
    return "Sorry, aapki side thoda background noise aa raha hai. Thodi shaant jagah se ek baar phir bolenge?"




def apply_stt_corrections(text: str, config: Optional[Dict]) -> str:
    """
    Fixes words phone-line speech recognition reliably mishears for this tenant (brand and product names,
    e.g. 'phase four' -> 'Salesforce'). Configured per tenant in business_rules['stt_corrections'].
    """
    if not text:
        return text
    corrections = ((config or {}).get("business_rules", {}) or {}).get("stt_corrections") or {}
    for wrong, right in corrections.items():
        if wrong and right:
            text = re.sub(rf"(?<![\w]){re.escape(wrong)}(?![\w])", right, text, flags=re.IGNORECASE)
    return text


IDENTITY_QUESTIONS = {"your name", "whats your name", "what is your name", "who is this", "who are you", "who am i talking to"}
OPENING_HELLOS = {"hello", "hi", "hey", "hello hello", "hello yes", "yes hello", "hello ji", "haan hello", "hello haan", "namaste"}


class VoiceAgent:
    def __init__(self, call_id: str, tenant_id: str = "cloudintellect", caller_number: str = "unknown", agent_id: Optional[str] = None):
        self.call_id = call_id
        self.tenant_id = normalize_tenant_id(tenant_id)
        self.agent_id = agent_id

        existing_sess = get_session(call_id)
        if not existing_sess:
            # Outbound calls (dashboard or CRM webhook) carry optional lead context registered at dial time
            call_ctx = None
            if str(call_id).startswith("sip_out_"):
                from app.services.integrations.crm import pop_call_context
                call_ctx = pop_call_context(call_id) or {}
                agent_id = agent_id or call_ctx.get("agent_id")
            config = load_tenant_config(tenant_id, agent_id=agent_id) or {
                "persona": "You are a helpful advisor.",
                "business_name": "Customer Care",
                "business_rules": {},
                "escalation_number": settings.DEFAULT_ESCALATION_NUMBER,
                "guardrail_topics": []
            }
            resolved_aid = agent_id or config.get("agent_id")
            lead_ctx = (call_ctx or {}).get("lead") or {}
            if call_ctx is not None:
                greeting_msg = get_outbound_greeting(tenant_id, config, lead_ctx)
            else:
                greeting_msg = get_tenant_greeting(tenant_id, config)
            sess_data = {
                "state": "GREETING",
                "language": "en-IN",
                "tenant_id": tenant_id,
                "agent_id": resolved_aid,
                "caller_number": caller_number,
                "config": config,
                "history": [{"role": "assistant", "content": greeting_msg}],
                "turn_index": 1,
                "escalation_number": config.get("escalation_number", settings.DEFAULT_ESCALATION_NUMBER),
                "escalation_attempted": False,
                "transfer_accepted": False,
                "lead_name": None,
                "lead_phone": caller_number,
                "lead_reason": None,
                "lead_step": "name",
                "direction": "outbound" if call_ctx is not None else "inbound",
                "lead_context": lead_ctx,
                "crm_request_id": (call_ctx or {}).get("crm_request_id"),
            }
            if lead_ctx.get("name"):
                sess_data["lead_name"] = lead_ctx["name"]
            save_session(call_id, sess_data)
            log_call_start(call_id, tenant_id, caller_number, agent_id=resolved_aid)
            log_transcript(call_id, tenant_id, 0, "agent", greeting_msg)

        self.session = get_session(call_id) or {}
        self.agent_id = self.session.get("agent_id") or agent_id
        self.config = self.session.get("config") or load_tenant_config(tenant_id, agent_id=self.agent_id) or {}

    def get_greeting(self) -> str:
        # The greeting chosen at session creation (outbound calls get a personalised opener)
        hist = self.session.get("history") or []
        if hist and hist[0].get("role") == "assistant" and hist[0].get("content"):
            return hist[0]["content"]
        return get_tenant_greeting(self.tenant_id, self.config)

    def process_turn(self, user_speech: str) -> Dict[str, Any]:
        session = self.session
        state = session["state"]
        user_clean = apply_stt_corrections(user_speech.strip(), self.config)
        turn_idx = session["turn_index"]

        log_transcript(self.call_id, self.tenant_id, turn_idx, "caller", user_clean)
        session["turn_index"] += 1
        session["history"].append({"role": "user", "content": user_clean})

        cleaned_words = "".join([c for c in user_clean.lower() if c.isalnum() or c.isspace()]).strip()

        # Language Selection or Mid-Call Switch (Active on every turn)
        switch_choice = detect_language_switch_intent(user_clean, self.tenant_id, self.config)
        if switch_choice and len(re.findall(r"[\w']+", user_clean)) <= 3:
            chosen_lang, switch_reply = switch_choice
            session["language"] = chosen_lang
            if state != "LEAD_CAPTURE":
                session["state"] = "MAIN_LOOP"
            save_session(self.call_id, session)
            self._log_agent(switch_reply)
            return {"response": switch_reply, "is_final": False, "state": "MAIN_LOOP", "escalate": False}
        elif switch_choice:
            session["language"] = switch_choice[0]
        else:
            # Auto-detect language from caller utterance: English vs Hinglish
            from app.services.ai.tts_engine import _detect_sarvam_language
            neutral_tokens = {"hello", "hi", "hey", "ok", "okay", "yes", "yeah", "yep", "hmm", "haan", "accha", "ji"}
            user_tokens = user_clean.lower().strip().split()
            giving_details = state == "LEAD_CAPTURE" and session.get("lead_step") in ("name", "phone")
            if not giving_details and not (len(user_tokens) == 1 and user_tokens[0] in neutral_tokens):
                from app.services.ai.languages import caller_language
                detected_caller_lang = caller_language(_detect_sarvam_language(user_clean), session.get("language"))
                if detected_caller_lang:
                    session["language"] = detected_caller_lang
                    save_session(self.call_id, session)

        curr_lang = session.get("language", "en-IN")

        # Active brochure dispatch flow takes priority
        brochure_ctx = session.get("brochure_context")
        if brochure_ctx and brochure_ctx.get("active"):
            brochure_res = self._handle_brochure_turn(user_clean, curr_lang)
            if brochure_res:
                self._log_agent(brochure_res["response"])
                return brochure_res

        # Fast-paths: Audio check / caller identity check / simple affirmative
        if cleaned_words in {"am i audible", "am i audible now", "can you hear me", "are you able to hear me", "hello can you hear me"}:
            reply = get_tenant_audible_reply(self.tenant_id, self.config, curr_lang)
            self._log_agent(reply)
            return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        from app.core.intent_detector import is_identity_or_bot_query
        if is_identity_or_bot_query(user_clean) or cleaned_words in IDENTITY_QUESTIONS:
            reply = get_tenant_identity_reply(self.tenant_id, self.config, curr_lang, session=session, user_text=user_clean)
            self._log_agent(reply)
            return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        if session["turn_index"] <= 3 and cleaned_words in OPENING_HELLOS and session.get("direction") != "outbound":
            reply = get_tenant_affirmative_reply(self.tenant_id, self.config, curr_lang)
            self._log_agent(reply)
            return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        if classify_repeat_request(cleaned_words) == "repeat":
            reply = get_tenant_repeat_reply(self.tenant_id, self.config, session)
            self._log_agent(reply)
            return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        # Check if caller explicitly signals farewell
        last_agent = self._last_agent_message()
        if is_farewell_utterance(user_clean, last_agent_message=last_agent):
            farewell = get_tenant_farewell_reply(self.tenant_id, self.config, curr_lang)
            session["state"] = "COMPLETED"
            self._log_agent(farewell)
            self.save_pending_lead()
            log_call_end(self.call_id, self._end_outcome("completed_graceful_exit"), False)
            return {"response": farewell, "is_final": True, "state": "COMPLETED"}

        # Counter off-topic, trash, or trolling questions
        off_topic = is_off_topic_or_troll_query(user_clean)
        if off_topic:
            category, reason = off_topic
            strikes = session.get("off_topic_strikes", 0) + 1
            session["off_topic_strikes"] = strikes
            reply, should_disconnect = get_tenant_off_topic_reply(
                self.tenant_id, self.config, curr_lang, strike_count=strikes, category=category
            )
            self._log_agent(reply)
            if should_disconnect:
                session["state"] = "COMPLETED"
                save_session(self.call_id, session)
                log_call_end(self.call_id, "completed_troll_disconnect", False)
                return {"response": reply, "is_final": True, "state": "COMPLETED"}
            else:
                session["state"] = "MAIN_LOOP"
                save_session(self.call_id, session)
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        # Check new brochure dispatch request
        brochure_res = self._handle_brochure_turn(user_clean, curr_lang)
        if brochure_res:
            self._log_agent(brochure_res["response"])
            return brochure_res

        # Check escalation triggers
        escalation = None
        repeated_confusion = False
        if not session.get("escalation_attempted", False):
            escalation = detect_escalation_intent(user_clean)
            repeated_confusion = check_repeated_confusion(session["history"], user_clean)

        if escalation or repeated_confusion:
            esc_num, dept_name = get_tenant_escalation_target(self.tenant_id, user_clean)
            reason = escalation[0] if escalation else "repeated_confusion"
            spoken_msg = f"Of course, let me get you over to our {dept_name} team right now. Just stay on the line for a moment."
            session["escalation_number"] = esc_num
            print(f"[VoiceAgent] Escalation triggered: {reason} | Dept: {dept_name} | Target: {esc_num} | Caller speech: '{user_clean}'")
            session["state"] = "ESCALATION_ATTEMPT"
            session["escalation_attempted"] = True
            self._log_agent(spoken_msg)
            return {
                "response": spoken_msg,
                "is_final": False,
                "state": "ESCALATION_ATTEMPT",
                "escalation_number": esc_num,
                "escalate": True
            }

        if state in ("GREETING", "MAIN_LOOP"):
            session["state"] = "MAIN_LOOP"
            return self._main_loop_response(user_clean)

        elif state == "ESCALATION_ATTEMPT":
            self._begin_lead_capture()
            agent_text = "I'm sorry, it looks like our counselors are all on other calls right now. Can I take your name so they can call you back first?"
            self._log_agent(agent_text)
            return {"response": agent_text, "is_final": False, "state": "LEAD_CAPTURE"}

        elif state == "LEAD_CAPTURE":
            res = self._handle_lead_capture(user_clean)
            if res.get("answer_first"):
                res["response"] = f"{call_llm(session, user_clean, reserve_chars=len(res['response']))} {res['response']}".strip()
            self._log_agent(res["response"])
            return res

        else:  # COMPLETED
            b_name = self.config.get("business_name") or "our team"
            return {"response": f"Thank you for calling {b_name}. Have a great day!", "is_final": True, "state": "COMPLETED"}

    def _main_loop_response(self, user_query: str) -> Dict[str, Any]:
        """Answer caller query directly from knowledge base via LLM."""
        agent_text = call_llm(self.session, user_query)
        from app.core.tts_engine import _detect_sarvam_language
        from app.services.ai.languages import caller_language
        detected_lang = caller_language(_detect_sarvam_language(agent_text), self.session.get("language"))
        if detected_lang:
            self.session["language"] = detected_lang
        self._log_agent(agent_text)
        is_farewell = is_agent_farewell(agent_text) and is_farewell_utterance(user_query, last_agent_message=self._last_agent_message(skip=1))
        if is_farewell:
            self.session["state"] = "COMPLETED"
            save_session(self.call_id, self.session)
            self.save_pending_lead()
            log_call_end(self.call_id, self._end_outcome("completed_graceful_exit"), False)
            return {"response": agent_text, "is_final": True, "state": "COMPLETED", "escalate": False}
        return {"response": agent_text, "is_final": False, "state": "MAIN_LOOP", "escalate": False}

    async def stream_turn(self, user_speech: str, has_filler: bool = False):
        """
        Real-time asynchronous pipelined generator yielding (sentence_text, is_final, state, escalate, esc_num).
        Fast-paths and escalations yield immediately.
        Main loop queries yield each sentence the instant Groq produces it asynchronously.
        """
        session = self.session
        state = session["state"]
        if state == "COMPLETED":
            return
        user_clean = apply_stt_corrections(user_speech.strip(), self.config)
        turn_idx = session["turn_index"]

        log_transcript(self.call_id, self.tenant_id, turn_idx, "caller", user_clean)
        session["turn_index"] += 1
        session["history"].append({"role": "user", "content": user_clean})
        save_session(self.call_id, session)

        cleaned_words = "".join([c for c in user_clean.lower() if c.isalnum() or c.isspace()]).strip()
        b_name = self.config.get("business_name") or "our team"

        # Language Selection or Mid-Call Switch (Active on every turn)
        switch_choice = detect_language_switch_intent(user_clean, self.tenant_id, self.config)
        if switch_choice:
            chosen_lang, switch_reply = switch_choice
            session["language"] = chosen_lang
            if state != "LEAD_CAPTURE":
                session["state"] = "MAIN_LOOP"
            save_session(self.call_id, session)
            # Bare request ("Hindi please"): confirm. A fuller one ("can you explain that in Hindi?") goes to the
            # LLM in the new language, so the agent actually re-explains instead of asking "what do you want to know?".
            if len(re.findall(r"[\w']+", user_clean)) <= 3:
                self._log_agent(switch_reply)
                yield (switch_reply, False, "MAIN_LOOP", False, "")
                return
        else:
            # Auto-detect language from caller utterance: English vs Hinglish
            from app.services.ai.tts_engine import _detect_sarvam_language
            neutral_tokens = {"hello", "hi", "hey", "ok", "okay", "yes", "yeah", "yep", "hmm", "haan", "accha", "ji"}
            user_tokens = user_clean.lower().strip().split()
            giving_details = state == "LEAD_CAPTURE" and session.get("lead_step") in ("name", "phone")
            if not giving_details and not (len(user_tokens) == 1 and user_tokens[0] in neutral_tokens):
                from app.services.ai.languages import caller_language
                detected_caller_lang = caller_language(_detect_sarvam_language(user_clean), session.get("language"))
                if detected_caller_lang:
                    session["language"] = detected_caller_lang
                    save_session(self.call_id, session)

        curr_lang = session.get("language", "en-IN")

        # Active brochure dispatch flow takes priority
        brochure_ctx = session.get("brochure_context")
        if brochure_ctx and brochure_ctx.get("active"):
            brochure_res = self._handle_brochure_turn(user_clean, curr_lang)
            if brochure_res:
                self._log_agent(brochure_res["response"])
                yield (brochure_res["response"], brochure_res.get("is_final", False), brochure_res.get("state", "MAIN_LOOP"), False, "")
                return

        # Fast-paths
        if cleaned_words in {"am i audible", "am i audible now", "can you hear me", "are you able to hear me", "hello can you hear me"}:
            reply = get_tenant_audible_reply(self.tenant_id, self.config, curr_lang)
            self._log_agent(reply)
            yield (reply, False, "MAIN_LOOP", False, "")
            return

        from app.core.intent_detector import is_identity_or_bot_query
        if is_identity_or_bot_query(user_clean) or cleaned_words in IDENTITY_QUESTIONS:
            reply = get_tenant_identity_reply(self.tenant_id, self.config, curr_lang, session=session, user_text=user_clean)
            save_session(self.call_id, session)
            self._log_agent(reply)
            yield (reply, False, "MAIN_LOOP", False, "")
            return

        # Caller only said "hello" at the start (e.g. didn't hear the greeting). "yes" / "haan" are NOT
        # intercepted: they answer the agent's last question and need the LLM with full context.
        if session["turn_index"] <= 3 and cleaned_words in OPENING_HELLOS and session.get("direction") != "outbound":
            reply = get_tenant_affirmative_reply(self.tenant_id, self.config, curr_lang)
            self._log_agent(reply)
            yield (reply, False, "MAIN_LOOP", False, "")
            return

        # Caller didn't HEAR the last line: replay it. ("Didn't understand" goes to the LLM, which can re-explain simply.)
        if classify_repeat_request(cleaned_words) == "repeat":
            reply = get_tenant_repeat_reply(self.tenant_id, self.config, session)
            self._log_agent(reply)
            yield (reply, False, "MAIN_LOOP", False, "")
            return

        # NOTE: short replies ("yes please", "B.Com", "Pune", "fresher", a name) used to be intercepted here with
        # "Sorry, I didn't catch that". They are almost always answers to the agent's own question, so they now
        # go to the LLM, which sees the conversation and is instructed to ask again only if it's truly garbled.

        last_agent = self._last_agent_message()
        if is_farewell_utterance(user_clean, last_agent_message=last_agent):
            farewell = get_tenant_farewell_reply(self.tenant_id, self.config, curr_lang)
            session["state"] = "COMPLETED"
            self._log_agent(farewell)
            self.save_pending_lead()
            log_call_end(self.call_id, self._end_outcome("completed_graceful_exit"), False)
            yield (farewell, True, "COMPLETED", False, "")
            return

        # Counter off-topic, trash, or trolling questions
        off_topic = is_off_topic_or_troll_query(user_clean)
        if off_topic:
            category, reason = off_topic
            strikes = session.get("off_topic_strikes", 0) + 1
            session["off_topic_strikes"] = strikes
            reply, should_disconnect = get_tenant_off_topic_reply(
                self.tenant_id, self.config, curr_lang, strike_count=strikes, category=category
            )
            self._log_agent(reply)
            if should_disconnect:
                session["state"] = "COMPLETED"
                save_session(self.call_id, session)
                log_call_end(self.call_id, "completed_troll_disconnect", False)
                yield (reply, True, "COMPLETED", False, "")
            else:
                session["state"] = "MAIN_LOOP"
                save_session(self.call_id, session)
                yield (reply, False, "MAIN_LOOP", False, "")
            return

        # Check new brochure dispatch request
        brochure_res = self._handle_brochure_turn(user_clean, curr_lang)
        if brochure_res:
            self._log_agent(brochure_res["response"])
            yield (brochure_res["response"], brochure_res.get("is_final", False), brochure_res.get("state", "MAIN_LOOP"), False, "")
            return

        # Escalations
        escalation = None
        repeated_confusion = False
        if not session.get("escalation_attempted", False):
            escalation = detect_escalation_intent(user_clean)
            repeated_confusion = check_repeated_confusion(session["history"], user_clean)

        if (escalation or repeated_confusion) and not self._transfer_allowed():
            # Plan doesn't include live transfer: take details for a callback instead of promising a transfer
            self._begin_lead_capture()
            session["escalation_attempted"] = True
            save_session(self.call_id, session)
            reply = ("I can't put the call through right now, but I'll have someone from our team call you back shortly. "
                     "May I have your name?" if curr_lang.startswith("en") else
                     "Abhi main call transfer nahi kar paungi, lekin hamari team aapko jaldi call back karegi. Aapka naam bata dijiye?")
            self._log_agent(reply)
            yield (reply, False, "LEAD_CAPTURE", False, "")
            return

        if escalation or repeated_confusion:
            esc_num, dept_name = get_tenant_escalation_target(self.tenant_id, user_clean)
            if curr_lang.startswith("en"):
                spoken_msg = f"Of course, let me get you over to our {dept_name} team right now. Just stay on the line for a moment."
            else:
                spoken_msg = f"Bilkul, main abhi aapko hamare {dept_name} team se connect kar rahi hoon. Bas ek moment line par rahiye."
            session["escalation_number"] = esc_num
            session["state"] = "ESCALATION_ATTEMPT"
            session["escalation_attempted"] = True
            session["transfer_requested"] = True
            self._log_agent(spoken_msg)
            yield (spoken_msg, False, "ESCALATION_ATTEMPT", True, esc_num)
            return

        if state in ("GREETING", "MAIN_LOOP"):
            session["state"] = "MAIN_LOOP"
            save_session(self.call_id, session)

            from app.core.fillers import strip_duplicate_filler

            # 1. Semantic Cache Lookup (Redis Cloud RediSearch).
            # Cached answers are context-blind (same words for every caller, no reaction to what they said),
            # so they are off by default; Groq's first token arrives in ~0.1-0.25s anyway.
            from app.core.semantic_cache import search_semantic_cache, record_and_promote_query
            cached_res = None
            if settings.ENABLE_SEMANTIC_ANSWER_CACHE:
                cached_res = await search_semantic_cache(self.tenant_id, user_clean)
            if cached_res and cached_res.get("sentences"):
                from app.services.ai.llm_service import cap_spoken_sentences
                cached_sents = cap_spoken_sentences(list(cached_res["sentences"]))
                if has_filler and cached_sents:
                    cached_sents[0] = strip_duplicate_filler(cached_sents[0])
                is_farewell = False
                for sent in cached_sents:
                    if sent.strip():
                        yield (sent.strip(), is_farewell, "COMPLETED" if is_farewell else "MAIN_LOOP", False, "")
                combined = " ".join([s for s in cached_sents if s.strip()]).strip()
                self._log_agent(combined)
                if is_farewell:
                    session["state"] = "COMPLETED"
                    save_session(self.call_id, session)
                    self.save_pending_lead()
                    log_call_end(self.call_id, self._end_outcome("completed_graceful_exit"), False)
                return

            # 2. Cache Miss: Stream from Groq LLM
            sentences = []
            is_first_sentence = True
            try:
                async for sentence in call_llm_stream(session, user_clean):
                    if is_first_sentence and has_filler:
                        sentence = strip_duplicate_filler(sentence)
                        is_first_sentence = False
                    clean_s = sentence.strip()
                    if not clean_s:
                        continue
                    sentences.append(clean_s)
                    # End the call when the agent says goodbye in reply to a sign-off, or right after its own
                    # "anything else?" was answered (e.g. "thanks, that's helpful") so the caller isn't left in silence.
                    is_farewell = is_agent_farewell(clean_s) and (
                        is_farewell_utterance(user_clean, last_agent_message=last_agent)
                        or agent_asked_wrap_up(last_agent)
                    )
                    if is_farewell:
                        session["state"] = "COMPLETED"
                        save_session(self.call_id, session)
                        self.save_pending_lead()
                        log_call_end(self.call_id, self._end_outcome("completed_graceful_exit"), False)
                        self._log_agent(clean_s)
                        yield (clean_s, True, "COMPLETED", False, "")
                        break

                    # Safety fallback: If LLM output explicitly states it is connecting/transferring to a senior or executive
                    # Only act on the LLM saying it is connecting the caller if the caller actually asked to talk to
                    # someone. Otherwise a stray "let me connect you" (e.g. to an off-topic question) would really
                    # transfer the call to the counselor's phone.
                    caller_asked_for_person = bool(re.search(
                        r"\b(?:speak|talk|baat|connect|transfer|human|person|someone|somebody|counsel+or|manager|senior|executive|insaan)\w*",
                        user_clean.lower()))
                    is_llm_transfer = caller_asked_for_person and self._transfer_allowed() and not session.get("escalation_attempted", False) and any(
                        p in clean_s.lower() for p in [
                            "connect kar rahi hoon", "connect kar raha hoon", "transfer kar rahi hoon",
                            "transfer kar raha hoon", "connecting you to", "connecting you with", "transferring you to",
                            "let me connect you", "i'll connect you now", "putting you through", "line par bane rahiye",
                            "line par rahiye"
                        ]
                    )
                    if is_llm_transfer:
                        esc_num, _ = get_tenant_escalation_target(self.tenant_id, user_clean)
                        session["escalation_number"] = esc_num
                        session["state"] = "ESCALATION_ATTEMPT"
                        session["escalation_attempted"] = True
                        session["transfer_requested"] = True
                        save_session(self.call_id, session)
                        self._log_agent(clean_s)
                        yield (clean_s, False, "ESCALATION_ATTEMPT", True, esc_num)
                        break
                    else:
                        yield (clean_s, False, "MAIN_LOOP", False, "")
            except Exception as e:
                print(f"[VoiceAgent LLM Stream Exception] {e}")

            # Fail-safe: If no sentences were produced (LLM down, rate limited, empty, or network error)
            if not sentences and not self._transfer_allowed():
                retry_msg = ("Sorry, I lost you for a second there. Could you say that once more?"
                             if session.get("language", "en-IN").startswith("en") else
                             "Sorry, ek second ke liye aawaz nahi aayi. Ek baar phir bolenge?")
                self._log_agent(retry_msg)
                yield (retry_msg, False, "MAIN_LOOP", False, "")
                return
            if not sentences:
                from app.core.tts_engine import get_graceful_transfer_message
                esc_num, dept_name = get_tenant_escalation_target(self.tenant_id, user_clean)
                graceful_fallback = get_graceful_transfer_message(session.get("language", "en-IN"))
                print(f"[VoiceAgent] 🛡️ Fail-safe activated: Zero LLM sentences produced -> Graceful escalation to {esc_num}")
                session["escalation_number"] = esc_num
                session["state"] = "ESCALATION_ATTEMPT"
                session["escalation_attempted"] = True
                session["transfer_requested"] = True
                save_session(self.call_id, session)
                self._log_agent(graceful_fallback)
                yield (graceful_fallback, False, "ESCALATION_ATTEMPT", True, esc_num)
                return

            if sentences:
                combined = " ".join(sentences).strip()
                from app.core.tts_engine import _detect_sarvam_language
                from app.services.ai.languages import caller_language
                detected_lang = caller_language(_detect_sarvam_language(combined), self.session.get("language"))
                if detected_lang:
                    self.session["language"] = detected_lang
                    save_session(self.call_id, self.session)
                self._log_agent(combined)
                # Dynamic Popularity Caching: Tracks frequency and only promotes repeatedly asked queries
                if settings.SEMANTIC_CACHE_AUTO_PROMOTE:
                    import asyncio
                    asyncio.create_task(record_and_promote_query(self.tenant_id, user_clean, combined, sentences))
            return

        elif state == "ESCALATION_ATTEMPT":
            self._begin_lead_capture()
            save_session(self.call_id, session)
            if curr_lang.startswith("en"):
                agent_text = "I'm sorry, it looks like our counselors are all on other calls right now. Can I take your name so they can call you back first?"
            else:
                agent_text = "Sorry, abhi hamare counselors doosri calls par busy hain. Aapka naam bata dijiye, main aapke liye priority callback arrange kar deti hoon."
            self._log_agent(agent_text)
            yield (agent_text, False, "LEAD_CAPTURE", False, "")
            return

        elif state == "LEAD_CAPTURE":
            res = self._handle_lead_capture(user_clean)
            spoken = []
            if res["answer_first"]:
                # The caller asked something instead of giving the detail: answer it, then ask again. The answer's own
                # closing question is dropped, so the caller isn't asked two things at once.
                from app.core.fillers import strip_duplicate_filler
                held = None
                try:
                    async for sentence in call_llm_stream(session, user_clean, reserve_chars=len(res["response"])):
                        if has_filler and not spoken and held is None:
                            sentence = strip_duplicate_filler(sentence)
                        sentence = sentence.strip()
                        if not sentence:
                            continue
                        if held:
                            spoken.append(held)
                            yield (held, False, res["state"], False, "")
                            held = None
                        if sentence.endswith("?") and res["response"]:
                            held = sentence
                            continue
                        spoken.append(sentence)
                        yield (sentence, False, res["state"], False, "")
                except Exception as e:
                    print(f"[VoiceAgent] Answer during lead capture failed: {e}")
                if not spoken and (held or not res["response"]):
                    line = held or ("Sorry, could you say that once more?" if curr_lang.startswith("en") else
                                    "Sorry, ek baar phir bolenge?")
                    spoken.append(line)
                    yield (line, False, res["state"], False, "")
            if res["response"]:
                spoken.append(res["response"])
                yield (res["response"], False, res["state"], False, "")
            self._log_agent(" ".join(spoken))
            return

        else:
            yield (f"Thank you for calling {b_name}. Have a great day, goodbye!", True, "COMPLETED", False, "")
            return

    def _handle_brochure_turn(self, user_clean: str, curr_lang: str) -> Optional[Dict[str, Any]]:
        """
        Interactive multi-channel brochure dispatch via WhatsApp or Email:
        - Inquires channel preference (WhatsApp / Email) if not provided.
        - Captures phone number or email address.
        - Repeats phone number or email address back to caller to confirm.
        - Once confirmation is received, triggers dispatch via messaging_service and resumes conversation.
        """
        import re
        session = self.session
        brochure_ctx = session.get("brochure_context")
        is_en = curr_lang.startswith("en")

        # 1. Flow is not yet active: check if user triggered brochure intent
        if not brochure_ctx or not brochure_ctx.get("active"):
            # If brochure was already sent in this call, NEVER re-trigger unless caller explicitly asks to send it again
            if brochure_ctx and brochure_ctx.get("dispatched"):
                t_clean = re.sub(r'[^\w\s]', ' ', user_clean.lower())
                explicit_re_send = bool(re.search(r'\b(?:send\s+(?:again|another|one\s+more)|dobara\s+bhej|phir\s+se\s+bhej|email\s+(?:again|dobara)|whatsapp\s+(?:again|dobara))\b', t_clean))
                if not explicit_re_send:
                    return None
                intent = detect_brochure_intent(user_clean) or {"channel": None}  # was undefined here (crashed the turn)
            else:
                last_agent = session["history"][-2]["content"] if len(session["history"]) >= 2 else ""
                intent = detect_brochure_intent(user_clean, last_agent_message=last_agent)
                if not intent:
                    return None

            channel = intent.get("channel")  # 'whatsapp', 'email', or None
            allowed = self._brochure_channels()
            if not allowed:
                return None  # plan has no brochure delivery: let the LLM answer normally
            if channel not in allowed and len(allowed) == 1:
                channel = allowed[0]  # only one channel on this plan: use it instead of asking
            extracted_phone = extract_phone_number(user_clean)
            extracted_email = extract_email_address(user_clean)

            brochure_ctx = {
                "active": True,
                "channel": channel,
                "step": "init",
                "destination": None,
                "destination_speech": None
            }
            session["brochure_context"] = brochure_ctx

            # A. User provided email immediately
            if extracted_email and "email" in allowed:
                brochure_ctx["channel"] = "email"
                brochure_ctx["destination"] = extracted_email
                dest_speech = format_email_for_speech(extracted_email)
                brochure_ctx["destination_speech"] = dest_speech
                brochure_ctx["step"] = "confirm_destination"
                save_session(self.call_id, session)
                reply = (
                    f"Okay, I've got {dest_speech}. Shall I send it there?"
                    if is_en else
                    f"Theek hai, {dest_speech}. Isi par bhej doon?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            # B. User provided phone immediately
            if extracted_phone and "whatsapp" in allowed:
                brochure_ctx["channel"] = "whatsapp"
                brochure_ctx["destination"] = extracted_phone
                dest_speech = format_phone_for_speech(extracted_phone)
                brochure_ctx["destination_speech"] = dest_speech
                brochure_ctx["step"] = "confirm_destination"
                save_session(self.call_id, session)
                reply = (
                    f"Okay, I've got {dest_speech}. Shall I send it there?"
                    if is_en else
                    f"Theek hai, {dest_speech}. Isi par bhej doon?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            # C. Channel is Email, prompt for email address
            if channel == "email":
                brochure_ctx["step"] = "ask_email"
                session["play_beep"] = True
                save_session(self.call_id, session)
                reply = (
                    "Sure! Go ahead and say your email address after the beep, and I'll note it down."
                    if is_en else
                    "Ji bilkul! Beep ke baad apna email address bol dijiye, main note kar leti hoon."
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP", "play_beep": True}

            # D. Channel is WhatsApp, check calling number or prompt for number
            if channel == "whatsapp":
                caller_num = session.get("caller_number") or ""
                clean_caller = "".join([c for c in caller_num if c.isdigit()])
                if len(clean_caller) >= 10:
                    brochure_ctx["step"] = "ask_whatsapp_number_or_same"
                    save_session(self.call_id, session)
                    sp_num = format_phone_for_speech(clean_caller[-10:])
                    reply = (
                        f"Sure! Should I send it to the number you're calling from, {sp_num}, or a different WhatsApp number?"
                        if is_en else
                        f"Ji bilkul! Isi number {sp_num} par bhej doon, ya koi doosra WhatsApp number hai?"
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
                else:
                    brochure_ctx["step"] = "ask_whatsapp_number"
                    save_session(self.call_id, session)
                    reply = (
                        "Sure! What's your WhatsApp number?"
                        if is_en else
                        "Ji bilkul! Aapka WhatsApp number bata dijiye?"
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            # E. Channel is not specified (e.g. user said "yes I want the brochure on my whats or mail")
            brochure_ctx["step"] = "ask_channel"
            save_session(self.call_id, session)
            reply = (
                "Happy to send you the brochure! Would WhatsApp or email work better for you?"
                if is_en else
                "Main brochure zaroor bhej deti hoon! WhatsApp par bhejun ya email par?"
            )
            return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        # 2. Brochure flow is ALREADY ACTIVE
        step = brochure_ctx.get("step")

        # Check if caller wants to conclude the call (farewell)
        from app.core.intent_detector import is_farewell_utterance
        if is_farewell_utterance(user_clean, last_agent_message=self._last_agent_message()):
            brochure_ctx["active"] = False
            session["brochure_context"] = brochure_ctx
            farewell = get_tenant_farewell_reply(self.tenant_id, self.config, curr_lang)
            session["state"] = "COMPLETED"
            save_session(self.call_id, session)
            self.save_pending_lead()
            log_call_end(self.call_id, self._end_outcome("completed_graceful_exit"), False)
            return {"response": farewell, "is_final": True, "state": "COMPLETED"}

        # Check if caller declines the brochure or wants to exit
        t_low = user_clean.lower()
        is_decline = bool(re.search(r'\b(?:no\s+no\s+enough|no\s+enough|no\s+thanks|not\s+now|not\s+right\s+now|cancel|stop|leave\s+it|don\'t\s+send|dont\s+send|nahi\s+chahiye|rehne\s+do|mat\s+bhejo|enough|kuch\s+nahi|no\s+need|not\s+needed|have\s+all\s+the\s+information|all\s+the\s+information|all\s+information|call\s+you\s+later|call\s+later|egg\s+count\s+liter|count\s+liter|later)\b', t_low))
        if step == "ask_channel" and bool(re.search(r'\b(?:no|nahi|nahin|na)\b', t_low)) and not (extract_phone_number(user_clean) or extract_email_address(user_clean)):
            is_decline = True

        if is_decline:
            brochure_ctx["active"] = False
            session["brochure_context"] = brochure_ctx
            save_session(self.call_id, session)

            # Check if caller accompanied the decline with a substantive query/question
            # e.g., "No, not right now. Just tell me what kind of AI tools you use and how will you teach me all those AI?"
            query_remainder = re.sub(
                r'^(?:no|not\s+now|not\s+right\s+now|no\s+thanks|no\s+need|leave\s+it|rehne\s+do|nahi|nahin|na|mat\s+bhejo|cancel|stop)[,\s.]*',
                '',
                t_low
            ).strip()

            if len(query_remainder) > 8:
                # Caller has an actual question! Return None so the main loop / LLM answers their question.
                return None

            reply = (
                "No problem at all! Is there anything else you'd like to know?"
                if is_en else
                "Koi baat nahi! Aur kuch jaanna ho toh bataiye."
            )
            return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        if step == "ask_channel":
            attempts = brochure_ctx.get("channel_attempts", 0) + 1
            brochure_ctx["channel_attempts"] = attempts

            # Phonetic aliases for WhatsApp and Email/Mail
            is_wa = bool(re.search(r'\b(?:whatsapp|whats\s+app|wa|phone|number|watsapp|what\'s\s+app|wats\s*app)\b', t_low))
            is_em = bool(re.search(r'\b(?:email|mail|gmail|neil|male|image|mel|mil|nail|mill|g\s*mail)\b', t_low))

            phone_num = extract_phone_number(user_clean)
            email_addr = extract_email_address(user_clean)

            if email_addr or (is_em and not is_wa):
                brochure_ctx["channel"] = "email"
                if email_addr:
                    dest_speech = format_email_for_speech(email_addr)
                    brochure_ctx["destination"] = email_addr
                    brochure_ctx["destination_speech"] = dest_speech
                    brochure_ctx["step"] = "confirm_destination"
                    save_session(self.call_id, session)
                    reply = (
                        f"Okay, I've got {dest_speech}. Shall I send it there?"
                        if is_en else
                        f"Theek hai, {dest_speech}. Isi par bhej doon?"
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
                else:
                    brochure_ctx["step"] = "ask_email"
                    session["play_beep"] = True
                    save_session(self.call_id, session)
                    reply = (
                        "Sure! Go ahead and say your email address after the beep, and I'll note it down."
                        if is_en else
                        "Ji bilkul! Beep ke baad apna email address bol dijiye, main note kar leti hoon."
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP", "play_beep": True}

            elif phone_num or is_wa:
                brochure_ctx["channel"] = "whatsapp"
                if phone_num:
                    dest_speech = format_phone_for_speech(phone_num)
                    brochure_ctx["destination"] = phone_num
                    brochure_ctx["destination_speech"] = dest_speech
                    brochure_ctx["step"] = "confirm_destination"
                    save_session(self.call_id, session)
                    reply = (
                        f"Okay, I've got {dest_speech}. Shall I send it there?"
                        if is_en else
                        f"Theek hai, {dest_speech}. Isi par bhej doon?"
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
                else:
                    caller_num = session.get("caller_number") or ""
                    clean_caller = "".join([c for c in caller_num if c.isdigit()])
                    if len(clean_caller) >= 10:
                        brochure_ctx["step"] = "ask_whatsapp_number_or_same"
                        save_session(self.call_id, session)
                        sp_num = format_phone_for_speech(clean_caller[-10:])
                        reply = (
                            f"Should I send it to the number you're calling from, {sp_num}, or a different WhatsApp number?"
                            if is_en else
                            f"Isi number {sp_num} par bhej doon, ya koi doosra WhatsApp number hai?"
                        )
                        return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
                    else:
                        brochure_ctx["step"] = "ask_whatsapp_number"
                        save_session(self.call_id, session)
                        reply = (
                            "What's your WhatsApp number?"
                            if is_en else
                            "Aapka WhatsApp number bata dijiye."
                        )
                        return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
            else:
                # If caller asks a question or retry limit reached (>= 2), exit brochure loop gracefully
                question_words = {"fee", "fees", "duration", "time", "timing", "batch", "batches", "placement", "salary", "location", "address", "offline", "online", "kya", "kitna", "kitni", "kab", "kahan", "course", "syllabus", "tools", "admission"}
                words_in_user = set(re.findall(r'\b[a-z0-9]+\b', t_low))
                if (words_in_user & question_words) or attempts >= 2:
                    brochure_ctx["active"] = False
                    session["brochure_context"] = brochure_ctx
                    save_session(self.call_id, session)
                    if words_in_user & question_words:
                        return None
                    reply = (
                        "No problem at all! Is there anything else you'd like to know?"
                        if is_en else
                        "Koi baat nahi! Aur kuch jaanna ho toh bataiye."
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

                reply = (
                    "Sorry, which works better for the brochure, WhatsApp or email?"
                    if is_en else
                    "Brochure WhatsApp par chahiye ya email par?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        elif step == "ask_whatsapp_number_or_same":
            t_low = user_clean.lower()
            conf = detect_confirmation_intent(user_clean)
            is_same = (conf is True) or any(w in t_low for w in ["same", "current", "this", "isi", "isi pe", "isi number", "isi par", "isipar"])
            new_phone = extract_phone_number(user_clean)

            if is_same and not new_phone:
                caller_num = session.get("caller_number") or ""
                clean_caller = "".join([c for c in caller_num if c.isdigit()])[-10:]
                brochure_ctx["destination"] = clean_caller
                dest_speech = format_phone_for_speech(clean_caller)
                brochure_ctx["destination_speech"] = dest_speech
                brochure_ctx["step"] = "confirm_destination"
                save_session(self.call_id, session)
                reply = (
                    f"Got it, that's {dest_speech} on WhatsApp. Is that right?"
                    if is_en else
                    f"Theek hai, {dest_speech} par WhatsApp kar doon?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
            elif new_phone:
                brochure_ctx["destination"] = new_phone
                dest_speech = format_phone_for_speech(new_phone)
                brochure_ctx["destination_speech"] = dest_speech
                brochure_ctx["step"] = "confirm_destination"
                save_session(self.call_id, session)
                reply = (
                    f"Okay, I've got {dest_speech}. Shall I send it there?"
                    if is_en else
                    f"Theek hai, {dest_speech}. Isi par bhej doon?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
            else:
                reply = (
                    "Should I send it to the number you're calling from, or would you like to give me another WhatsApp number?"
                    if is_en else
                    "Isi calling number par bhej doon, ya koi doosra WhatsApp number dena chahenge?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        elif step == "ask_whatsapp_number":
            # Check if user changed their mind to Email
            t_low = user_clean.lower()
            if re.search(r'\b(?:email|e-mail|mail|gmail|yahoo)\b', t_low):
                brochure_ctx["channel"] = "email"
                em = extract_email_address(user_clean)
                if em:
                    brochure_ctx["destination"] = em
                    dest_speech = format_email_for_speech(em)
                    brochure_ctx["destination_speech"] = dest_speech
                    brochure_ctx["step"] = "confirm_destination"
                    save_session(self.call_id, session)
                    reply = (
                        f"Okay, I've got {dest_speech}. Shall I send it there?"
                        if is_en else
                        f"Theek hai, {dest_speech}. Isi par bhej doon?"
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
                else:
                    brochure_ctx["step"] = "ask_email"
                    save_session(self.call_id, session)
                    reply = (
                        "Sure! What's your email address?"
                        if is_en else
                        "Ji bilkul! Aapka email address bata dijiye?"
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            phone_num = extract_phone_number(user_clean)
            if phone_num:
                brochure_ctx["destination"] = phone_num
                dest_speech = format_phone_for_speech(phone_num)
                brochure_ctx["destination_speech"] = dest_speech
                brochure_ctx["step"] = "confirm_destination"
                save_session(self.call_id, session)
                reply = (
                    f"Okay, I've got {dest_speech}. Shall I send it there?"
                    if is_en else
                    f"Theek hai, {dest_speech}. Isi par bhej doon?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
            else:
                reply = (
                    "Sorry, I didn't quite catch the number. Could you say it once more, a little slowly?"
                    if is_en else
                    "Sorry, number theek se sunai nahi diya. Ek baar dheere se phir bolenge?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        elif step == "ask_email":
            # Priority 1: Check if caller provided an email address first
            email_addr = extract_email_address(user_clean)
            if email_addr:
                brochure_ctx["destination"] = email_addr
                dest_speech = format_email_for_speech(email_addr)
                brochure_ctx["destination_speech"] = dest_speech
                brochure_ctx["step"] = "confirm_destination"
                save_session(self.call_id, session)
                reply = (
                    f"Okay, I've got {dest_speech}. Shall I send it there?"
                    if is_en else
                    f"Theek hai, {dest_speech}. Isi par bhej doon?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            # Priority 2: Check if caller changed their mind to WhatsApp
            t_low = user_clean.lower()
            if re.search(r'\b(?:whatsapp|whats\s*app|watsapp|wats\s*app|phone|mobile)\b', t_low):
                brochure_ctx["channel"] = "whatsapp"
                ph = extract_phone_number(user_clean)
                if ph:
                    brochure_ctx["destination"] = ph
                    dest_speech = format_phone_for_speech(ph)
                    brochure_ctx["destination_speech"] = dest_speech
                    brochure_ctx["step"] = "confirm_destination"
                    save_session(self.call_id, session)
                    reply = (
                        f"Okay, I've got {dest_speech}. Shall I send it there?"
                        if is_en else
                        f"Theek hai, {dest_speech}. Isi par bhej doon?"
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}
                else:
                    brochure_ctx["step"] = "ask_whatsapp_number"
                    save_session(self.call_id, session)
                    reply = (
                        "Sure! What's your WhatsApp number?"
                        if is_en else
                        "Ji bilkul! Aapka WhatsApp number bata dijiye?"
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            session["play_beep"] = True
            save_session(self.call_id, session)
            reply = (
                "Could you say your email once more after the beep? Something like name at gmail dot com."
                if is_en else
                "Beep ke baad email ek baar phir bol dijiye, jaise naam at gmail dot com."
            )
            return {"response": reply, "is_final": False, "state": "MAIN_LOOP", "play_beep": True}

        elif step == "confirm_destination":
            conf = detect_confirmation_intent(user_clean)
            dest = brochure_ctx.get("destination")
            channel = brochure_ctx.get("channel", "whatsapp")
            dest_speech = brochure_ctx.get("destination_speech") or dest

            if conf is True:
                # Dispatch brochure in background safely in both async and sync contexts
                import asyncio
                import threading

                async def _do_dispatch():
                    try:
                        res = await send_brochure(
                            tenant_id=self.tenant_id,
                            channel=channel,
                            destination=dest,
                            customer_name=session.get("lead_name") or "Student"
                        )
                        if res.get("status") == "failed":
                            logger.error(f"❌ [Voice Agent] Brochure dispatch failed: {res.get('error')} (Channel: {channel}, Destination: {dest})")
                        else:
                            logger.info(f"✅ [Voice Agent] Brochure dispatched successfully via {res.get('provider')} to {dest}")
                    except Exception as err:
                        logger.error(f"❌ [Voice Agent Brochure Exception] {err}")
                        print(f"❌ [Brochure Dispatch Error] {err}")

                def _dispatch_worker():
                    try:
                        asyncio.run(_do_dispatch())
                    except Exception as err:
                        logger.error(f"❌ [Brochure Thread Error] {err}")
                        print(f"[Brochure Dispatch Error] {err}")

                try:
                    loop = asyncio.get_running_loop()
                    loop.create_task(_do_dispatch())
                except RuntimeError:
                    threading.Thread(target=_dispatch_worker, daemon=True).start()

                # Reset brochure context and resume main loop
                session["brochure_context"] = {"active": False, "dispatched": True, "channel": channel, "destination": dest}
                save_session(self.call_id, session)

                ch_name = "WhatsApp" if channel == "whatsapp" else "Email"
                reply = (
                    f"Perfect, I'm sending it to your {ch_name} right now, it should reach you in a minute. Is there anything else I can help you with?"
                    if is_en else
                    f"Perfect, main abhi brochure aapke {ch_name} par bhej rahi hoon, ek minute mein mil jayega. Aur kuch help chahiye?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            # Check if caller supplied new contact details in this turn (e.g. "No, my email is...")
            new_phone = extract_phone_number(user_clean)
            new_email = extract_email_address(user_clean)

            if new_email:
                brochure_ctx["channel"] = "email"
                brochure_ctx["destination"] = new_email
                dest_speech = format_email_for_speech(new_email)
                brochure_ctx["destination_speech"] = dest_speech
                save_session(self.call_id, session)
                reply = (
                    f"Okay, I've got {dest_speech}. Shall I send it there?"
                    if is_en else
                    f"Theek hai, {dest_speech}. Isi par bhej doon?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            elif new_phone:
                brochure_ctx["channel"] = "whatsapp"
                brochure_ctx["destination"] = new_phone
                dest_speech = format_phone_for_speech(new_phone)
                brochure_ctx["destination_speech"] = dest_speech
                save_session(self.call_id, session)
                reply = (
                    f"Okay, I've got {dest_speech}. Shall I send it there?"
                    if is_en else
                    f"Theek hai, {dest_speech}. Isi par bhej doon?"
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

            elif conf is False:
                if channel == "email":
                    brochure_ctx["step"] = "ask_email"
                    session["play_beep"] = True
                    save_session(self.call_id, session)
                    reply = (
                        "No problem! Say the correct email after the beep and I'll note it down."
                        if is_en else
                        "Koi baat nahi! Beep ke baad sahi email address bol dijiye."
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP", "play_beep": True}
                else:
                    brochure_ctx["step"] = "ask_whatsapp_number"
                    session["play_beep"] = True
                    save_session(self.call_id, session)
                    reply = (
                        "No problem! Say the correct WhatsApp number after the beep."
                        if is_en else
                        "Koi baat nahi! Beep ke baad sahi WhatsApp number bol dijiye."
                    )
                    return {"response": reply, "is_final": False, "state": "MAIN_LOOP", "play_beep": True}

            else:
                reply = (
                    f"Just to check, should I send it to {dest_speech}? Or tell me the right one."
                    if is_en else
                    f"Ek baar confirm kar dijiye, {dest_speech} par bhej doon? Ya sahi details bata dijiye."
                )
                return {"response": reply, "is_final": False, "state": "MAIN_LOOP"}

        return None

    def _begin_lead_capture(self):
        session = self.session
        session["state"] = "LEAD_CAPTURE"
        session["lead_step"] = "name"
        session["lead_pending"] = True
        for key in ("lead_attempts", "lead_detours", "lead_phone_partial", "lead_other_number", "lead_saved"):
            session.pop(key, None)

    def _handle_lead_capture(self, user_speech: str) -> Dict[str, Any]:
        """One caller turn while taking callback details. See lead_capture.next_turn for the rules."""
        from app.services.ai.llm_service import _fix_reply
        from app.services.voice_agent import lead_capture
        session = self.session
        turn = lead_capture.next_turn(session, user_speech, session.get("language", "en-IN").startswith("en"))
        if turn["done"]:
            self.save_pending_lead()
            session["transfer_requested"] = False  # the transfer didn't happen; don't report the call as transferred
            session["state"] = "MAIN_LOOP"  # the caller may have more to ask; they end the call, not the form
        save_session(self.call_id, session)
        return {"response": _fix_reply(turn["say"], session) if turn["say"] else "", "answer_first": turn["answer_first"],
                "is_final": False, "state": session["state"]}

    def save_pending_lead(self):
        """Saves the callback request once, with whatever the caller gave. Also called when they hang up halfway."""
        session = self.session
        if not session.get("lead_pending"):
            return
        session["lead_pending"] = False
        from app.services.voice_agent.lead_capture import caller_line
        session["lead_saved"] = True
        phone = session.get("lead_phone")
        log_lead(
            tenant_id=self.tenant_id,
            call_id=self.call_id,
            name=session.get("lead_name") or "Unknown",
            phone=phone if phone and phone != "unknown" else (caller_line(session) or "Unknown"),
            reason=session.get("lead_reason") or "Callback requested: counselor was not available",
        )

    def _end_outcome(self, default: str) -> str:
        return "escalation_failed_lead_captured" if self.session.get("lead_saved") else default

    def mark_transferred(self):
        """Call this when live Exotel transfer succeeds."""
        self.session["state"] = "COMPLETED"
        self.session["transfer_accepted"] = True
        log_call_end(self.call_id, "transferred", True)

    def mark_escalation_failed(self):
        """Call this when Exotel transfer times out or is rejected by screening."""
        self.session["state"] = "MAIN_LOOP"
        self.session["escalation_attempted"] = True
        self.session["transfer_accepted"] = False
        caller_num = self.session.get("caller_number") or "unknown"
        log_lead(
            tenant_id=self.tenant_id,
            call_id=self.call_id,
            name="Caller (Priority Callback)",
            phone=caller_num,
            reason="Executive unavailable during call transfer — priority callback scheduled"
        )
        log_call_end(self.call_id, "escalation_failed_callback_scheduled", False)

    def _transfer_allowed(self) -> bool:
        from app.services.tenant.entitlements import feature_enabled
        return feature_enabled(self.tenant_id, "human_transfer")

    def _brochure_channels(self) -> List[str]:
        from app.services.tenant.entitlements import feature_enabled
        return [ch for ch, feat in (("whatsapp", "whatsapp_brochure"), ("email", "email_brochure")) if feature_enabled(self.tenant_id, feat)]

    def _last_agent_message(self, skip: int = 0) -> str:
        """Most recent thing the agent said (skip=N ignores the N most recent agent lines)."""
        seen = 0
        for h in reversed(self.session.get("history", []) or []):
            if h.get("role") == "assistant" and h.get("content"):
                if seen >= skip:
                    return h["content"]
                seen += 1
        return ""

    def _log_agent(self, text_content: str):
        """Log agent response to DB and history."""
        idx = self.session["turn_index"]
        log_transcript(self.call_id, self.tenant_id, idx, "agent", text_content)
        self.session["turn_index"] += 1
        self.session["history"].append({"role": "assistant", "content": text_content})
        save_session(self.call_id, self.session)

    def summarize(self, outcome: str = "completed") -> Dict[str, Any]:
        """Generate structured executive note & summary for this call."""
        return generate_executive_summary(
            call_id=self.call_id,
            tenant_id=self.tenant_id,
            history=self.session.get("history"),
            outcome=outcome
        )
