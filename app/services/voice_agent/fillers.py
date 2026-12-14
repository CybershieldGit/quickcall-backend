"""
Conversational Fillers & Immediate Audio Acknowledgment Module
Pre-synthesizes and streams natural conversational filler words ('Sure!', 'Ji bilkul!', 'Alright!', 'Haanji bilkul!')
in ~0-50ms directly to the phone while Groq LLM + Sarvam TTS generate the full response in the background.
Eliminates all perceived latency on substantive caller queries.
"""
import re
import random
import asyncio
from typing import Dict, List, Optional, Tuple
from app.core.tts_engine import synthesize_pcm, chunk_pcm_audio, _detect_sarvam_language

# Pre-synthesized in-memory cache of 640-byte 8000Hz PCM chunks
FILLER_AUDIO_CACHE: Dict[str, List[bytes]] = {}

# Fillers by what the caller is doing, so the filler fits the moment instead of being random. Each intent has two
# phrasings that alternate. Hinglish lines are gender-neutral, because the agent may be male or female.
FILLERS_BY_INTENT: Dict[str, Dict[str, List[str]]] = {
    # Caller shares their situation, background, preference or reason: "I have no interest in coding, that's why..."
    "acknowledge": {"en": ["Understood.", "Got it."], "hi": ["Theek hai, samajh mein aaya.", "Ji, samajh mein aaya."]},
    # Caller asks for a specific fact the agent has to look up: fees, dates, duration, timings, seats
    "lookup": {"en": ["Let me check.", "One moment, let me check."], "hi": ["Ek second, dekhte hain.", "Ek minute, check karte hain."]},
    # Caller is worried, confused or has a problem
    "concern": {"en": ["I understand.", "I completely understand."], "hi": ["Ji, bilkul samajh mein aata hai.", "Aapki baat samajh mein aati hai."]},
    # Caller asks the agent to do something: send, book, call back, share
    "request": {"en": ["Sure.", "Of course."], "hi": ["Ji, zaroor.", "Ji, bilkul."]},
    # Caller asks for an explanation: tell me about, how does, what will I learn
    "explain": {"en": ["Okay.", "Alright."], "hi": ["Ji.", "Theek hai."]},
}

ENGLISH_FILLERS = [f for v in FILLERS_BY_INTENT.values() for f in v["en"]]
HINDI_FILLERS = [f for v in FILLERS_BY_INTENT.values() for f in v["hi"]]
ALL_FILLERS = ENGLISH_FILLERS + HINDI_FILLERS

# Example caller lines per intent, matched by meaning (sentence embeddings), not by exact words
_INTENT_EXAMPLES: Dict[str, List[str]] = {
    "acknowledge": [
        "I have no interest in coding, that's why I am asking about the Salesforce course",
        "I'm a fresher, I just finished my graduation",
        "I currently work in sales and want to move into tech",
        "I don't want to learn programming",
        "I am from a non-technical background",
        "I prefer weekend classes because I have a full-time job",
        "my budget is limited right now",
        "I already know Java and some SQL",
        "I want to switch my career",
        "mujhe coding mein interest nahi hai isliye pooch raha hoon",
        "main abhi job kar raha hoon",
    ],
    "lookup": [
        "what is the fee for the course",
        "how long is the course",
        "when does the next batch start",
        "are seats still available",
        "what are the class timings",
        "is there an EMI option",
        "what is the duration of the program",
        "fees kitni hai",
        "next batch kab start hoga",
        "course kitne mahine ka hai",
    ],
    "concern": [
        "I'm worried I won't get a job after the course",
        "I'm confused about which course to choose",
        "I had a bad experience with another institute",
        "I'm not sure I will be able to manage it",
        "my payment failed and money got deducted",
        "I am scared it will be too difficult for me",
        "mujhe darr hai ki job milegi ya nahi",
    ],
    "request": [
        "can you send me the brochure",
        "please call me back tomorrow",
        "I want to book a demo class",
        "share the details on WhatsApp",
        "can you schedule a counselling session for me",
        "brochure bhej dijiye",
        "mujhe callback chahiye",
    ],
    "explain": [
        "tell me about the Salesforce developer course",
        "what will I learn in this program",
        "how does the placement support work",
        "what is Marketing Cloud",
        "can you explain the syllabus",
        "course ke baare mein bataiye",
    ],
}

