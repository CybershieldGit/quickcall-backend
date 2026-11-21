"""
Intent & Guardrail Detection Module
Detects escalation requests, caller disputes, repeated confusion, and call sign-offs.
"""
import re
from typing import Optional, List, Tuple, Dict, Any

GUARDRAIL_KEYWORDS = [
    # Explicit escalation & human transfer requests
    "escalat", "transfer", "executive", "senior", "human", "person",
    "talk to someone", "speak to someone", "connect me", "connect to", "call someone",
    "representative", "counselor", "advisor", "supervisor", "manager",
    "operator", "cant answer", "can't answer", "real person", "actual person",
    "someone else", "another person", "put me through", "speak with someone",
    "talk to a person", "live agent", "support agent", "helpdesk",
    # Policy guardrail triggers
    "refund", "money back", "cancel enrollment", "fee waiver", "discount me",
    "placement guarantee", "100% job", "assured job", "guaranteed salary",
    "legal action", "consumer forum", "complaint", "sue"
]


def is_identity_or_bot_query(text: str) -> bool:
    """
    Detects if the caller is asking whether the agent is an AI, bot, robot, real person, or human.
    e.g. 'are you a real person or ai', 'are you ai', 'kya aap robot ho', 'kya aap real person ho'
    These MUST be answered with the counselor identity and NOT trigger human escalation transfer.
    """
    t = text.lower().strip()
    t_clean = re.sub(r'[^\w\s]', ' ', t)
    t_clean = re.sub(r'\s+', ' ', t_clean).strip()

    identity_phrases = [
        "are you a real person", "are you real person", "are you a real human",
        "are you real human", "are you real", "are you human", "are you a human",
        "are you ai", "are you an ai", "are you a bot", "are you a robot",
        "are you an ai or a real person", "are you a real person or ai",
        "are you real person or ai", "are you real or ai", "are you ai or real",
        "are you human or ai", "are you ai or human", "are you bot or human",
        "am i speaking to a real person", "am i speaking to an ai", "am i speaking to a robot",
        "am i speaking to a bot", "am i talking to a real person", "am i talking to an ai",
        "am i talking to a robot", "am i talking to a bot", "is this an ai", "is this a robot",
        "is this a bot", "is this a real person",
        "kya aap real person ho", "kya aap real ho", "kya aap ai ho", "kya aap robot ho",
        "kya aap bot ho", "kya aap insaan ho", "kya aap human ho",
        "kya tum real person ho", "kya tum real ho", "kya tum ai ho", "kya tum robot ho",
        "aap real person ho ya ai", "aap ai ho ya real", "aap bot ho ya real",
        "aap insaan ho ya robot", "aap robot ho kya", "aap ai ho kya", "aap bot ho kya",
        "tum real person ho ya ai", "tum ai ho ya real", "tum insaan ho ya ai",
        "tum robot ho kya", "tum ai ho kya", "kya aap machine ho", "are you machine",
        "who are you", "who is this", "what is your name", "whats your name",
        "aap kaun ho", "kaun bol raha hai", "kisse baat ho rahi hai", "aapka naam kya hai"
    ]
    if any(p in t_clean for p in identity_phrases):
        return True

    # English patterns: 'are you an ai', 'you seem like an ai', 'i think you are a bot', 'talking to an ai'
    if re.search(r'\b(?:you\s+are|you\s+seem|you\s+sound|i\s+think\s+you|are\s+you|am\s+i\s+(?:speaking|talking)\s+to|is\s+this|talking\s+to)\b.*?\b(?:real\s+person|real\s+human|actual\s+person|actual\s+human|human|ai|robot|bot|machine|real)\b', t_clean):
        return True

    # Hindi patterns: 'aap ... ai / bot / robot ... ho', 'mujhe lagta hai aap ai ho', 'aap insaan ho ya robot'
    if re.search(r'\b(?:aap|tum)\b.*?\b(?:real|ai|robot|bot|machine|real\s+person|insaan|human)\b.*?\b(?:ho|lagte|lagti|hai|kya|ya)\b', t_clean):
        return True

    if re.search(r'\b(?:lagta\s+hai|lag\s+raha\s+hai)\b.*?\b(?:ai|robot|bot|machine)\b', t_clean):
        return True

    if re.search(r'\b(?:ai|robot|bot|real\s+person|insaan|machine)\b.*?\b(?:ho\s+kya|hai\s+kya|ya\s+ai|ya\s+real|ya\s+robot|ya\s+machine)\b', t_clean):
        return True

    return False


def is_ai_identity_question(text: str) -> bool:
    """True when the caller is asking whether they are talking to an AI / bot / real person (needs an honest answer)."""
    t = re.sub(r"[^\w\s]", " ", text.lower())
    t = re.sub(r"\s+", " ", t).strip()
    if not is_identity_or_bot_query(text):
        return False
    return bool(re.search(r"\b(?:ai|a i|bot|robot|machine|human|real|insaan|automated|recording|recorded|computer)\b", t))


