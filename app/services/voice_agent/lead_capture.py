"""
Callback details (name, number, reason) taken when a live transfer isn't possible.

Anything the caller said used to be stored as the answer ("Thank you, Fees kitni hai?!") and the call then hung up.
Here an utterance is only accepted if it looks like the answer; a question is answered first and the detail asked for
again, at most twice, and whatever is known is saved even if the caller never gives the rest.
"""
import re
from typing import Any, Dict, Optional

from app.services.integrations.crm import normalize_phone
from app.services.messaging.brochure_service import WORD_TO_DIGIT, extract_phone_number, format_phone_for_speech
from app.services.voice_agent.intent_detector import detect_confirmation_intent

MAX_DETOURS = 2   # questions answered while still asking for the same details
MAX_ATTEMPTS = 2  # unusable answers per step before moving on

_QUESTION_WORDS = re.compile(
    r"\b(?:kya|kyu|kyun|kyon|kitn[aie]|kais[aei]|kab|kahan|kaha|kaun|kaunsa|kaunsi|konsa|konsi|batao|bataiye|bataie|batana|"
    r"what|what's|how|when|where|why|who|which|can|could|do you|does|is there|are there|tell me)\b|"
    r"क्या|कितन|कैस|कब|कहाँ|कहां|कौन|क्यों|बताइए|बताओ", re.IGNORECASE)
_TOPIC_WORDS = re.compile(
    r"\b(?:fee|fees|course|courses|placement|placements|batch|batches|duration|timing|timings|syllabus|certificate|"
    r"admission|salary|package|internship|emi|discount|price|cost|demo|brochure|class|classes|online|offline)\b|"
    r"फीस|कोर्स|प्लेसमेंट|बैच|एडमिशन", re.IGNORECASE)
_REFUSAL = re.compile(
    r"\b(?:nahi (?:batana|bataunga|bataungi|dena|chahiye)|no need|rehne do|rehne dijiye|not comfortable|don't want|"
    r"do not want|skip|zaroorat nahi|zarurat nahi|no thanks?|no thank you|nahi rehne|chhodo|chodo)\b", re.IGNORECASE)
_SAME_NUMBER = re.compile(
    r"\b(?:is+i|yahi|yehi|same|this(?: same)?(?: number| one)|current)\b|इसी|यही", re.IGNORECASE)

_NAME_LEAD_IN = re.compile(
    r"^.*?\b(?:my name is|my name's|name is|this is|i am|i'm|myself|mera (?:shubh )?naam|naam)\b\s*|^.*?(?:मेरा नाम|नाम)\s*",
    re.IGNORECASE)
_NAME_TAIL = re.compile(
    r"\s+(?:hai|he|hain|hoon|hu|hun|here|speaking|(?:bol|baat kar) (?:raha|rahi)(?: hoon| hu| hun)?|है|हूँ|हूं|बोल रहा.*|बोल रही.*)\s*$",
    re.IGNORECASE)
# Trimmed from either end of a candidate name
_EDGE_WORDS = {"ji", "haan", "han", "haanji", "hanji", "yes", "yeah", "ok", "okay", "hello", "hi", "sure", "sir", "madam", "maam",
               "mam", "main", "mai", "its", "it's", "theek", "thik", "achha", "accha", "acha", "um", "uh", "hmm", "जी", "हाँ", "मैं",
               "हेलो"}
# Never part of a name: their presence means the caller said something else
_NOT_NAME = {
    "nahi", "nahin", "no", "not", "nope", "wait", "ruko", "rukiye", "ek", "minute", "second", "sorry", "please", "thank", "thanks",
    "you", "me", "mujhe", "mera", "meri", "mere", "aap", "aapka", "aapko", "hum", "humko", "tum", "call", "phone", "number", "counselor",
    "counsellor", "baat", "karna", "karni", "karo", "kar", "chahiye", "chahie", "want", "need", "talk", "speak", "later", "baad", "abhi",
    "suno", "suniye", "bolo", "boliye", "repeat", "phir", "fir", "se", "ko", "ka", "ki", "ke", "par", "pe", "aur", "and", "the", "a",
    "to", "in", "of", "awaz", "aawaz", "samajh", "busy", "bye", "good", "morning", "evening", "time", "interested", "already", "just",
    "naam", "name", "hai", "hoon", "right", "wrong", "correct", "sahi", "galat", "bilkul", "connect", "transfer", "someone", "नहीं",
    "looking", "calling", "asking", "student", "fine", "great", "hold", "on",
}