# Strong word signals, checked first (they also cover Hinglish, which the English embedding model handles less well)
_INTENT_KEYWORDS: List[Tuple[str, re.Pattern]] = [
    ("concern", re.compile(r"\b(worried|worry|scared|afraid|confused|not sure|problem|issue|failed|complain|darr|pareshan|tension|dikkat)\b", re.I)),
    ("request", re.compile(r"\b(send|share|call me|callback|call back|book|schedule|bhej|bhejo|bhejiye)\b", re.I)),
    ("lookup", re.compile(r"\b(fee|fees|cost|price|emi|duration|how long|how much|when does|timing|timings|seats?|kitn[aei]|kab)\b", re.I)),
    ("acknowledge", re.compile(r"\b(i am|i'm|i have|i don't|i do not|i work|i prefer|i already|my background|that's why|because|isliye|main abhi|mujhe .* nahi)\b", re.I)),
    ("explain", re.compile(r"\b(tell me about|explain|how does|what is|what will|syllabus|bataiye|batao)\b", re.I)),
]

_INTENT_VECS = None  # (labels, matrix) built once from _INTENT_EXAMPLES
_MIN_SIMILARITY = 0.42


def _intent_vectors():
    global _INTENT_VECS
    if _INTENT_VECS is None:
        import numpy as np
        from app.services.knowledge.rag_engine import embed_text
        labels, rows = [], []
        for intent, examples in _INTENT_EXAMPLES.items():
            for ex in examples:
                vec = embed_text(ex)
                if vec:
                    labels.append(intent)
                    rows.append(vec)
        _INTENT_VECS = (labels, np.array(rows, dtype="float64")) if rows else ([], None)
    return _INTENT_VECS


def classify_filler_intent(caller_text: str) -> Optional[str]:
    """What the caller is doing, by meaning: acknowledge, lookup, concern, request or explain (None if unclear)."""
    text = (caller_text or "").strip()
    if not text:
        return None
    try:
        import numpy as np
        from app.services.knowledge.rag_engine import embed_text
        labels, matrix = _intent_vectors()
        if matrix is not None:
            vec = embed_text(text)
            if vec:
                with np.errstate(all="ignore"):  # macOS Accelerate raises spurious matmul warnings; results are correct
                    sims = matrix @ np.array(vec, dtype="float64")
                best = int(sims.argmax())
                if float(sims[best]) >= _MIN_SIMILARITY:
                    # A clear word signal for a different intent wins only when the meaning match is weak
                    kw = next((i for i, rx in _INTENT_KEYWORDS if rx.search(text)), None)
                    if kw and kw != labels[best] and float(sims[best]) < 0.55:
                        return kw
                    return labels[best]
    except Exception as e:
        print(f"[Fillers] semantic intent failed, using keywords: {e}")
    return next((i for i, rx in _INTENT_KEYWORDS if rx.search(text)), None)


def choose_filler(caller_text: str, session: Optional[Dict] = None) -> Optional[str]:
    """
    The filler that fits this caller turn, or None. Gated by should_use_filler (never on greetings, yes/no, identity,
    farewells or back-to-back turns), matched to the caller's intent and language, and never the same as last time.
    """
    if not should_use_filler(caller_text, session):
        return None
    intent = classify_filler_intent(caller_text)
    if not intent:
        return None
    lang = (session.get("language") if session else None) or _detect_sarvam_language(caller_text)
    options = FILLERS_BY_INTENT[intent]["hi" if (lang and lang.startswith("hi")) else "en"]
    last = session.get("last_filler_word") if session else None
    chosen = options[1] if options[0] == last and len(options) > 1 else options[0]
    if session is not None:
        session["last_filler_turn"] = session.get("turn_index", 0)
        session["last_filler_word"] = chosen
    return chosen


PLEASANTRIES_AND_GREETINGS = {
    "hello", "hi", "hey", "namaste", "good morning", "good afternoon", "good evening",
    "how are you", "how are you doing", "how do you do", "how r u", "how are u",
    "whats up", "what is up", "hope you are doing well", "how is it going",
    "thank you", "thanks", "thanks a lot", "thank you so much", "thank u",
    "welcome", "you are welcome", "nice to meet you", "good to talk to you"
}

SIMPLE_ACKS = {
    "ok", "okay", "got it", "understood", "i see", "alright", "sure", "fine", "cool",
    "great", "done", "yes", "yeah", "yep", "no", "nope", "not really", "correct", "right",
    "nothing", "no thanks", "not now", "later", "nevermind",
    "theek hai", "achha", "accha", "shukriya", "dhanyawad", "theek", "haanji"
}