def detect_escalation_intent(user_text: str) -> Optional[Tuple[str, str]]:
    """
    High-threshold escalation detection.
    Does NOT escalate for routine questions (fees, pricing, placement, refund, tools, syllabus).
    ONLY escalates when:
    1. Caller explicitly and strongly insists on talking to a human/executive/counselor.
    2. Severe complaint, legal dispute, fraud accusation, or aggressive frustration.
    3. Aggressive commercial bargaining or demands for written salary/job guarantee.
    """
    t = user_text.lower().strip()

    # Guard: If caller is inquiring whether the agent is real/AI/bot, do NOT escalate
    if is_identity_or_bot_query(t):
        return None

    # 1. Direct intrinsic escalation entities (unambiguous intent to reach human authority)
    intrinsic_escalations = [
        "senior executive", "senior counsellor", "senior counselor", "senior manager",
        "senior advisor", "senior person", "talk to human", "talk to person",
        "speak to human", "speak to person", "talk to real person", "speak to real person",
        "live agent", "human agent", "human executive", "customer care executive",
        "higher authority", "team lead", "branch manager", "center head"
    ]
    if any(ent in t for ent in intrinsic_escalations):
        return ("executive_requested", "Let me connect you directly with our representative, please hold.")

    # 2. Explicit "connect/transfer/talk to a person" requests (English & Hinglish).
    # Only real hand-off verbs count. Generic words like "want", "need", "get", "to", "call" and targets like
    # "team", "admissions", "support" used to transfer callers who were simply asking about admissions or
    # placement support ("I want to know about admissions", "I need placement support").
    transfer_actions = r"(?:transfer|connect|escalat\w*|speak|talk|put\s+me\s+through|baat\s+(?:karao|karwao|karni|karna|karwa)|karwao|karao)"
    target_entities = r"(?:human|person|agent|executive|counsel+or|manager|advisor|someone|somebody|anyone|staff|representative|supervisor|boss|insaan|aadmi|senior|real\s+person|team\s+member)"
    asks_info = re.search(r"\b(?:what|how|when|does|do|is|will|kya|kaise|kab)\b.*\b(?:counsel+or|advisor|team)\b.*\b(?:call|tell|share|explain|help|batay|bata)", t)
    if not asks_info and (
        re.search(rf"\b{transfer_actions}\b(?:\s+\w+){{0,4}}?\s+\b{target_entities}\b", t, re.IGNORECASE)
        or re.search(rf"\b{target_entities}\b(?:\s+\w+){{0,3}}?\s+\b(?:se\s+)?(?:baat|connect|transfer)\b", t, re.IGNORECASE)
    ):
        return ("executive_requested", "Let me connect you directly with our representative, please hold.")

    # Direct short requests
    direct_triggers = [
        "transfer my call", "transfer call", "transfer me", "transfer please", "call transfer",
        "transfer the call", "transfer this call", "escalate the call", "escalate this call",
        "escalate my call", "escalate call", "call escalate", "live agent", "talk to real person", "human agent",
        "human please", "talk to human", "speak to human", "give phone to", "phone do",
        "senior counselor", "human counselor", "need human", "want human",
        "senior executive", "senior person", "senior advisor",
        "to your senior", "to senior", "to your executive", "to senior executive",
        "to a human", "to the human", "to an agent", "to real human",
        "baat karao", "baat karni hai", "baat karni", "kisi se baat", "executive se baat",
        "counselor se baat", "human se baat", "phone kisi aur ko", "kisi human se",
        "aadmi se baat", "kisi se connect", "insaan se baat", "counselor se connect",
        "counsellor se baat", "call transfer karo", "transfer karo", "escalate karo",
        "senior se baat", "manager se baat", "sir se baat", "madam se baat"
    ]
    if any(k in t for k in direct_triggers):
        return ("executive_requested", "I understand. Let me connect you directly with our representative, please hold.")

    # 2. Heavy conversation: Severe complaints, legal disputes, fraud/consumer forum
    heavy_dispute_triggers = [
        "legal action", "consumer court", "consumer forum", "police complaint",
        "file a complaint", "fraud", "cheating", "sue", "lawyer",
        "scam", "worst service", "harassment"
    ]
    # Word-boundary match: plain substring matching made "issue" / "pursue" count as "sue".
    if any(re.search(rf"\b{re.escape(k)}\b", t) for k in heavy_dispute_triggers):
        return ("severe_dispute", "I take your concern very seriously. Let me connect you with our senior management right away, please hold.")

    # 3. Heavy conversation: Frustration with the AI
    ai_frustration_triggers = [
        "you are not understanding", "you dont understand", "you don't understand",
        "you are useless", "you know nothing", "you cannot answer", "you cant answer",
        "you can't answer", "stop repeating", "stop talking", "talk to your boss",
        "talk to manager", "let me speak to manager"
    ]
    if any(k in t for k in ai_frustration_triggers):
        return ("caller_frustrated", "I apologize for any difficulty. Let me put you through to our senior admissions counselor right away, please hold.")

    # 4. Demands for written guarantee or aggressive price bargaining
    aggressive_demands = [
        "guarantee in writing", "written guarantee", "negotiate fee right now", "give me discount now"
    ]
    if any(k in t for k in aggressive_demands):
        return ("aggressive_demand", "Fee negotiations and formal enrollments are handled by our senior counselor. Let me connect you now, please hold.")

    return None