def is_question(text: str) -> bool:
    """True when the caller is asking something rather than answering. STT adds "?" to unsure single words, so that
    alone doesn't count."""
    t = (text or "").strip()
    if not t or ("?" not in t and _REFUSAL.search(t)):
        return False
    if _QUESTION_WORDS.search(t) or _TOPIC_WORDS.search(t):
        return True
    return "?" in t and len(t.split()) >= 4


def extract_name(text: str) -> Optional[str]:
    """The caller's name from "Rahul", "mera naam Rahul Sharma hai", "this is Priya"..., or None if it isn't one."""
    t = re.sub(r"[?!.,।\"]+", " ", (text or "")).strip()
    if not t or re.search(r"\d", t) or is_question(text):
        return None
    t = _NAME_LEAD_IN.sub("", t, count=1)
    t = _NAME_TAIL.sub("", " " + t).strip()
    words = t.split()
    while words and words[0].lower() in _EDGE_WORDS:
        words.pop(0)
    while words and words[-1].lower() in _EDGE_WORDS:
        words.pop()
    if not 1 <= len(words) <= 4 or any(w.lower() in _NOT_NAME for w in words):
        return None
    if any(len(w) < 2 for w in words) and len(words) == 1:
        return None
    return " ".join(w if w[:1].isupper() else w.capitalize() for w in words)[:80]


def _digit_count(text: str) -> int:
    n = 0
    for tok in re.sub(r"[-.,]", " ", (text or "").lower()).split():
        n += sum(c.isdigit() for c in tok) or (1 if tok in WORD_TO_DIGIT and tok not in ("do", "no", "oh") else 0)
    return n


def caller_line(session: Dict[str, Any]) -> Optional[str]:
    """The number the caller is on, when it is a real one (not "unknown" or an extension)."""
    return normalize_phone(session.get("caller_number"))


def ask(session: Dict[str, Any], step: str, is_en: bool) -> str:
    """The question for a step."""
    if step == "name":
        return "May I have your name for the callback?" if is_en else "Callback ke liye aapka naam bata dijiye?"
    if step == "phone":
        if caller_line(session) and not session.get("lead_other_number"):
            return "Should our team call you back on this same number?" if is_en else "Hamari team aapko isi number par call kare?"
        return "Which number should we call you on?" if is_en else "Kis number par call karein, bata dijiye?"
    return ("What would you like to discuss with the counselor: fees, batches, or something else?" if is_en else
            "Counselor se kis baare mein baat karni hai, fees, batches ya kuch aur?")


def _go_to(session: Dict[str, Any], step: str):
    session["lead_step"] = step
    session["lead_attempts"] = 0


def _done(session: Dict[str, Any], is_en: bool, reason: Optional[str]) -> Dict[str, Any]:
    if reason:
        session["lead_reason"] = reason
    session["lead_step"] = "done"
    name = session.get("lead_name") or ""
    if is_en:
        text = f"Thanks{', ' + name if name else ''}, I've noted that and our counselor will call you back soon. Is there anything else you'd like to know?"
    else:
        text = f"Thank you{' ' + name if name else ''}, maine note kar liya hai, hamare counselor aapko jaldi call karenge. Aur kuch jaanna hai aapko?"
    return {"say": text, "answer_first": False, "done": True}