async def warmup_fillers():
    """Pre-synthesizes all multilingual conversational fillers into RAM concurrently at startup."""
    from app.config import settings
    if not getattr(settings, "ENABLE_CONVERSATIONAL_FILLERS", False):
        print("⚡ [Fillers] Conversational fillers disabled (direct sub-400ms streaming mode active).")
        return

    global FILLER_AUDIO_CACHE
    from app.services.ai import tts_engine as tts
    TTS_PATIENT = tts.TTS_PATIENT

    async def _warm_one(text: str):
        # Cached fillers must be in the call's own voice, so wait for a Cartesia slot rather than use Edge
        TTS_PATIENT.set(True)  # each gather() task has its own context copy
        try:
            key = f"filler|{tts._tts_cache_key(text, 8000)}"
            pcm = tts.load_static_clip(key)
            if not pcm:
                tts._SARVAM_SPOKE.set({})
                pcm = await synthesize_pcm(text, target_sample_rate=8000)
                if pcm and tts._SARVAM_SPOKE.get().get("ok"):
                    tts.save_static_clip(key, pcm)
            if pcm:
                FILLER_AUDIO_CACHE[text] = list(chunk_pcm_audio(pcm, chunk_size=640))
        except Exception as e:
            print(f"[Fillers] Error pre-warming filler '{text}': {e}")

    await asyncio.gather(*[_warm_one(t) for t in ALL_FILLERS], return_exceptions=True)
    print(f"✨ Conversational fillers pre-warmed into memory: {len(FILLER_AUDIO_CACHE)} contextual fillers ready for 0ms playback.")

    # Each agent speaks fillers in its own voice: warm those too (in the background, so startup isn't held up)
    try:
        from app.db.session import sync_engine
        from sqlalchemy import text as _sql
        from app.services.ai.tts_engine import resolve_agent_voice
        with sync_engine.connect() as conn:
            voices = {r[0] for r in conn.execute(_sql("SELECT DISTINCT voice_id FROM agents WHERE is_active = true")).fetchall()}
        for v in voices:
            if resolve_agent_voice(v):
                _warm_voice_fillers_soon(v)
    except Exception as e:
        print(f"[Fillers] agent voice warmup skipped: {e}")

    # Intent matching uses sentence embeddings; build them now so the first call doesn't pay for it
    try:
        await asyncio.to_thread(_intent_vectors)
    except Exception as e:
        print(f"[Fillers] intent embeddings warmup skipped: {e}")

    # Browser test calls play fillers as MP3 in the development voice (Edge en-IN-NeerjaNeural); cache them too
    try:
        from app.api.v1.chat.demo_personas import warm_voice_cache
        await warm_voice_cache(ALL_FILLERS, "en-IN")
    except Exception as e:
        print(f"[Fillers] browser filler audio warmup skipped: {e}")


def should_use_filler(caller_text: str, session: Optional[Dict] = None) -> bool:
    """
    Decides if caller utterance warrants an immediate conversational filler.
    Rules:
    - Disabled when ENABLE_CONVERSATIONAL_FILLERS is False (direct sub-400ms streaming mode).
    - Never fires on short acknowledgments, greetings, or clipped follow-ups (< 3 words).
    - Never fires back-to-back on consecutive turns (at most once every 2 turns) to prevent robotic repetition.
    - Never fires on audible checks, identity questions, or farewells.
    - Only fires on substantive, meaningful questions/inquiries.
    """
    from app.config import settings
    if not getattr(settings, "ENABLE_CONVERSATIONAL_FILLERS", False):
        return False

    if not caller_text or not caller_text.strip():
        return False

    clean = caller_text.strip().lower()
    cleaned_words = re.sub(r'[^a-zA-Z0-9\s]', '', clean).strip()
    words = cleaned_words.split()

    # Rule out short utterances (< 3 words): short follow-ups ("aur fees?", "timing kya?") sound
    # punchy and natural when answered immediately without a filler prefix.
    if len(words) < 3:
        return False

    # Anti-repetition: Prevent using fillers on back-to-back consecutive turns
    if session:
        curr_turn = session.get("turn_index", 0)
        last_turn = session.get("last_filler_turn", -99)
        if curr_turn - last_turn < 2:
            return False

        # Suppress fillers while brochure collection/confirmation is active
        brochure_ctx = session.get("brochure_context")
        if brochure_ctx and brochure_ctx.get("active"):
            return False

    # Skip if utterance contains email or phone / brochure indicators
    if "@" in caller_text or any(k in clean for k in ["email", "mail id", "gmail", "whatsapp", "phone number"]):
        return False

    # Skip on explicit language switch requests
    from app.core.voice_agent import detect_language_switch_intent
    if detect_language_switch_intent(caller_text):
        return False

    # Skip on greetings & pleasantries ("how are you", "thank you", etc.)
    if cleaned_words in PLEASANTRIES_AND_GREETINGS or any(cleaned_words == p for p in PLEASANTRIES_AND_GREETINGS):
        return False

    # Skip on simple acknowledgments / confirmations ("ok", "got it", "yes", etc.)
    if cleaned_words in SIMPLE_ACKS:
        return False

    # Skip on colloquial "how are you" variants
    if any(q in cleaned_words for q in [
        "how are you", "how do you do", "how are u", "how r u", "how is it going", "whats up",
        "kaise ho", "kaise hain", "kya hal hai"
    ]):
        return False

    # Skip on unclear / audible / repeat checks so we never awkwardly acknowledge bad audio
    if any(phrase in cleaned_words for phrase in [
        "audible", "hear me", "can you hear", "you there", "aawaz aa rahi hai",
        "aawaz nahi", "kya bola", "repeat", "pardon", "sunai nahi", "samajh nahi"
    ]):
        return False

    # Skip on identity queries
    if any(phrase in cleaned_words for phrase in ["your name", "who are you", "who is this", "who am i", "kaun ho", "koun ho", "naam kya"]):
        return False

    # Skip on farewells or disconnect requests
    from app.core.intent_detector import is_farewell_utterance, detect_escalation_intent
    if is_farewell_utterance(clean):
        return False

    # Skip on explicit human escalation requests
    if detect_escalation_intent(clean):
        return False

    # Substantive caller inquiry warrants an immediate natural conversational filler
    return True