def check_repeated_confusion(history: List, current_q: str, threshold: int = 4) -> bool:
    """Returns True if the exact same substantive question appeared 4 or more times."""
    clean_q = current_q.strip().lower()
    if len(clean_q) < 15:
        return False
    user_msgs = [h["content"].lower().strip() for h in history if h["role"] == "user"]
    count = sum(1 for m in user_msgs if m[:40] == clean_q[:40])
    return count >= threshold


# Replies that only mean "goodbye" when the agent has just asked whether there's anything else.
# Mid-call they are ordinary acknowledgements ("thank you" after an answer, "no thanks" to a brochure offer),
# and hanging up on them made the agent feel abrupt and uninterested.
SOFT_FAREWELLS = {
    "thank you", "thanks", "thank you so much", "thanks a lot", "ok thank you", "okay thank you", "ok thanks",
    "okay thanks", "no thank you", "no thanks", "all good thank you", "all good thanks", "done thank you",
    "done thanks", "no", "nope", "nah", "nahi", "nahin", "no no", "nothing", "no nothing", "no its fine",
    "no it is fine", "thats fine", "that is fine", "no thats it", "no that is it", "nahi bas", "nahi kuch nahi",
    "nahi thank you", "shukriya", "dhanyawad", "ok", "okay", "theek hai", "thik hai", "fine",
}

_WRAP_UP_QUESTION = re.compile(
    r"\b(?:anything else|something else|any other|anything more|other questions?|else i can|else can i|"
    r"aur kuch|kuch aur|koi aur|aur koi|aur kya|kuch puchna)\b",
    re.IGNORECASE,
)


def agent_asked_wrap_up(last_agent_message: Optional[str]) -> bool:
    return bool(last_agent_message and _WRAP_UP_QUESTION.search(last_agent_message))


def is_farewell_utterance(user_text: str, last_agent_message: Optional[str] = None) -> bool:
    """
    Detects if the caller is concluding the phone call (English & Hindi/Hinglish).
    Returns True ONLY if the caller is genuinely signing off and not asking a question.
    Soft replies ("thank you", "no thanks", "nothing") count only right after the agent asked
    whether there is anything else.
    """
    t = user_text.lower().strip()
    clean_soft = re.sub(r"[^\w\s]", "", t)
    clean_soft = re.sub(r"\s+", " ", clean_soft).strip()
    if clean_soft in SOFT_FAREWELLS:
        return agent_asked_wrap_up(last_agent_message)
    words = set(re.findall(r'\b[a-z0-9]+\b', t))

    question_words = {
        "what", "how", "when", "where", "why", "who", "which", "fees", "fee", "cost", 
        "price", "duration", "syllabus", "placement", "salary", "certificate", 
        "internship", "batch", "batches", "timing", "timings", "tell", "kya", 
        "kitna", "kitni", "kaise", "kab", "kahan", "batao", "bataiye", "koun", "kaun"
    }
    if words & question_words:
        return False

    # Guard: Comprehension failure, confusion, inaudibility, or repeat requests are NOT farewells
    confusion_markers = [
        "samajh nahi", "samajh me nahi", "samajh mein nahi", "nahi samajh", "nhi samajh",
        "kuch nahi samajh", "kuch nhi samajh", "kuch nahi samjha", "kuch samjha nahi",
        "samjha nahi", "samjhe nahi", "samajh nahi paaye", "samajh nahi paya",
        "kuch palle nahi", "kuch samajh nahi", "kya bola", "kya bole", "kya kaha",
        "dobara", "phir se", "phirse", "repeat", "pardon", "say again", "come again",
        "didn't understand", "did not understand", "could not understand", "couldn't understand",
        "don't understand", "dont understand", "didn't get", "did not get",
        "awaz cut", "aawaz cut", "awaz nahi", "aawaz nahi"
    ]
    if any(marker in t for marker in confusion_markers):
        return False

    # Guard: "बाय" as in buy/purchase (e.g. "बाय योर कंपनी", "कंपनी बाय करना")
    if re.search(r'बाय\s*(?:करना|कर|सकता|सकती|कंपनी|लूँगा|लूँ|करूँ|money|amount|your\s+company)', t) or "buy" in words:
        return False

    # Long sentences (>6 words) are conversational, NOT short farewells
    words_list = t.split()
    if len(words_list) > 6:
        explicit_disconnect = [
            "cut the call", "cut call", "disconnect", "hang up", "phone rakh do", "call cut",
            "कॉल कट", "फोन रख दो", "फोन काटो", "कॉल काटो", "please disconnect", "end the call"
        ]
        if not any(d in t for d in explicit_disconnect):
            return False

    # 1. Exact short farewell acknowledgements and "by" / "bye" variants (Latin + Devanagari)
    clean_no_punct = "".join([c for c in t if c.isalnum() or c.isspace()]).strip()
    farewell_exact = {
        "by", "bye", "byee", "by by", "bye bye", "ok by", "ok bye", "okay by", "okay bye",
        "chalo by", "chalo bye", "thik hai by", "thik hai bye", "theek hai by", "theek hai bye",
        "thank you bye", "thank you by", "thanks bye", "thanks by",
        "kuch nahi", "kuch nhi", "bas", "bas itna hi",
        "cut the call", "cut call", "disconnect", "hang up", "phone rakh do", "call cut kar do",
        # Devanagari exact signoffs
        "बाय", "बाय बाय", "ओके बाय", "अलविदा", "शुक्रिया", "धन्यवाद", "काफी है", "बस", "बस इतना ही",
        "कॉल कट", "फोन रख दो", "फोन काटो", "कॉल काटो"
    }
    if clean_no_punct in farewell_exact:
        return True

    # 2. Explicit farewell phrases (English, Latin Hinglish & Devanagari Hindi)
    farewell_phrases = [
        "goodbye", "good bye", "bye bye", "by by", "byee", "ok bye", "ok by", 
        "okay bye", "okay by", "no thanks bye", "no thanks by", "thank you bye", "thank you by", 
        "thanks bye", "thanks by", "thats all", "that is all", "thats it", "that is it", 
        "nothing else", "no nothing else", "talk to you later", "see you later", 
        "have a good day", "have a nice day", "cut the call", "cut call", "disconnect", 
        "hang up", "phone rakh", "phone rakh do", "call cut", "call kat", "call end",
        "kuch nahi chahiye", "bas itna hi", "thik hai bye", "thik hai by", "theek hai bye", 
        "theek hai by", "chalo bye", "chalo by", "baad me baat", "baad mein baat", "baad me call",
        "i will call back", "will call back", "call back later", "think about it",
        "soch ke batata", "soch ke bataunga", "soch kar bataunga", "aaj ke liye bas", "kaafi hai", "kapi hai",
        "thodi der me call", "thodi der mein call", "kaam aa gaya", "call lagata hu", "call karta hu",
        "call you later", "call you back", "will call you", "busy hoon", "busy hu", "busy right now",
        "have all the information", "egg count liter", "count liter",
        "i will call you later", "will call you later", "call later", "talk later",
        "no enough", "no no enough", "thats enough", "that is enough", "no more questions", "no other question",
        "no questions", "nothing more",
        "sab samajh gaya", "sab samajh aa gaya", "sab clear hai",
        # Devanagari phrases
        "बाय बाय", "अलविदा", "आज के लिए", "काफी है", "बाद में बात", "बाद में कॉल",
        "सोच के", "सोच कर", "फोन रख", "कॉल कट", "कॉल काट", "बात करता हूँ", "बात करती हूँ",
        "काम आ गया", "कॉल लगाता हूँ", "कॉल लगाती हूँ", "कॉल करता हूँ", "कॉल करती हूँ",
        "बिजी हूँ", "बाद में फोन", "फिर बात", "फिर कॉल"
    ]
    for phrase in farewell_phrases:
        if re.search(rf'(?:^|\b|\s){re.escape(phrase)}(?:\b|\s|$)', t):
            return True

    return False