def next_turn(session: Dict[str, Any], text: str, is_en: bool) -> Dict[str, Any]:
    """
    Advances the capture by one caller turn and updates `session`. Returns:
      say           what to say (after the answer, if answer_first)
      answer_first  the caller asked something: answer it from the knowledge base before `say`
      done          details are complete (or given up on): save the lead and return to normal conversation
    """
    step = session.get("lead_step") or "name"

    if step == "reason":
        out = _done(session, is_en, text)
        # "fees" is a reason; "fees kitni hai?" is a reason AND a question that deserves an answer now
        out["answer_first"] = bool(_QUESTION_WORDS.search(text)) or ("?" in text and len(text.split()) >= 4)
        return out

    phone = None
    if step == "phone":
        spoken = f"{session.get('lead_phone_partial') or ''} {text}".strip()
        phone = normalize_phone(extract_phone_number(spoken))

    if not phone and is_question(text) and not (step == "phone" and _SAME_NUMBER.search(text)):
        session["lead_detours"] = int(session.get("lead_detours") or 0) + 1
        if session["lead_detours"] > MAX_DETOURS:
            # They want to talk, not fill in a form: keep what we have and carry on with the conversation
            session["lead_reason"] = session.get("lead_reason") or text
            session["lead_step"] = "done"
            return {"say": "", "answer_first": True, "done": True}
        return {"say": ask(session, step, is_en), "answer_first": True, "done": False}

    if step == "name":
        name = extract_name(text)
        if name:
            session["lead_name"] = name
            _go_to(session, "phone")
            return {"say": (f"Thanks, {name}! " if is_en else f"Thank you, {name}! ") + ask(session, "phone", is_en),
                    "answer_first": False, "done": False}
        session["lead_attempts"] = int(session.get("lead_attempts") or 0) + 1
        if _REFUSAL.search(text) or session["lead_attempts"] >= MAX_ATTEMPTS:
            _go_to(session, "phone")
            return {"say": ("No problem. " if is_en else "Koi baat nahi. ") + ask(session, "phone", is_en),
                    "answer_first": False, "done": False}
        return {"say": ("Sorry, I didn't catch your name. Could you say it once more?" if is_en else
                        "Sorry, naam theek se sunai nahi diya. Ek baar phir bata dijiye?"),
                "answer_first": False, "done": False}

    # step == "phone"
    line = caller_line(session)
    if phone:
        session["lead_phone"] = phone
        session.pop("lead_phone_partial", None)
        _go_to(session, "reason")
        digits = format_phone_for_speech(phone[-10:])
        return {"say": (f"Got it, {digits}. " if is_en else f"Theek hai, {digits} note kar liya. ") + ask(session, "reason", is_en),
                "answer_first": False, "done": False}
    if _digit_count(text) >= 3:  # number spoken in pieces
        session["lead_phone_partial"] = f"{session.get('lead_phone_partial') or ''} {text}".strip()[-200:]
        session["lead_attempts"] = int(session.get("lead_attempts") or 0) + 1
        if session["lead_attempts"] <= MAX_ATTEMPTS:
            return {"say": "Okay, and the rest of the number?" if is_en else "Ji, aage ke digits bata dijiye?",
                    "answer_first": False, "done": False}
    confirmed = detect_confirmation_intent(text)
    if line and not session.get("lead_other_number"):
        if _SAME_NUMBER.search(text) or confirmed:
            session["lead_phone"] = line
            _go_to(session, "reason")
            return {"say": ("Great. " if is_en else "Theek hai. ") + ask(session, "reason", is_en), "answer_first": False, "done": False}
        if confirmed is False and not _REFUSAL.search(text):
            session["lead_other_number"] = True
            session["lead_attempts"] = 0
            return {"say": ask(session, "phone", is_en), "answer_first": False, "done": False}
    session["lead_attempts"] = int(session.get("lead_attempts") or 0) + 1
    if _REFUSAL.search(text) or session["lead_attempts"] >= MAX_ATTEMPTS:
        session["lead_phone"] = line or session.get("lead_phone")
        session.pop("lead_phone_partial", None)
        _go_to(session, "reason")
        return {"say": ("No problem. " if is_en else "Koi baat nahi. ") + ask(session, "reason", is_en), "answer_first": False, "done": False}
    if line and not session.get("lead_other_number"):
        return {"say": ask(session, "phone", is_en), "answer_first": False, "done": False}
    return {"say": ("Sorry, I didn't get the full number. Please say all ten digits once more?" if is_en else
                    "Sorry, number poora nahi mila. Das digits ek baar phir bata dijiye?"), "answer_first": False, "done": False}