def get_conversational_filler(caller_text: str, session: Optional[Dict] = None,
                              voice_id: Optional[str] = None) -> Optional[Tuple[str, List[bytes]]]:
    """
    Phone calls: the intent-matched filler (see choose_filler) with its audio, ready to play at once, in the voice of
    the agent on this call. If that voice's filler isn't cached yet it is synthesised in the background and this turn
    goes without a filler, rather than speaking it in a different voice.
    """
    from app.services.ai.tts_engine import get_cached_pcm, resolve_agent_voice
    if resolve_agent_voice(voice_id) is None and not FILLER_AUDIO_CACHE:
        return None
    chosen = choose_filler(caller_text, session)
    if not chosen:
        return None
    if resolve_agent_voice(voice_id) is None:
        chunks = FILLER_AUDIO_CACHE.get(chosen, [])
    else:
        chunks = get_cached_pcm(chosen, 8000, voice_id) or []
        if not chunks:
            _warm_voice_fillers_soon(voice_id)
    return (chosen, chunks) if chunks else None


_WARMING_VOICES: set = set()


async def warm_fillers_for_voice(voice_id: str) -> None:
    """Synthesise every filler in one agent voice into the TTS cache (phone audio)."""
    from app.services.ai.tts_engine import stream_synthesize_pcm
    for text in ALL_FILLERS:
        try:
            async for _ in stream_synthesize_pcm(text, target_sample_rate=8000, voice_id=voice_id):
                pass
        except Exception as e:
            print(f"[Fillers] warm '{text}' in {voice_id} failed: {e}")


def _warm_voice_fillers_soon(voice_id: str) -> None:
    if voice_id in _WARMING_VOICES:
        return
    _WARMING_VOICES.add(voice_id)

    async def run():
        from app.services.ai.tts_engine import TTS_PATIENT
        TTS_PATIENT.set(True)  # this background task has its own context
        try:
            await warm_fillers_for_voice(voice_id)
        finally:
            _WARMING_VOICES.discard(voice_id)

    try:
        asyncio.get_running_loop().create_task(run())
    except RuntimeError:
        _WARMING_VOICES.discard(voice_id)


def strip_duplicate_filler(reply: str) -> str:
    """
    Strips leading duplicate filler words or introductory phrases from the beginning of the LLM response
    so the filler word and the LLM body flow smoothly without awkward stuttering or repetition.
    """
    # Only a stand-alone opener (followed by a comma, full stop, exclamation or dash) is removed, so a sentence like
    # "I understand the worry; ..." is left intact
    cleaned = re.sub(
        r'^(?:(?:sure|right|certainly|of course|absolutely|definitely|okay|ok|alright|yes|understood|got it|'
        r'i (?:completely )?understand|let me check|one moment|theek hai|samajh (?:mein )?aaya|ji(?:,?\s*(?:bilkul|zaroor))?|'
        r'haanji(?:,?\s*(?:bilkul|zaroor))?|haan\s*bilkul|zaroor)\s*[,.!\u2014-]+\s*)+',
        '',
        reply.strip(),
        flags=re.IGNORECASE
    ).strip()
    if cleaned and cleaned[0].islower():
        cleaned = cleaned[0].upper() + cleaned[1:]
    return cleaned if cleaned else reply