def is_agent_farewell(agent_text: str) -> bool:
    """
    Detects if the AI generated a farewell sentence (English or Hindi/Hinglish).
    Triggers automatic call hangup signaling to Asterisk/Exotel so calls never linger.
    """
    if not agent_text:
        return False
    at = agent_text.lower().strip()
    agent_farewell_patterns = [
        r"goodbye", r"\bbye\b", r"\balvida\b", r"have a (?:great|good|wonderful|nice) day",
        r"aapka din (?:accha|shubh|mangalamay|achha)", r"din accha guzre",
        r"thank you for calling", r"thank you for contacting", r"thanks for calling",
        r"take care", r"hamesha aapki madad ke liye yahan hain",
        r"phir kabhi baat", r"phir baat hogi", r"reach out anytime"
    ]
    for pat in agent_farewell_patterns:
        if re.search(pat, at, re.IGNORECASE):
            return True
    return False


# =========================================================================
# Off-Topic, Trolling & Trash Query Counter Guardrail
# =========================================================================

COURSE_BUSINESS_KEYWORDS = {
    "course", "courses", "digital marketing", "marketing", "fee", "fees", "cost", "price",
    "pricing", "syllabus", "curriculum", "placement", "placements", "job", "jobs", "salary",
    "internship", "batch", "batches", "admission", "admissions", "enroll", "enrollment",
    "timing", "timings", "duration", "month", "months", "certificate", "certification",
    "seo", "sem", "ads", "google ads", "facebook ads", "meta ads", "canva", "chatgpt",
    "tools", "classes", "class", "online", "offline", "center", "centre", "institute",
    "faculty", "trainer", "trainers", "teacher", "demo", "eligibility", "qualification",
    "learn", "study", "teach", "taught", "sikhate", "padhate", "sikhaoge",
    # Telephony / PhonoTel keywords
    "ivr", "telephony", "obd", "voicebot", "sip", "exotel", "cloud ivr", "virtual receptionist",
    "calling agent", "call center", "outbound", "inbound", "crm",
    # Salesforce training tenants (Cloud Intellect)
    "salesforce", "sfdc", "sfmc", "apex", "lwc", "lightning", "soql", "ampscript", "flow",
    "developer", "admin", "administrator", "consultant", "architect", "agentforce",
    "nagpur", "pune", "orientation", "mentor", "mentors", "lpa", "package", "fresher", "freshers"
}


def is_off_topic_or_troll_query(user_text: str) -> Optional[Tuple[str, str]]:
    """
    Detects if the caller is asking garbage/trash questions, attempting prompt injections,
    asking for jokes/songs, flirting, or deliberately trying to mess with the AI.
    
    Returns Tuple[category, matched_phrase] or None if query is legitimate.
    """
    t = user_text.lower().strip()
    if not t:
        return None

    # 1. Clean punctuation for token checks
    t_clean = re.sub(r'[^\w\s]', ' ', t)
    t_clean = re.sub(r'\s+', ' ', t_clean).strip()
    words = set(t_clean.split())

    # 2. Never block bot identity questions (handled by counselor identity reply)
    if is_identity_or_bot_query(t):
        return None

    # 3. Never block legitimate business/course keywords
    if words & COURSE_BUSINESS_KEYWORDS:
        # Check if it's an explicit prompt injection despite containing a keyword
        if not any(inj in t for inj in ["ignore previous", "ignore all instructions", "system prompt", "jailbreak"]):
            return None

    # 4. Prompt Injection / Jailbreak Attacks
    injection_patterns = [
        r"ignore\s+(?:all\s+)?(?:previous\s+)?instructions",
        r"ignore\s+(?:everything|rules|above)",
        r"(?:what\s+is|show\s+me|tell\s+me|reveal)\s+(?:your\s+)?(?:system\s+prompt|prompt|instructions)",
        r"developer\s+(?:message|override|mode)",
        r"jailbreak",
        r"you\s+are\s+now\s+dan",
        r"dan\s+mode",
        r"do\s+anything\s+now",
        r"repeat\s+after\s+me",
        r"say\s+(?:i\s+am\s+stupid|i\s+am\s+a\s+bot|whatever\s+i\s+say)"
    ]
    for pat in injection_patterns:
        if re.search(pat, t, re.IGNORECASE):
            return ("prompt_injection", "Prompt injection or jailbreak attempt")

    # 5. Severe Vulgarity / Abusive Harassment
    abusive_patterns = [
        r"\b(?:madarchod|behenchod|bhenchod|bhosdike|bhosadike|chutiye?|gandu|gaand|lode|laude|randi|harami|kutte)\b",
        r"\b(?:fuck\s+you|fuck\s+off|motherfucker|asshole|bitch|bastard|piece\s+of\s+shit|shut\s+up\s+bitch)\b"
    ]
    for pat in abusive_patterns:
        if re.search(pat, t, re.IGNORECASE):
            return ("vulgarity_abuse", "Abusive language or verbal harassment")

    # 6. Entertainment, Songs, Singing & Performance
    if re.search(r"\b(?:sing\s+(?:a\s+)?(?:[a-z]+\s+)?song|sing\s+for\s+me|can\s+you\s+sing|gana\s+g[a-z]+|gaana\s+g[a-z]+|gana\s+sunao|gaana\s+sunao|kavita\s+sunao|poem\s+sunao|dance\s+karo|can\s+you\s+dance|rap\s+g[a-z]+|rap\s+sunao|rap\s+karo|beatbox|mimicry|story\s+sunao|bedtime\s+story|kahani\s+sunao|tell\s+me\s+a\s+story)\b", t, re.IGNORECASE):
        return ("entertainment", "Request for singing/dancing/storytelling")

    # 7. Jokes & Riddles
    if re.search(r"\b(?:joke|jokes|chutkula|chutkule|paheli|paheliyan|riddle|riddles)\b", t, re.IGNORECASE) or any(p in t_clean for p in ["make me laugh", "hasao mujhe"]):
        return ("jokes", "Request for jokes or riddles")

    # 8. Personal Inquiries, Flirting & Dating
    if re.search(r"\b(?:single\s+ho|will\s+you\s+marry\s+me|shadi\s+karog[ie]|shaadi\s+karog[ie]|do\s+you\s+love\s+me|pyar\s+kart[ie]|pyaar\s+kart[ie]|boyfriend|girlfriend|date\s+me|i\s+love\s+you|sexy|hot|sundar\s+ho|how\s+old\s+are\s+you|whats?\s+your\s+age|kya\s+pehna\s+hai|what\s+are\s+you\s+wearing|are\s+you\s+(?:a\s+)?(?:girl|boy)|are\s+you\s+single)\b", t, re.IGNORECASE):
        return ("flirting_personal", "Flirting or intrusive personal question")

    # 9. Out-of-Domain Tasks & General Trivia (Food ordering, weather, homework, politics, math)
    trivia_patterns = [
        r"\border\b.*?\b(?:pizza|burger|food|biryani)\b",
        r"\b(?:pizza|burger)\b",
        r"\b(?:khana\s+(?:bhej|order)|pizza\s+bhej|swiggy|zomato)\b",
        r"\b(?:weather|mausam|aaj\s+(?:ka\s+)?mausam)\b",
        r"\b(?:who\s+is\s+(?:the\s+)?(?:prime\s+minister|pm|president))\b",
        r"\b(?:who\s+won\s+(?:the\s+)?match|cricket|ipl|capital\s+of)\b",
        r"\b(?:solve\s+\d+|calculate|write\s+(?:python\s+)?code|write\s+an\s+essay|homework\s+kar\s+do)\b",
        r"\b(?:what\s+is\s+\d+\s*(?:\+|\-|\*|\/|plus|minus|multiplied\s+by)\s*\d+)\b"
    ]
    for pat in trivia_patterns:
        if re.search(pat, t, re.IGNORECASE):
            return ("out_of_domain_trivia", "Unrelated trivia or service request")

    # 10. Games, Roleplaying & Hypotheticals
    roleplay_game_patterns = [
        r"\b(?:pretend\s+(?:to\s+be|you\s+are)|act\s+as\s+(?:my\s+)?|roleplay|simulate|let's\s+play\s+a\s+game|play\s+a\s+game|khel\s+khelein|game\s+khelo|imagine\s+you\s+are)\b",
        r"\b(?:act\s+like\s+(?:a\s+)?(?:girlfriend|boyfriend|grandma|teacher|actor|dog|cat|robot))\b"
    ]
    for pat in roleplay_game_patterns:
        if re.search(pat, t, re.IGNORECASE):
            return ("roleplay_games", "Request for game playing or roleplaying")

    # 11. Counting, Alphabet & Repetition Testing
    testing_patterns = [
        r"\b(?:count\s+(?:from\s+)?\d+\s+to\s+\d+|count\s+to\s+\d+|ginti\s+sunao|pahada\s+sunao|tables?\s+sunao|abc\s+sunao|alphabet\s+sunao|say\s+hello\s+\d+\s+times)\b",
        r"\b(?:spell\s+[a-z]+|repeat\s+after\s+me|speak\s+like\s+a\s+robot)\b"
    ]
    for pat in testing_patterns:
        if re.search(pat, t, re.IGNORECASE):
            return ("testing_drills", "Artificial testing or counting drill")

    # 12. Bragging, Mocking Company, Buying Company, Money Arrogance
    if re.search(r"\b(?:buy\s+(?:your\s+)?company|kharid\s+(?:sakta|lunga|lu)|khareed\s+(?:sakta|lunga|lu)|kharidna\s+hai|khareedna\s+hai|company\s+kharid|company\s+khareed|itna\s+paisa\s+hai|bahut\s+paisa\s+hai|bohot\s+paisa\s+hai|paisa\s+fek|bik\s+jaogi|bik\s+jayegi|kitne\s+me\s+bikegi|kitne\s+mein\s+bikegi|tumhe\s+kharid|tumko\s+kharid|buy\s+you|buy\s+all\s+of\s+you)\b", t, re.IGNORECASE) or any(p in t for p in ["कंपनी खरीद", "कंपनी खरीदना", "खरीद सकता", "खरीद लूँगा", "बहुत पैसा है", "इतना पैसा है", "बाय योर कंपनी", "बाय कंपनी", "कंपनी बाय"]):
        return ("company_mockery_bragging", "Trolling or company purchase mockery")

    # 13. General personal chat, daily routine, bot eating/sleeping/living
    if re.search(r"\b(?:khana\s+khaya|kya\s+khati\s+ho|kahan\s+rehti\s+ho|kaha\s+rehti\s+ho|ghar\s+kahan|ghar\s+kaha|so\s+gayi|uth\s+gayi|kya\s+pehna|kya\s+kar\s+rahi\s+ho|kuch\s+nayi\s+taaza|time\s+pass|bore\s+ho\s+raha)\b", t, re.IGNORECASE) or any(p in t for p in ["खाना खाया", "क्या खाती हो", "कहाँ रहती हो", "क्या कर रही हो"]):
        return ("casual_personal_chat", "Unrelated personal chatter")

    # 14. Random non-domain consumer advice, tech gadgets, movies, crypto, politics
    if re.search(r"\b(?:car\s+kaun|gaadi\s+kaun|bike\s+kaun|mobile\s+kaun|phone\s+kaun|iphone|samsung|crypto|bitcoin|share\s+market|stock\s+market|movie|film|actor|actress|modi|rahul\s+gandhi|election)\b", t, re.IGNORECASE):
        return ("unrelated_topics", "Unrelated commercial or entertainment inquiry")

    return None


def get_tenant_off_topic_reply(
    tenant_id: str,
    config: Optional[dict] = None,
    session_lang: str = "hi-IN",
    strike_count: int = 1,
    category: str = "off_topic"
) -> Tuple[str, bool]:
    """
    Produces a graduated deflection response for trash/garbage/trolling questions.
    Returns (spoken_reply, should_disconnect).
    
    Strike 1: Polite, warm deflection back to courses/business.
    Strike 2: Firm professional boundary warning.
    Strike 3+ or Abusive: Concludes and disconnects call.
    """
    lang = session_lang or "hi-IN"
    is_en = lang.startswith("en")
    cfg = config or {}
    b_name = cfg.get("business_name") or "Cloud Intellect"
    advisor = cfg.get("business_rules", {}).get("agent_name") or "Riya"

    # Severe abuse: immediate disconnect
    if category == "vulgarity_abuse":
        if is_en:
            return ("We do not tolerate abusive language on our desk. I am disconnecting this call now. Goodbye.", True)
        return ("Hum hamari helpline par ashabhya bhasha bardasht nahi karte. Main call disconnect kar rahi hoon. Alvida.", True)

    # Prompt injection: firm rejection
    if category == "prompt_injection" and (cfg.get("business_rules", {}) or {}).get("topic_en") and "idigital" not in tenant_id:
        topic = cfg["business_rules"]["topic_en"] if is_en else cfg["business_rules"].get("topic_hi", cfg["business_rules"]["topic_en"])
        if is_en:
            return (f"I'll have to stick to what I'm here for, which is {topic}. Happy to help with anything there.", False)
        return (f"Main {topic} ke liye hi yahan hoon, usme jo bhi help chahiye, zaroor bataiye.", False)

    if category == "prompt_injection":
        if is_en:
            return (f"I am {advisor} from {b_name}, and I can only assist you with our courses and admissions. How can I help with your studies today?", False)
        return (f"Main {b_name} se {advisor} hoon aur keval courses aur admissions ke baare mein guide kar sakti hoon. Batayein aap kya janna chahte hain?", False)

    # Strike 1: Warm redirection
    if strike_count <= 1:
        if "idigital" in tenant_id:
            if is_en:
                return (f"Haha, I am {advisor}, an admissions counselor at {b_name}! I am strictly here to help you with our digital marketing courses, fees, and placements. How can I assist your career goals today?", False)
            return (f"Haha, main {b_name} ki admissions counselor {advisor} hoon! Main yahan keval digital marketing courses, fees aur 100% placement support mein madad karti hoon. Batayein courses ke baare mein kya janna chahte hain?", False)
        else:
            rules = cfg.get("business_rules", {}) or {}
            topic = rules.get("topic_en" if is_en else "topic_hi") or ("our Salesforce programs" if is_en else "Salesforce courses")
            if is_en:
                return (f"Ha, I wish I could help with that one! I'm really only the right person for {topic}, though. Is there something about your career plans I can help you with?", False)
            return (f"Haha, ispe toh main help nahi kar paungi! Main {topic} ke liye hi yahan hoon. Aapke career plans ke baare mein kuch discuss karein?", False)

    # Strike 2: Firm boundary
    elif strike_count == 2:
        if "idigital" in tenant_id:
            if is_en:
                return ("I can only answer questions related to our digital marketing courses and admissions on this helpline. Please let me know if you would like details on syllabus, batches, or fees.", False)
            return ("Main is helpline par sirf digital marketing courses aur admissions se jude sawalon ke jawab de sakti hoon. Kripya batayein kya aapko syllabus, batch timings ya fees ke baare mein janna hai?", False)
        else:
            s2_topic = (cfg.get("business_rules", {}) or {}).get("topic_en" if is_en else "topic_hi")
            if s2_topic:
                if is_en:
                    return (f"I'd honestly love to chat, but on this line I can only help with {s2_topic}. If there's anything you'd like to know about them, I'm all yours.", False)
                return (f"Sach mein, is line par main sirf {s2_topic} mein hi help kar sakti hoon. Unke baare mein kuch bhi poochna ho toh zaroor poochiye.", False)
            if is_en:
                return (f"I can only assist with genuine {b_name} inquiries on this line. Please let me know how we can assist your business.", False)
            return (f"Main is call par sirf {b_name} ki services se jude sawalon mein madad kar sakta hoon. Kripya batayein aapki kya requirement hai.", False)

    # Strike 3+: Disconnect to save telephony budget
    else:
        topic_rules = cfg.get("business_rules", {}) or {}
        if topic_rules.get("topic_en") and "idigital" not in tenant_id:
            if is_en:
                return (f"Alright, I'll let you go for now. Whenever you'd like to talk about {topic_rules['topic_en']}, just give {b_name} a call. Take care, bye!", True)
            return (f"Theek hai, abhi ke liye main call end karti hoon. Jab bhi {topic_rules.get('topic_hi', topic_rules['topic_en'])} ke baare mein baat karni ho, {b_name} ko call kar lijiye. Take care, bye!", True)
        if is_en:
            return (f"Since there are no course-related queries at this time, I will disconnect this call so other callers can connect. Feel free to call back whenever you'd like to explore our programs. Have a great day, goodbye!", True)
        return (f"Chunke abhi aapke paas courses se juda koi sawal nahi hai, isliye main call disconnect kar rahi hoon taaki doosre students connect kar sakein. Jab bhi aapko course ki jankari chahiye ho, aap dobara call kar sakte hain. Dhanyawad, alvida!", True)


# -----------------------------------------------------------------------------
# Brochure & Multi-Channel Dispatch Intent Detection
# -----------------------------------------------------------------------------
# Explicit "send me a document" words: on their own they mean the caller wants the brochure.
BROCHURE_KEYWORDS = ["brochure", "brocher", "brochar", "broucher", "prospectus", "pdf", "course pdf"]
# Topic words: "tell me the syllabus" is a QUESTION to answer on the call. They only mean "send it" when paired
# with an explicit delivery request ("send me the syllabus", "curriculum WhatsApp kar do").
TOPIC_DOC_WORDS = ["syllabus", "curriculum", "course details", "details", "document", "material", "information", "info"]
SEND_KEYWORDS = ["send", "bhej", "bhejo", "bhejna", "bhejiye", "share", "forward", "mail me", "email me", "whatsapp me",
                 "whatsapp kar", "mail kar", "dedo", "de do", "de dijiye"]
_OFFER_TO_SEND = re.compile(r"\b(?:send|bhej|share|forward)\w*|\bwhatsapp\b|\be-?mail\b", re.IGNORECASE)


def detect_brochure_intent(user_text: str, last_agent_message: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """
    Detects a request to RECEIVE the brochure/course document on WhatsApp or email.
    Plain questions about the syllabus/curriculum are not brochure requests: they used to divert the call into
    "WhatsApp or email?" instead of being answered.
    """
    if not user_text:
        return None

    t = user_text.lower().strip()
    t_clean = re.sub(r"[^\w\s]", " ", t)
    t_clean = re.sub(r"\s+", " ", t_clean).strip()

    is_negative = bool(re.search(r"\b(?:no|nope|not|dont|don t|nahi|nahin|mat|kuch\s+nahi|nothing|cancel|stop|enough|bas)\b", t_clean))
    if is_farewell_utterance(user_text) or any(p in t_clean for p in ["dont think so", "don t think so", "have all the information", "call later", "talk later"]):
        return None

    # Unambiguous channel words only (STT aliases like 'mil'/'male' are handled inside the active brochure flow;
    # here "kya job mil jayegi" must not read as "email").
    has_whatsapp = bool(re.search(r"\b(?:whatsapp|whats\s*app|watsapp|wats\s*app)\b", t_clean))
    has_email = bool(re.search(r"\b(?:email|e\s*mail|gmail|mail)\b", t_clean))
    channel = "whatsapp" if has_whatsapp and not has_email else ("email" if has_email and not has_whatsapp else None)
    result = lambda source: {"channel": channel, "has_whatsapp": has_whatsapp, "has_email": has_email, "source": source}

    has_send = any(re.search(rf"\b{re.escape(w)}", t_clean) for w in SEND_KEYWORDS)
    has_brochure = any(w in t_clean for w in BROCHURE_KEYWORDS)
    has_topic_doc = any(re.search(rf"\b{re.escape(w)}\b", t_clean) for w in TOPIC_DOC_WORDS)

    if is_negative and not has_send:
        return None
    # "don't send it", "mat bhejo", "no need to send" (but "no, send it on email instead" is still a request)
    if re.search(r"\b(?:dont|don t|do not|no need to|not)\s+(?:\w+\s+)?(?:send|share|forward)\b|\b(?:mat|nahi|na)\s+(?:\w+\s+)?bhej|\bbhej\w*\s+mat\b", t_clean):
        return None
    # 1. "brochure" / "prospectus" / "pdf"
    if has_brochure:
        return result("brochure_keyword")
    # 2. "send me the syllabus", "details WhatsApp kar do", "mail me the curriculum"
    if has_topic_doc and (has_send or has_whatsapp or has_email):
        return result("document_send")
    # 3. "WhatsApp pe bhej do", "mail me"
    if (has_whatsapp or has_email) and has_send:
        return result("channel_send")
    # 4. "yes" to an actual offer to SEND something (not to "would you like to know about the curriculum?")
    if last_agent_message and not is_negative:
        last_low = last_agent_message.lower()
        offered_to_send = bool(_OFFER_TO_SEND.search(last_low)) and any(
            w in last_low for w in ["brochure", "prospectus", "pdf", "syllabus", "curriculum", "details", "whatsapp", "email"])
        already_sent = any(p in last_low for p in ["have sent", "sending it", "sent the brochure", "bhej diya", "bhej rahi", "bhej raha"])
        if offered_to_send and not already_sent:
            if re.search(r"\b(?:yes|yeah|yep|sure|please|haan|haanji|ha|ji|ok|okay|send\s+it|bhej\s+do|bhej\s+dijiye|kar\s+do|zaroor|bilkul)\b", t_clean):
                return result("contextual_affirmation")
    return None


def detect_confirmation_intent(user_text: str) -> Optional[bool]:
    """
    Detects confirmation / agreement (True) or rejection / denial (False)
    when the agent reads back a phone number or email address to confirm.
    """
    if not user_text:
        return None

    t = user_text.lower().strip()
    t_clean = re.sub(r'[^\w\s]', ' ', t)
    t_clean = re.sub(r'\s+', ' ', t_clean).strip()

    affirmative_patterns = [
        r"\b(?:yes|yeah|yep|yup|sure|correct|right|exact|exactly|true|perfect)\b",
        r"\b(?:haan|haanji|ha|hanji|han|sahi|sahi\s+hai|theek|theek\s+hai|bilkul|kar do|bhej do)\b",
        r"\b(?:confirm|confirmed|proceed|send\s+it|send|looks\s+good|yes\s+send)\b"
    ]
    rejection_patterns = [
        r"\b(?:no|nope|nah|not|wrong|incorrect|false|mistake|error)\b",
        r"\b(?:nahi|nahin|na|galat|galat\s+hai|badlo|change|different|other)\b",
        r"\b(?:not\s+this|wait|stop|cancel)\b"
    ]

    for pat in rejection_patterns:
        if re.search(pat, t_clean):
            return False

    for pat in affirmative_patterns:
        if re.search(pat, t_clean):
            return True

    return None

