"""
Enterprise TTS Pipeline for QwickCall
Primary: Cartesia Sonic when TTS_ENGINE=cartesia (one voice, every supported language)
Fallback: Microsoft Edge-TTS Neural Voice, then Sarvam AI / ElevenLabs
"""
import contextvars
import hashlib
import io
import os
import re
import struct
import base64
import asyncio
from typing import Optional, List, Dict, Tuple
import time
import json
import httpx
import edge_tts
import websockets
import av

from app.core.audio_utils import (
    pcm_rms, resample_pcm_16k_to_8k, OfficeAcousticsFilter, apply_office_acoustics
)
from collections import OrderedDict
from app.config import settings

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None
_AUDIO_CHUNK_CACHE: OrderedDict = OrderedDict()
MAX_TTS_CACHE_ENTRIES: int = 300

# Greetings, fillers and other fixed lines are kept on disk, so a restart doesn't buy the same audio from Sarvam again
# (~3,400 characters, about Rs 10, per restart). Only startup warm-up writes here: nothing a caller said or that names them.
STATIC_CLIP_DIR = os.getenv("TTS_STATIC_CLIP_DIR", os.path.join(os.path.dirname(__file__), "..", "..", "..", "data", "tts_static"))
# Set per warm-up line; becomes True only when Sarvam itself spoke it, so a stand-in voice is never kept.
_SARVAM_SPOKE: contextvars.ContextVar = contextvars.ContextVar("_SARVAM_SPOKE", default=None)


def _static_clip_path(key: str) -> str:
    sound = f"{key}|{getattr(settings, 'SARVAM_MODEL', '')}|{_sarvam_voice_params()}"
    return os.path.join(STATIC_CLIP_DIR, hashlib.sha256(sound.encode()).hexdigest() + ".pcm")


def load_static_clip(key: str) -> bytes:
    try:
        with open(_static_clip_path(key), "rb") as f:
            return f.read()
    except OSError:
        return b""


def save_static_clip(key: str, pcm: bytes):
    try:
        os.makedirs(STATIC_CLIP_DIR, exist_ok=True)
        path = _static_clip_path(key)
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "wb") as f:
            f.write(pcm)
        os.replace(tmp, path)
    except OSError as e:
        print(f"[TTSEngine] Could not keep a fixed line on disk: {e}")

def _get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(4.0, connect=1.5),
            limits=httpx.Limits(max_keepalive_connections=25, max_connections=50, keepalive_expiry=15.0)
        )
    return _HTTP_CLIENT


def _sarvam_voice_params() -> dict:
    """Delivery controls for Sarvam bulbul. v3 supports pace (0.5-2.0) and temperature (expressiveness, 0.01-1.0);
    pitch/loudness are v2-only. Without temperature the voice fell back to a flat default delivery."""
    params = {"pace": getattr(settings, "SARVAM_PACE", 1.1)}
    temperature = getattr(settings, "SARVAM_TEMPERATURE", None)
    if temperature is not None and "v3" in getattr(settings, "SARVAM_MODEL", "bulbul:v3"):
        params["temperature"] = temperature
    return params


def get_graceful_transfer_message(language: Optional[str] = None) -> str:
    """Returns a natural, reassuring message informing the caller that they are being transferred due to a connection issue."""
    lang = (language or "hi-IN").lower()
    if lang.startswith("en"):
        return "I'm so sorry, my line's acting up a little. Let me put you straight through to one of our counselors, just stay on the line."
    return "Sorry, mere side thoda connection issue aa raha hai. Main aapko abhi hamare counselor se connect kar rahi hoon, bas line par rahiye."


def get_inaudible_prompt_message(language: Optional[str] = None) -> str:
    """Returns a polite prompt asking the caller to repeat when audio is faint or inaudible."""
    lang = (language or "hi-IN").lower()
    if lang.startswith("en"):
        return "Hello? Sorry, your voice broke up a little there. Could you say that once more?"
    return "Hello? Sorry, aapki aawaz thodi cut ho gayi. Ek baar phir se bolenge?"


def get_still_unclear_message(language: Optional[str] = None) -> str:
    """Second unclear turn in a row (noise, several people talking): never guess; ask for a quieter place or a
    better time. A callback request ends up in the call summary as the team's next action."""
    lang = (language or "hi-IN").lower()
    if lang.startswith("en"):
        return ("It sounds like there's a lot of noise around you, and several voices, so I can't hear you clearly. "
                "Could you move to a quieter spot? Or just tell me a better time and we'll call you back then.")
    return ("Lagta hai aapke aas-paas kaafi noise hai aur kaafi log bol rahe hain, isliye aapki aawaz clear nahi aa rahi. "
            "Kya aap thodi shaant jagah par aa sakte hain? Ya bata dijiye kab free honge, hum aapko tab call kar lenge.")


def get_unclear_meaning_message(language: Optional[str] = None) -> str:
    """First time the words came through but made no sense (jumbled, cut off): ask once, don't interpret."""
    lang = (language or "hi-IN").lower()
    if lang.startswith("en"):
        return "Sorry, I didn't quite catch that. Could you say it once more?"
    return "Sorry, main theek se samajh nahi paayi. Ek baar phir se bolenge?"


def _tts_cache_key(clean_text: str, target_sample_rate: int, voice_id: Optional[str] = None) -> str:
    """RAM audio cache key: the text plus everything that changes how it sounds (engine, voice, acoustics)."""
    engine = getattr(settings, "TTS_ENGINE", "deepgram").lower()
    speaker = getattr(settings, "SARVAM_SPEAKER", "ritu") if engine == "sarvam" else getattr(settings, "DEEPGRAM_VOICE_MODEL", "aura-asteria-en")
    agent_voice = resolve_agent_voice(voice_id)
    if agent_voice:
        engine, speaker = agent_voice
    if cartesia_primary() and (not agent_voice or agent_voice[0] in ("edge", "cartesia")):
        engine, speaker = "cartesia", f"{_cartesia_voice_for(voice_id, _cartesia_language(clean_text, None))}" \
                                      f"_{getattr(settings, 'CARTESIA_EMOTION', '')}{getattr(settings, 'CARTESIA_SPEED', '')}"
    use_acoustics = getattr(settings, "ENABLE_OFFICE_ACOUSTICS", False)
    wet_mix = getattr(settings, "OFFICE_ACOUSTICS_WET", 0.0)
    use_headset = getattr(settings, "ENABLE_HEADSET_OFFICE_SOUND", False)
    amb_level = getattr(settings, "OFFICE_AMBIENCE_LEVEL", 0.0) if use_headset else 0.0
    eff_lang = "dg" if engine in ("deepgram", "deepgram-aura") else _detect_sarvam_language(clean_text)
    return f"{clean_text.lower().strip()}_{target_sample_rate}_{eff_lang}_{speaker}_{engine}_{use_acoustics}_{wet_mix}_{use_headset}_{amb_level}"


def get_cached_pcm(text: str, target_sample_rate: int = 8000, voice_id: Optional[str] = None) -> Optional[List[bytes]]:
    """The cached PCM chunks for this text in this voice, or None if it has not been synthesised yet."""
    clean_text = clean_text_for_speech(text)
    if not clean_text:
        return None
    chunks = _AUDIO_CHUNK_CACHE.get(_tts_cache_key(clean_text, target_sample_rate, voice_id))
    return list(chunks) if chunks else None


def is_tts_cached(text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None, voice_id: Optional[str] = None) -> bool:
    """Checks if audio for this exact text and settings is already cached in RAM (0ms latency, ₹0.00 cost)."""
    clean_text = clean_text_for_speech(text)
    if not clean_text:
        return False
    return _tts_cache_key(clean_text, target_sample_rate, voice_id) in _AUDIO_CHUNK_CACHE


async def warmup_tts():
    """Pre-warms persistent TLS connection to TTS and pre-caches common greetings and emergency fallbacks for 0ms, 0-cost playback."""
    token = TTS_PATIENT.set(True)  # only for this warmup: reset so later startup tasks don't inherit it
    try:
        await _warmup_tts()
    finally:
        TTS_PATIENT.reset(token)


async def _warmup_tts():
    try:
        await SARVAM_SOCKET_POOL.prewarm()
    except Exception as e:
        print(f"[TTSEngine] Sarvam socket pool prewarm warning: {e}")
    try:
        # Fixed lines spoken verbatim by the agent. Pulled from the functions that produce them so the
        # RAM cache always matches what is actually said (stale copies here meant cache misses).
        from app.services.voice_agent import agent as _agent
        cfg_ci = {"business_name": "Cloud Intellect", "business_rules": {"topic_en": "our Salesforce programs", "topic_hi": "Salesforce courses"}}
        common_greetings = [
            _agent.get_tenant_greeting("cloudintellect", cfg_ci),
            *_agent.LANGUAGE_CONFIRMATIONS.values(),
            _agent.get_tenant_audible_reply("cloudintellect", cfg_ci, "en-IN"),
            _agent.get_tenant_audible_reply("cloudintellect", cfg_ci, "hi-IN"),
            _agent.get_tenant_affirmative_reply("cloudintellect", cfg_ci, "en-IN"),
            _agent.get_tenant_affirmative_reply("cloudintellect", cfg_ci, "hi-IN"),
            _agent.get_tenant_farewell_reply("cloudintellect", cfg_ci, "en-IN"),
            _agent.get_tenant_farewell_reply("cloudintellect", cfg_ci, "hi-IN"),
            # Interactive Brochure Dispatch Flow (WhatsApp / Email)
            "Happy to send you the brochure! Would WhatsApp or email work better for you?",
            "Main brochure zaroor bhej deti hoon! WhatsApp par bhejun ya email par?",
            "Sure! Go ahead and say your email address after the beep, and I'll note it down.",
            "Ji bilkul! Beep ke baad apna email address bol dijiye, main note kar leti hoon.",
            "Sure! What's your WhatsApp number?",
            "Ji bilkul! Aapka WhatsApp number bata dijiye?",
            "No problem at all! Is there anything else you'd like to know?",
            "Koi baat nahi! Aur kuch jaanna ho toh bataiye.",
            # Emergency fail-safes
            get_graceful_transfer_message("en-IN"),
            get_graceful_transfer_message("hi-IN"),
            get_inaudible_prompt_message("en-IN"),
            get_inaudible_prompt_message("hi-IN"),
        ]

        # Dynamically query active agent greetings from DB
        agent_greetings: List[Tuple[str, str]] = []
        try:
            from app.db.session import sync_engine
            from sqlalchemy import text
            with sync_engine.connect() as conn:
                rows = conn.execute(text("SELECT greeting, voice_id FROM agents WHERE is_active = true")).fetchall()
                for r in rows:
                    if r[0] and r[0].strip():
                        if resolve_agent_voice(r[1]):
                            agent_greetings.append((r[0].strip(), r[1]))  # cached in that agent's own voice
                        elif r[0].strip() not in common_greetings:
                            common_greetings.append(r[0].strip())
                # Tenant-configured fast-path phrases (identity, farewell, fee deflection, ...)
                import json as _json
                cfg_rows = conn.execute(text("SELECT business_rules FROM tenant_config WHERE is_active = true")).fetchall()
                for (rules,) in cfg_rows:
                    rules = rules if isinstance(rules, dict) else (_json.loads(rules) if rules else {})
                    for phrase in (rules or {}).get("prewarm_phrases", []) or []:
                        if phrase and phrase.strip() and phrase.strip() not in common_greetings:
                            common_greetings.append(phrase.strip())
        except Exception as db_err:
            print(f"[TTSEngine] DB agent greetings warmup skip: {db_err}")

        for greeting in common_greetings:
            async for _ in stream_synthesize_pcm(greeting, target_sample_rate=8000):
                pass
        for greeting, voice in agent_greetings:
            async for _ in stream_synthesize_pcm(greeting, target_sample_rate=8000, voice_id=voice):
                pass
        print(f"[TTSEngine] Warmup complete: {len(_AUDIO_CHUNK_CACHE)} static greetings & fail-safe emergency prompts pre-cached in RAM (0 API cost on playback).")
    except Exception as e:
        print(f"[TTSEngine Warmup Exception] {e}")


async def keepalive_ping_tts():
    """Background heartbeat: keeps the pooled Sarvam TTS sockets warm and the REST TLS connection hot."""
    try:
        if getattr(settings, "SARVAM_API_KEY", None):
            await SARVAM_SOCKET_POOL.prewarm()
    except Exception:
        pass
    try:
        client = _get_http_client()
        if getattr(settings, "TTS_ENGINE", "edge-tts").lower() == "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
            headers = {"api-subscription-key": settings.SARVAM_API_KEY}
            await client.options("https://api.sarvam.ai/text-to-speech", headers=headers)
    except Exception:
        pass


def clean_text_for_speech(text: str) -> str:
    """Strip markdown formatting, asterisks, bullet points, brackets, and format emails for speech."""
    if not text:
        return ""
    text = re.sub(r'[*#`_~]', '', text)
    text = re.sub(r'\[([^\]]+)\]\([^\)]+\)', r'\1', text)  # Markdown links

    # 1. Expand raw email addresses (e.g. 'arpansharma917@gmail.com' -> 'arpansharma nine one seven at gmail dot com')
    if "@" in text:
        from app.services.messaging.brochure_service import format_email_for_speech
        email_regex = r'\b[a-zA-Z0-9_.+-]+@[a-zA-Z0-9-]+\.[a-zA-Z0-9-.]+\b'
        text = re.sub(email_regex, lambda m: format_email_for_speech(m.group(0)), text)

    # 2. Fix already-spoken emails with fused digits before 'at' (e.g. 'arpansharma917 at gmail dot com')
    # TTS engines like Deepgram Aura drop numeric suffixes when fused to letters in email handles.
    if " at " in text and " dot " in text:
        from app.services.messaging.brochure_service import format_email_for_speech
        spoken_email_regex = r'\b([a-zA-Z0-9_.-]+)\s+at\s+([a-zA-Z0-9.-]+)\s+dot\s+([a-zA-Z]+(?:\s+dot\s+[a-zA-Z]+)?)\b'
        def _fix_spoken_email(m):
            dom = m.group(3).replace(" dot ", ".")
            raw = f"{m.group(1)}@{m.group(2)}.{dom}"
            return format_email_for_speech(raw)
        text = re.sub(spoken_email_regex, _fix_spoken_email, text, flags=re.IGNORECASE)

    # 3. Conversational expansion of common symbols for natural speech
    text = re.sub(r'(\d+)%', r'\1 percent', text)
    text = re.sub(r'%', ' percent', text)
    text = re.sub(r'(\d+)\+', r'\1 plus', text)
    text = re.sub(r'\s*&\s*', ' and ', text)
    text = re.sub(r'[/\\|]', ' ', text)

    # 4. Spoken Year & Number Normalization (prevents letter-by-letter / digit-by-digit reading)
    # Expand 4-digit years (2012 -> twenty twelve, etc.)
    years_map = {
        '2012': 'twenty twelve',
        '2013': 'twenty thirteen',
        '2014': 'twenty fourteen',
        '2015': 'twenty fifteen',
        '2016': 'twenty sixteen',
        '2017': 'twenty seventeen',
        '2018': 'twenty eighteen',
        '2019': 'twenty nineteen',
        '2020': 'twenty twenty',
        '2021': 'twenty twenty-one',
        '2022': 'twenty twenty-two',
        '2023': 'twenty twenty-three',
        '2024': 'twenty twenty-four',
        '2025': 'twenty twenty-five',
        '2026': 'twenty twenty-six',
        '2027': 'twenty twenty-seven',
        '2028': 'twenty twenty-eight',
    }
    for yr, spoken in years_map.items():
        text = re.sub(rf'\b{yr}\b', spoken, text)

    # Expand ratings (5-star, 5 star, 5-STAR, 5* -> five star)
    num_words = {'1': 'one', '2': 'two', '3': 'three', '4': 'four', '5': 'five'}
    def _star_sub(m):
        n = m.group(1)
        word = num_words.get(n, n)
        return f'{word} star'
    text = re.sub(r'\b([1-5])\s*[-*]?\s*(?:star|STAR)\b', _star_sub, text)
    text = re.sub(r'\bSTAR\b', 'star', text)

    # Expand large metrics so TTS does not say 'one four zero zero' or 'five zero zero zero'
    text = re.sub(r'\b1400\b', 'fourteen hundred', text)
    text = re.sub(r'\b5000\b', 'five thousand', text)
    text = re.sub(r'\b300\b', 'three hundred', text)
    text = re.sub(r'\b150\b', 'one fifty', text)
    text = re.sub(r'\b20\s+plus\b', 'twenty plus', text)

    # Expand salary packages (32.5 LPA -> thirty-two point five LPA)
    text = re.sub(r'\b32\.5\s*LPA\b', 'thirty-two point five LPA', text, flags=re.IGNORECASE)
    text = re.sub(r'\b15\s*LPA\b', 'fifteen LPA', text, flags=re.IGNORECASE)
    text = re.sub(r'\b10\s*LPA\b', 'ten LPA', text, flags=re.IGNORECASE)
    text = re.sub(r'\b7\s*LPA\b', 'seven LPA', text, flags=re.IGNORECASE)
    text = re.sub(r'\b5\s*LPA\b', 'five LPA', text, flags=re.IGNORECASE)

    # Prevent common capitalized words from being spelled letter-by-letter
    caps_to_lower = [
        'STAR', 'STARS', 'COURSE', 'COURSES', 'BATCH', 'BATCHES', 'ONLINE', 'OFFLINE',
        'HYBRID', 'PLACEMENT', 'PLACEMENTS', 'GOOGLE', 'REVIEWS', 'RATING', 'RATINGS',
        'DEMO', 'FEES', 'ADMISSION', 'ADMISSIONS', 'CLASS', 'CLASSES', 'STUDENT', 'STUDENTS'
    ]
    for w in caps_to_lower:
        text = re.sub(rf'\b{w}\b', w.lower(), text)

    text = re.sub(r'\s+', ' ', text).strip()
    return text



def chunk_pcm_audio(pcm_data: bytes, chunk_size: int = 640) -> List[bytes]:
    """
    Splits 16-bit linear PCM byte stream into exact chunks that are multiples of 320 bytes.
    Standard: 640 bytes = 40ms of 8000Hz 16-bit mono PCM.
    Exotel requirement: Multiple of 320 bytes (between 3.2KB and 100KB for full burst, or 320-1280 for real-time pacing).
    """
    chunks = []
    chunk_size = max(320, (chunk_size // 320) * 320)
    for i in range(0, len(pcm_data), chunk_size):
        chunk = pcm_data[i:i + chunk_size]
        rem = len(chunk) % 320
        if rem != 0:
            chunk = chunk + (b'\x00' * (320 - rem))
        chunks.append(chunk)
    return chunks


def clean_pcm_audio(raw_pcm: bytes, fade_samples: int = 40) -> bytes:
    """
    1. Strips any RIFF/WAV headers if present (eliminates loud click/pop/buzz sound on phone).
    2. Applies a smooth 5ms micro-fade-in/out to prevent audio step discontinuity clicks.
    """
    if not raw_pcm:
        return b""
    
    # Strip WAV/RIFF header if present
    if raw_pcm.startswith(b"RIFF"):
        data_pos = raw_pcm.find(b"data")
        if data_pos != -1 and len(raw_pcm) > data_pos + 8:
            raw_pcm = raw_pcm[data_pos + 8:]
        elif len(raw_pcm) > 44:
            raw_pcm = raw_pcm[44:]

    # Micro fade-in/out to prevent speaker click on phone lines
    if len(raw_pcm) >= fade_samples * 4:
        num_samples = len(raw_pcm) // 2
        try:
            samples = list(struct.unpack(f"<{num_samples}h", raw_pcm[:num_samples*2]))
            for i in range(min(fade_samples, num_samples)):
                factor = i / float(fade_samples)
                samples[i] = int(samples[i] * factor)
                idx = num_samples - 1 - i
                samples[idx] = int(samples[idx] * factor)
            return struct.pack(f"<{num_samples}h", *samples)
        except Exception:
            pass

    return raw_pcm


def _detect_sarvam_language(text: str) -> str:
    """
    Bilingual language detector: returns 'hi-IN' for Hindi/Hinglish/Devanagari,
    otherwise 'en-IN' for English.
    """
    if not text:
        return getattr(settings, "SARVAM_LANGUAGE_CODE", "hi-IN")

    # 1. Native script: Devanagari is Hindi; Tamil, Telugu, Bengali etc. scripts are their own language
    from app.services.ai.languages import script_language
    native = script_language(text)
    if native:
        return native

    # 2. Explicit Hindi/English requests
    lower_text = text.lower().strip()
    if re.search(r'\b(?:hindi|hinglish|in hindi|bol.*hindi|baat.*hindi)\b', lower_text):
        return "hi-IN"
    if re.search(r'\b(?:english|in english|only english)\b', lower_text):
        return "en-IN"

    # 3. Romanized Hinglish vocabulary.
    # Words that are also common English ('me', 'par', 'hum', 'din', 'mere', 'bhi'...) are deliberately excluded:
    # a single one of them used to flip English callers ("tell me about the course") into Hinglish mid-call.
    tokens = re.findall(r'\b[a-zA-Z]+\b', lower_text)
    hits = sum(1 for t in tokens if t in _HINGLISH_MARKERS)
    strong = any(t in _STRONG_HINGLISH_MARKERS for t in tokens)
    if hits >= 2 or (strong and len(tokens) <= 4):
        return "hi-IN"

    return "en-IN"


# Unambiguous Hindi words: enough on their own in a short utterance ("haan ji", "kya fees?", "theek hai").
_STRONG_HINGLISH_MARKERS = {
    "namaste", "aap", "aapka", "aapko", "aapke", "aapki", "kya", "kyun", "kaise", "kaisa", "kaisi", "kitna", "kitni",
    "kitne", "haan", "haanji", "nahi", "nahin", "nhi", "theek", "thik", "accha", "achha", "acha", "bataiye", "batao",
    "batado", "mujhe", "hamare", "hamara", "hamari", "chahiye", "karna", "karenge", "hoon", "kuch", "bilkul", "zaroor",
    "shukriya", "dhanyawad", "matlab", "samajh", "samjha", "kahan", "kab", "kaun", "koun",
}
_HINGLISH_MARKERS = _STRONG_HINGLISH_MARKERS | {
    "hai", "hain", "karein", "madad", "yahan", "ji", "padhai", "sikhna", "karne", "hoga", "hogi", "hoge", "baat",
    "suno", "batati", "batate", "deti", "dete", "deta", "karti", "karta", "karte", "hu", "paise", "milega", "milegi",
    "bolo", "bolte", "achhi", "karo", "pata", "bahut", "mera", "meri", "humko", "apna", "apne", "apni", "raha",
    "rahi", "rahe", "mein", "wali", "wale", "wala", "sakte", "sakti", "sakta", "paaye", "paya", "aaya", "aayi",
    "aaye", "swagat", "kripya", "sampark", "khushi", "mahine", "mahina", "saal", "shuru", "khatam", "pehle", "baad",
    "aur", "se", "ko", "ke", "ki", "ka", "liye", "bheja", "bhej", "suniye", "dekhiye", "bhi", "toh", "abhi", "kar",
}


def is_indic_text(text: str) -> bool:
    """Returns True if text is in Hindi or Hinglish."""
    return _detect_sarvam_language(text) != "en-IN"


async def _stream_edge_tts_pcm(text: str, target_sample_rate: int = 8000, voice: Optional[str] = None):
    """
    True real-time streaming TTS generator for Microsoft Neural Voice.
    Yields 640-byte 16-bit linear PCM audio chunks the instant MP3 packets arrive,
    eliminating batch waiting latency. `voice` is the agent's chosen Edge voice; without one the configured default is used.
    """
    if voice:
        pass
    else:
        voice = _edge_voice_for(None, text)

    # Microsoft's free Edge service sometimes answers with no audio at all ("No audio was received"), in bursts.
    # While Edge is the live voice that means a silent caller, so retry: but only while nothing has been played,
    # otherwise the caller would hear the start of the sentence twice.
    for attempt in range(3):
        sent = False
        async for pcm in _stream_edge_tts_pcm_once(text, target_sample_rate, voice):
            sent = True
            yield pcm
        if sent:
            return
        if attempt < 2:
            await asyncio.sleep(0.25 * (attempt + 1))
    print(f"[TTSEngine] Edge-TTS gave no audio after 3 tries ({voice}): {text[:60]!r}")


async def _stream_edge_tts_pcm_once(text: str, target_sample_rate: int, voice: str):
    try:
        import av
        comm = edge_tts.Communicate(text, voice)
        codec = av.CodecContext.create('mp3', 'r')
        resampler = av.AudioResampler(format='s16', layout='mono', rate=target_sample_rate)
        
        buffer = bytearray()
        async for chunk in comm.stream():
            if chunk["type"] == "audio":
                packets = codec.parse(chunk["data"])
                for packet in packets:
                    frames = codec.decode(packet)
                    for frame in frames:
                        for res_frame in resampler.resample(frame):
                            raw_pcm = res_frame.to_ndarray().tobytes()
                            buffer.extend(raw_pcm)
                            while len(buffer) >= 640:
                                send_chunk = bytes(buffer[:640])
                                del buffer[:640]
                                yield send_chunk
        
        if buffer:
            remainder = len(buffer) % 320
            if remainder != 0:
                buffer.extend(b"\x00" * (320 - remainder))
            yield bytes(buffer)
            
    except Exception as e:
        print(f"[TTSEngine] Streaming Edge-TTS error: {e}")


async def _synthesize_edge_tts_pcm(text: str, target_sample_rate: int = 8000) -> bytes:
    """Collects streaming chunks into a single byte array for non-streaming endpoints."""
    chunks = []
    async for c in _stream_edge_tts_pcm(text, target_sample_rate=target_sample_rate):
        chunks.append(c)
    return b"".join(chunks)


async def _synthesize_sarvam_rest_pcm(clean_text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None,
                                      speaker: Optional[str] = None) -> bytes:
    """Fallback: HTTP REST synthesis via Sarvam AI."""
    if not getattr(settings, "SARVAM_API_KEY", None):
        return b""
    speaker = speaker or getattr(settings, "SARVAM_SPEAKER", "ritu")
    model = getattr(settings, "SARVAM_MODEL", "bulbul:v3")
    lang = language_code or _detect_sarvam_language(clean_text)
    url = "https://api.sarvam.ai/text-to-speech"
    headers = {
        "api-subscription-key": settings.SARVAM_API_KEY,
        "Content-Type": "application/json"
    }
    payload = {
        "inputs": [clean_text],
        "target_language_code": lang,
        "speaker": speaker,
        "speech_sample_rate": target_sample_rate,
        "model": model,
        **_sarvam_voice_params(),
    }
    for attempt in range(2):
        try:
            client = _get_http_client()
            res = await client.post(url, headers=headers, json=payload)
            if res.status_code == 200:
                data = res.json()
                audios = data.get("audios", [])
                if audios:
                    raw_audio = base64.b64decode(audios[0])
                    return clean_pcm_audio(raw_audio)
            else:
                print(f"[TTSEngine] Sarvam AI REST error ({res.status_code}): {res.text}")
                break
        except Exception as e:
            print(f"[TTSEngine] Sarvam AI REST error: {e}")
            break
    return b""


class _SarvamSocket:
    __slots__ = ("ws", "created", "last_used", "chars")

    def __init__(self, ws):
        self.ws = ws
        self.created = self.last_used = time.monotonic()
        self.chars = 0


class SarvamTTSSocketPool:
    """
    Pre-connected, pre-configured Sarvam TTS WebSockets, reused across sentences and turns.
    Opening a socket per sentence (the old behaviour) cost 140-260 ms of TLS + handshake before any audio;
    a warm socket starts returning audio ~150-250 ms sooner. Sockets are keyed by voice config, retired well
    before Sarvam's ~2,500 characters-per-session limit, and never reused after an interrupted utterance.
    """
    IDLE_PER_KEY = 2
    MAX_AGE_S = 240.0
    MAX_IDLE_S = 40.0
    MAX_CHARS = 1800

    def __init__(self):
        self._idle: Dict[tuple, List[_SarvamSocket]] = {}
        self._refilling: set = set()

    @staticmethod
    def _key(lang: str, speaker: Optional[str] = None) -> tuple:
        params = _sarvam_voice_params()
        return (lang, speaker or getattr(settings, "SARVAM_SPEAKER", "ritu"), getattr(settings, "SARVAM_MODEL", "bulbul:v3"),
                params.get("pace"), params.get("temperature"))

    def _fresh(self, sock: _SarvamSocket) -> bool:
        now = time.monotonic()
        try:
            is_open = sock.ws.state.name == "OPEN"
        except Exception:
            is_open = False
        return (is_open and now - sock.created < self.MAX_AGE_S and now - sock.last_used < self.MAX_IDLE_S
                and sock.chars < self.MAX_CHARS)

    async def _connect(self, lang: str, speaker: Optional[str] = None) -> _SarvamSocket:
        url = f"wss://api.sarvam.ai/text-to-speech/ws?model={getattr(settings, 'SARVAM_MODEL', 'bulbul:v3')}&send_completion_event=true"
        ws = await websockets.connect(
            url, additional_headers={"Api-Subscription-Key": settings.SARVAM_API_KEY},
            ping_interval=15, ping_timeout=10, close_timeout=2, open_timeout=4,
        )
        await ws.send(json.dumps({"type": "config", "data": {
            "language_code": lang, "speaker": speaker or getattr(settings, "SARVAM_SPEAKER", "ritu"), **_sarvam_voice_params(),
        }}))
        return _SarvamSocket(ws)

    async def acquire(self, lang: str, speaker: Optional[str] = None) -> Tuple[_SarvamSocket, bool]:
        """Returns (socket, was_warm)."""
        key = self._key(lang, speaker)
        idle = self._idle.setdefault(key, [])
        while idle:
            sock = idle.pop()
            if self._fresh(sock):
                self._schedule_refill(lang, speaker)
                return sock, True
            asyncio.ensure_future(self._close(sock))
        sock = await self._connect(lang, speaker)
        self._schedule_refill(lang, speaker)
        return sock, False

    def release(self, sock: _SarvamSocket, lang: str, reusable: bool, speaker: Optional[str] = None):
        sock.last_used = time.monotonic()
        idle = self._idle.setdefault(self._key(lang, speaker), [])
        if reusable and self._fresh(sock) and len(idle) < self.IDLE_PER_KEY:
            idle.append(sock)
        else:
            asyncio.ensure_future(self._close(sock))

    def _schedule_refill(self, lang: str, speaker: Optional[str] = None):
        key = self._key(lang, speaker)
        if key in self._refilling:
            return
        self._refilling.add(key)

        async def _refill():
            try:
                idle = self._idle.setdefault(key, [])
                idle[:] = [s for s in idle if self._fresh(s)]
                while len(idle) < self.IDLE_PER_KEY:
                    idle.append(await self._connect(lang, speaker))
            except Exception as e:  # noqa: BLE001
                print(f"[TTSEngine] Sarvam socket pool refill failed ({lang}): {e}")
            finally:
                self._refilling.discard(key)

        try:
            asyncio.get_running_loop().create_task(_refill())
        except RuntimeError:
            self._refilling.discard(key)

    async def prewarm(self, langs=("en-IN", "hi-IN")):
        # Only keep Sarvam sockets open when Sarvam is the configured voice. In development (TTS_ENGINE=edge-tts) the
        # constant handshakes wasted time and, with no Sarvam credit, timed out every few seconds.
        if not getattr(settings, "SARVAM_API_KEY", None) or getattr(settings, "TTS_ENGINE", "edge-tts").lower() != "sarvam":
            return
        for lang in langs:
            self._schedule_refill(lang)

    async def close_all(self):
        socks = [sk for idle in self._idle.values() for sk in idle]
        self._idle.clear()
        await asyncio.gather(*(self._close(sk) for sk in socks), return_exceptions=True)

    @staticmethod
    async def _close(sock: _SarvamSocket):
        try:
            await sock.ws.close()
        except Exception:
            pass


SARVAM_SOCKET_POOL = SarvamTTSSocketPool()


async def _stream_sarvam_ws_pcm(clean_text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None,
                                speaker: Optional[str] = None):
    """
    Streaming TTS over a pooled Sarvam WebSocket. Yields 640-byte 16-bit PCM chunks as MP3 frames arrive.
    Falls back to REST only if nothing was spoken yet (falling back mid-sentence used to replay the start).
    """
    if not getattr(settings, "SARVAM_API_KEY", None):
        return

    lang = language_code or _detect_sarvam_language(clean_text)
    emitted_any = False
    for attempt in range(2):
        sock = None
        completed = False
        try:
            sock, was_warm = await SARVAM_SOCKET_POOL.acquire(lang, speaker)
            ws = sock.ws
            await ws.send(json.dumps({"type": "text", "data": {"text": clean_text}}))
            await ws.send(json.dumps({"type": "flush"}))
            sock.chars += len(clean_text)

            codec = av.CodecContext.create('mp3', 'r')
            resampler = av.AudioResampler(format='s16', layout='mono', rate=target_sample_rate)
            buffer = bytearray()
            while True:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=7.0)
                except asyncio.TimeoutError:
                    print(f"[TTSEngine] Sarvam WS recv timed out (7.0s) for text '{clean_text[:30]}...'")
                    break
                data = json.loads(msg)
                mtype = data.get("type")
                if mtype == "audio":
                    raw_b64 = data.get("data", {}).get("audio", "")
                    if not raw_b64:
                        continue
                    for packet in codec.parse(base64.b64decode(raw_b64)):
                        for frame in codec.decode(packet):
                            for res_frame in resampler.resample(frame):
                                buffer.extend(res_frame.to_ndarray().tobytes())
                                while len(buffer) >= 640:
                                    send_chunk = bytes(buffer[:640])
                                    del buffer[:640]
                                    emitted_any = True
                                    yield send_chunk
                elif mtype == "event" and data.get("data", {}).get("event_type") == "final":
                    completed = True
                    break
                elif mtype == "error":
                    print(f"[TTSEngine] Sarvam WS error message: {data}")
                    break

            if buffer:
                remainder = len(buffer) % 320
                if remainder:
                    buffer.extend(b"\x00" * (320 - remainder))
                emitted_any = True
                yield bytes(buffer)
        except Exception as e:  # noqa: BLE001
            print(f"[TTSEngine] Sarvam WS streaming exception (attempt {attempt + 1}): {e}")
        finally:
            # Only a socket that finished its utterance cleanly goes back to the pool: one abandoned mid-sentence
            # (barge-in, error) would deliver the rest of the old audio to the next sentence.
            if sock is not None:
                SARVAM_SOCKET_POOL.release(sock, lang, reusable=completed, speaker=speaker)
        if emitted_any or completed:
            if completed and emitted_any and _SARVAM_SPOKE.get() is not None:
                _SARVAM_SPOKE.get()["ok"] = True
            return
        # A pooled socket can be silently dead (server-side idle close): retry once on a fresh one.

    print(f"[TTSEngine] Sarvam WS produced no audio for '{clean_text[:30]}...', falling back to REST")
    rest_pcm = await _synthesize_sarvam_rest_pcm(clean_text, target_sample_rate=target_sample_rate, language_code=lang, speaker=speaker)
    if rest_pcm:
        for chunk in chunk_pcm_audio(rest_pcm, chunk_size=640):
            yield chunk


def _postprocess_pcm(pcm: bytes, target_sample_rate: int = 8000) -> bytes:
    """Applies headset mic frequency response, desk early reflections, and background counseling floor chatter."""
    if not pcm:
        return b""
    if getattr(settings, "ENABLE_OFFICE_ACOUSTICS", False):
        wet = getattr(settings, "OFFICE_ACOUSTICS_WET", 0.0)
        use_headset = getattr(settings, "ENABLE_HEADSET_OFFICE_SOUND", False)
        amb_level = getattr(settings, "OFFICE_AMBIENCE_LEVEL", 0.0) if use_headset else 0.0
        pcm = apply_office_acoustics(
            pcm,
            sample_rate=target_sample_rate,
            wet_mix=wet,
            ambience_level=amb_level,
            headset_eq=use_headset
        )
    return pcm


async def synthesize_pcm(text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None) -> bytes:
    """
    Synthesizes speech into 16-bit Linear PCM (mono, little-endian) at target_sample_rate (default 8000Hz for Exotel/SIP).
    Controlled by settings.TTS_ENGINE:
    1. 'edge-tts' -> Microsoft Neural Voice (en-IN-NeerjaNeural) [Default for dev & production]
    2. 'sarvam'   -> Sarvam AI (ritu, bulbul:v3 via WebSocket streaming or REST)
    """
    clean_text = clean_text_for_speech(text)
    if not clean_text:
        return b""

    engine = getattr(settings, "TTS_ENGINE", "edge-tts").lower()
    is_hindi = is_indic_text(clean_text) or (language_code and language_code.startswith("hi"))

    # 0. Cartesia (Edge takes over inside if it fails)
    if cartesia_primary():
        pcm = b"".join([c async for c in _cartesia_chunks(clean_text, None, target_sample_rate, language_code)])
        if pcm:
            return _postprocess_pcm(pcm, target_sample_rate)

    # 1. Primary when edge-tts or production: Microsoft Neural Voice (en-IN-NeerjaNeural)
    # (with Sarvam configured it goes first in production too, else fillers had a different voice from the answers)
    if engine in ("edge-tts", "edgetts", "edge_tts", "microsoft") or (getattr(settings, "IS_PRODUCTION", False) and engine != "sarvam"):
        pcm = await _synthesize_edge_tts_pcm(clean_text, target_sample_rate=target_sample_rate)
        if pcm:
            return _postprocess_pcm(pcm, target_sample_rate)

    # 2. Primary when sarvam (non-prod) OR Indic text fallback
    if engine == "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
        eff_lang = "hi-IN" if is_hindi else (language_code or _detect_sarvam_language(clean_text))
        chunks = []
        async for c in _stream_sarvam_ws_pcm(clean_text, target_sample_rate=target_sample_rate, language_code=eff_lang):
            chunks.append(c)
        if chunks:
            return _postprocess_pcm(b"".join(chunks), target_sample_rate)
        # Fallback to REST
        rest_pcm = await _synthesize_sarvam_rest_pcm(clean_text, target_sample_rate=target_sample_rate, language_code=eff_lang)
        if rest_pcm:
            return _postprocess_pcm(rest_pcm, target_sample_rate)

    # 5. Fallback: ElevenLabs TTS if configured
    if settings.ELEVENLABS_API_KEY and settings.ELEVENLABS_API_KEY != "your_elevenlabs_api_key_here":
        try:
            client = _get_http_client()
            voice_id = settings.ELEVENLABS_VOICE_ID or "21m00Tcm4TlvDq8ikWAM"
            url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}?output_format=pcm_16000"
            headers = {
                "xi-api-key": settings.ELEVENLABS_API_KEY,
                "Content-Type": "application/json"
            }
            payload = {
                "text": clean_text,
                "model_id": getattr(settings, "ELEVENLABS_MODEL_ID", "eleven_turbo_v2_5"),
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.75}
            }
            res = await client.post(url, headers=headers, json=payload)
            if res.status_code == 200 and len(res.content) > 0:
                pcm_16k = res.content
                if target_sample_rate != 16000:
                    return _postprocess_pcm(resample_pcm_16k_to_8k(pcm_16k), target_sample_rate)
                return _postprocess_pcm(pcm_16k, target_sample_rate)
        except Exception as e:
            print(f"[TTSEngine] ElevenLabs TTS error: {e}")

    # 6. Fail-safe fallback: Edge-TTS
    pcm = await _synthesize_edge_tts_pcm(clean_text, target_sample_rate=target_sample_rate)
    if pcm:
        return _postprocess_pcm(pcm, target_sample_rate)

    return b""


# TTS engines pad every utterance with 120-240 ms of leading silence (and some trailing). On a phone call that is
# pure added latency before each reply, and between sentences it stacked with the player's own pause into
# ~350 ms dead gaps. Keep a short lead-in so the first consonant isn't clipped.
SILENCE_RMS = 120
KEEP_LEAD_MS = 40
KEEP_TAIL_MS = 80


async def _trim_tts_silence(chunks, chunk_bytes: int = 640):
    from app.core.audio_utils import pcm_rms as _rms
    keep_lead = max(1, (KEEP_LEAD_MS * 16) // chunk_bytes)
    keep_tail = max(1, (KEEP_TAIL_MS * 16) // chunk_bytes)
    lead: List[bytes] = []
    started = False
    held: List[bytes] = []  # trailing-silence candidates, released if more speech follows
    async for ch in chunks:
        quiet = _rms(ch, 2) < SILENCE_RMS
        if not started:
            if quiet:
                lead.append(ch)
                lead = lead[-keep_lead:]
                continue
            started = True
            for c in lead:
                yield c
        if quiet:
            held.append(ch)
            continue
        for c in held:
            yield c
        held = []
        yield ch
    for c in held[:keep_tail]:
        yield c


# ---------------------------------------------------------------------------------------------------------------
# Per-agent voice. The voice saved on an agent decides the engine for its calls: Edge voices end in "Neural",
# Sarvam voices start with "bulbul:", Deepgram Aura voices with "aura-", anything else is an ElevenLabs voice id.
# Agents without a voice ("default") keep the platform-wide TTS_ENGINE behaviour.
# ---------------------------------------------------------------------------------------------------------------
_SARVAM_MALE = {"aditya", "ashutosh", "rahul", "rohan", "amit", "dev", "ratan", "varun", "manan", "sumit", "kabir", "aayan",
                "shubh", "advait", "anand", "tarun", "sunny", "mani", "gokul", "vijay", "mohit", "rehan", "soham",
                "aarav", "abhilash", "karun", "hitesh"}
_MALE_VOICES = {"en-IN-PrabhatNeural", "hi-IN-MadhurNeural", "en-US-AndrewNeural", "en-US-GuyNeural", "en-US-BrianNeural",
                *{f"bulbul:{n}" for n in _SARVAM_MALE}, "aura-orion-en", "aura-arcas-en",
                "aura-perseus-en", "aura-angus-en", "aura-orpheus-en", "aura-helios-en", "aura-zeus-en",
                "pNInz6obpgDQGcFmaJgB", "ErXwobaYiN019PkySvjV", "TxGEqnHWrfWFTfGW9XjX", "VR6AewLTigWG4xSOukaG"}
# When an engine is failing (no key, no credit, outage) it is skipped for a while, so every sentence of a call does not
# wait on it again; its sentences are spoken by Edge in a voice of the same gender instead.
_ENGINE_DOWN_UNTIL: Dict[str, float] = {}
_ENGINE_DOWN_S = 120.0


def resolve_agent_voice(voice_id: Optional[str]) -> Optional[Tuple[str, str]]:
    """(engine, voice) for an agent's saved voice id, or None for 'use the platform default'."""
    v = (voice_id or "").strip()
    if not v or v.lower() == "default":
        return None
    if v.endswith("Neural"):
        return ("edge", v)
    if v.startswith("bulbul:"):
        return ("sarvam", v.split(":", 1)[1])
    if v.startswith("aura"):
        return ("deepgram", v)
    if v.startswith("cartesia:"):
        return ("cartesia", v.split(":", 1)[1])
    return ("elevenlabs", v)


def _edge_voice_for(voice_id: Optional[str], text: str) -> str:
    """The Edge voice to speak `text` for this agent: its own Edge voice, or the same-gender Indian voice. Hindi written
    in Devanagari goes to the Hindi voice of the same gender, since English voices can't read it."""
    male = (voice_id or "") in _MALE_VOICES
    from app.services.ai.languages import script_language, LANGUAGES
    native = script_language(text)
    if native and native != "hi-IN":
        return LANGUAGES[native]["edge"][1 if male else 0]
    devanagari = native == "hi-IN"
    if voice_id and voice_id.endswith("Neural"):
        if devanagari and not voice_id.startswith("hi-"):
            return "hi-IN-MadhurNeural" if male else "hi-IN-SwaraNeural"
        return voice_id
    if devanagari:
        return "hi-IN-MadhurNeural" if male else getattr(settings, "EDGE_TTS_VOICE_HI", "hi-IN-SwaraNeural")
    return "en-IN-PrabhatNeural" if male else getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural")


def _engine_available(engine: str) -> bool:
    if engine == "edge":
        return True
    key = {"sarvam": "SARVAM_API_KEY", "deepgram": "DEEPGRAM_API_KEY", "elevenlabs": "ELEVENLABS_API_KEY",
           "cartesia": "CARTESIA_API_KEY"}.get(engine)
    if not key or not getattr(settings, key, None):
        return False
    return _ENGINE_DOWN_UNTIL.get(engine, 0.0) <= time.monotonic()


def _mark_engine_down(engine: str, seconds: float = _ENGINE_DOWN_S):
    if engine != "edge":
        _ENGINE_DOWN_UNTIL[engine] = time.monotonic() + seconds
        print(f"[TTSEngine] {engine} produced no audio; using Edge for the next {seconds:.0f}s")


async def _stream_deepgram_pcm(text: str, model: str, target_sample_rate: int = 8000):
    """Deepgram Aura streaming TTS, raw 16-bit PCM at the call's sample rate, in 640-byte chunks."""
    url = f"https://api.deepgram.com/v1/speak?model={model}&encoding=linear16&sample_rate={target_sample_rate}&container=none"
    headers = {"Authorization": f"Token {settings.DEEPGRAM_API_KEY}", "Content-Type": "application/json"}
    client = _get_http_client()
    try:
        async with client.stream("POST", url, headers=headers, json={"text": text}, timeout=12.0) as response:
            if response.status_code != 200:
                body = await response.aread()
                print(f"[TTSEngine] Deepgram Aura error ({response.status_code}): {body.decode('utf-8', errors='ignore')[:200]}")
                return
            buffer = bytearray()
            async for chunk in response.aiter_bytes():
                buffer.extend(chunk)
                while len(buffer) >= 640:
                    out = bytes(buffer[:640])
                    del buffer[:640]
                    yield out
            if buffer:
                yield bytes(buffer) + b"\x00" * ((640 - len(buffer) % 640) % 640)
    except Exception as e:
        print(f"[TTSEngine] Deepgram Aura exception: {e}")


async def _stream_elevenlabs_pcm(text: str, voice: str, target_sample_rate: int = 8000):
    fmt = "pcm_8000" if target_sample_rate == 8000 else ("pcm_16000" if target_sample_rate == 16000 else "pcm_24000")
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice}/stream?output_format={fmt}"
    headers = {"xi-api-key": settings.ELEVENLABS_API_KEY, "Content-Type": "application/json"}
    payload = {"text": text, "model_id": getattr(settings, "ELEVENLABS_MODEL_ID", "eleven_turbo_v2_5"),
               "voice_settings": {"stability": 0.5, "similarity_boost": 0.75}}
    client = _get_http_client()
    try:
        async with client.stream("POST", url, headers=headers, json=payload, timeout=12.0) as response:
            if response.status_code != 200:
                body = await response.aread()
                print(f"[TTSEngine] ElevenLabs error ({response.status_code}): {body.decode('utf-8', errors='ignore')[:200]}")
                return
            buffer = bytearray()
            async for chunk in response.aiter_bytes():
                buffer.extend(chunk)
                while len(buffer) >= 640:
                    out = bytes(buffer[:640])
                    del buffer[:640]
                    yield out
            if buffer:
                yield bytes(buffer) + b"\x00" * ((640 - len(buffer) % 640) % 640)
    except Exception as e:
        print(f"[TTSEngine] ElevenLabs exception: {e}")


CARTESIA_API = "https://api.cartesia.ai"
# The Cartesia plan caps simultaneous requests (2 on the current plan); more get a 429. Requests queue for a slot,
# and a sentence that can't get one quickly is spoken by Edge rather than leaving the caller in silence.
_CARTESIA_SLOTS: Optional[asyncio.Semaphore] = None
_CARTESIA_SLOT_WAIT_S = 0.6
# Startup pre-recording (greetings, fillers) waits its turn instead: those clips are cached and replayed in calls,
# so an Edge stand-in there would put a second voice into every call.
import contextvars
TTS_PATIENT = contextvars.ContextVar("tts_patient", default=False)


def _cartesia_slots() -> asyncio.Semaphore:
    global _CARTESIA_SLOTS
    if _CARTESIA_SLOTS is None:
        _CARTESIA_SLOTS = asyncio.Semaphore(max(1, int(getattr(settings, "CARTESIA_MAX_CONCURRENT", 2))))
    return _CARTESIA_SLOTS


def cartesia_primary() -> bool:
    """Cartesia is the platform voice: TTS_ENGINE=cartesia with a key set."""
    return getattr(settings, "TTS_ENGINE", "").lower() == "cartesia" and bool(getattr(settings, "CARTESIA_API_KEY", ""))


def _cartesia_voice_for(voice_id: Optional[str], language: str = "hi") -> str:
    """The Cartesia voice for an agent in one language: its own Cartesia voice, else that language's counselor voice
    of the same gender as its saved (Edge/Sarvam/...) voice, so switching engines never changes female to male.
    CARTESIA_VOICE_ID / _MALE in .env override the English/Hindi counselor."""
    rv = resolve_agent_voice(voice_id)
    if rv and rv[0] == "cartesia":
        return rv[1]
    from app.services.ai.languages import LANGUAGES
    male = (voice_id or "") in _MALE_VOICES
    if language in ("en", "hi"):
        override = getattr(settings, "CARTESIA_VOICE_ID_MALE" if male else "CARTESIA_VOICE_ID", "")
        if override:
            return override
    info = next((v for v in LANGUAGES.values() if v["cartesia"] == language), LANGUAGES["hi-IN"])
    return info["cartesia_voices"][1 if male else 0]


def _cartesia_generation() -> Dict:
    """Delivery: a little slower than default, with a warm, settled emotion, like a counselor on the phone."""
    cfg: Dict = {"speed": float(getattr(settings, "CARTESIA_SPEED", 0.95))}
    emotion = getattr(settings, "CARTESIA_EMOTION", "content")
    if emotion:
        cfg["emotion"] = emotion
    return cfg


def _cartesia_language(clean_text: str, language_code: Optional[str]) -> str:
    """Cartesia language for one sentence: its script decides (Tamil text is spoken as Tamil). Latin text is
    Hindi when it is Hinglish or the call is in Hindi, otherwise English."""
    from app.services.ai.languages import LANGUAGES, language_of_text, normalize
    native = language_of_text(clean_text, language_code)
    if native:
        return LANGUAGES[native]["cartesia"]
    lang = normalize(language_code)
    if lang and LANGUAGES[lang].get("script") is None and lang not in ("en-IN", "hi-IN", "mr-IN"):
        return LANGUAGES[lang]["cartesia"]  # Spanish, French, German are written in Latin letters
    if _detect_sarvam_language(clean_text) == "hi-IN" or (lang == "hi-IN" and is_indic_text(clean_text)):
        return "hi"
    return "en"


async def _stream_cartesia_pcm(text: str, voice: str, language: str, target_sample_rate: int = 8000,
                               status: Optional[Dict] = None):
    """Cartesia Sonic streaming TTS: raw 16-bit PCM at the call's sample rate, in 640-byte chunks.
    `status["code"]` gets the HTTP status (0 on a network error)."""
    headers = {"X-API-Key": settings.CARTESIA_API_KEY, "Cartesia-Version": getattr(settings, "CARTESIA_VERSION", "2025-04-16"),
               "Content-Type": "application/json"}
    payload = {
        "model_id": getattr(settings, "CARTESIA_MODEL", "sonic-3"),
        "transcript": text,
        "voice": {"mode": "id", "id": voice},
        "language": language,
        "generation_config": _cartesia_generation(),
        "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": target_sample_rate},
    }
    client = _get_http_client()
    try:
        async with client.stream("POST", f"{CARTESIA_API}/tts/bytes", headers=headers, json=payload, timeout=12.0) as response:
            if status is not None:
                status["code"] = response.status_code
            if response.status_code != 200:
                body = await response.aread()
                print(f"[TTSEngine] Cartesia error ({response.status_code}): {body.decode('utf-8', errors='ignore')[:200]}")
                return
            buffer = bytearray()
            async for chunk in response.aiter_bytes():
                buffer.extend(chunk)
                while len(buffer) >= 640:
                    out = bytes(buffer[:640])
                    del buffer[:640]
                    yield out
            if buffer:
                yield bytes(buffer) + b"\x00" * ((640 - len(buffer) % 640) % 640)
    except Exception as e:
        if status is not None:
            status.setdefault("code", 0)
        print(f"[TTSEngine] Cartesia exception: {e}")


async def generate_cartesia_mp3(text: str, voice_id: Optional[str] = None, language_code: Optional[str] = None) -> Optional[bytes]:
    """Whole-sentence MP3 from Cartesia, for browser previews."""
    clean_text = clean_text_for_speech(text)
    if not clean_text or not _engine_available("cartesia"):
        return None
    headers = {"X-API-Key": settings.CARTESIA_API_KEY, "Cartesia-Version": getattr(settings, "CARTESIA_VERSION", "2025-04-16"),
               "Content-Type": "application/json"}
    payload = {
        "model_id": getattr(settings, "CARTESIA_MODEL", "sonic-3"),
        "transcript": clean_text,
        "voice": {"mode": "id", "id": _cartesia_voice_for(voice_id, _cartesia_language(clean_text, language_code))},
        "language": _cartesia_language(clean_text, language_code),
        "generation_config": _cartesia_generation(),
        "output_format": {"container": "mp3", "sample_rate": 44100, "bit_rate": 128000},
    }
    try:
        async with _cartesia_slots():
            res = await _get_http_client().post(f"{CARTESIA_API}/tts/bytes", headers=headers, json=payload, timeout=15.0)
        if res.status_code == 200 and res.content:
            return res.content
        print(f"[TTSEngine] Cartesia preview error ({res.status_code}): {res.text[:200]}")
        if res.status_code in (401, 402, 403):
            _mark_engine_down("cartesia", 1800.0)
    except Exception as e:
        print(f"[TTSEngine] Cartesia preview exception: {e}")
    return None


async def _cartesia_chunks(clean_text: str, voice_id: Optional[str], target_sample_rate: int, language_code: Optional[str],
                           state: Optional[Dict] = None):
    """Cartesia first. If it is busy (all slots in use, or a 429) Edge speaks this one sentence; if it is failing
    (bad key, no credit, outage) it is skipped for a while. `state["fallback"]` is set when Edge spoke."""
    if _engine_available("cartesia"):
        slots = _cartesia_slots()
        try:
            await asyncio.wait_for(slots.acquire(), timeout=60.0 if TTS_PATIENT.get() else _CARTESIA_SLOT_WAIT_S)
            got_slot = True
        except asyncio.TimeoutError:
            got_slot = False
            print("[TTSEngine] Cartesia busy (all slots in use); Edge speaks this sentence")
        if got_slot:
            status: Dict = {}
            emitted = False
            try:
                c_lang = _cartesia_language(clean_text, language_code)
                async for chunk in _stream_cartesia_pcm(clean_text, _cartesia_voice_for(voice_id, c_lang), c_lang,
                                                        target_sample_rate, status=status):
                    emitted = True
                    yield chunk
            finally:
                slots.release()
            if emitted:
                return
            if status.get("code") in (401, 402, 403):
                _mark_engine_down("cartesia", 1800.0)  # bad key or out of credits: won't fix itself in minutes
            elif status.get("code") != 429:
                _mark_engine_down("cartesia")
    if state is not None:
        state["fallback"] = True
    async for chunk in _stream_edge_tts_pcm(clean_text, target_sample_rate=target_sample_rate,
                                            voice=_edge_voice_for(voice_id, clean_text)):
        yield chunk


async def _agent_voice_chunks(clean_text: str, voice_id: str, target_sample_rate: int, language_code: Optional[str]):
    """Speak with the agent's own engine and voice; if that engine yields nothing, Edge finishes the sentence."""
    engine, voice = resolve_agent_voice(voice_id)
    if engine != "edge" and _engine_available(engine):
        if engine == "sarvam":
            src = _stream_sarvam_ws_pcm(clean_text, target_sample_rate=target_sample_rate,
                                        language_code=language_code or _detect_sarvam_language(clean_text), speaker=voice)
        elif engine == "deepgram":
            src = _stream_deepgram_pcm(clean_text, voice, target_sample_rate)
        else:
            src = _stream_elevenlabs_pcm(clean_text, voice, target_sample_rate)
        emitted = False
        async for chunk in src:
            emitted = True
            yield chunk
        if emitted:
            return
        _mark_engine_down(engine)
    async for chunk in _stream_edge_tts_pcm(clean_text, target_sample_rate=target_sample_rate,
                                            voice=_edge_voice_for(voice_id, clean_text)):
        yield chunk


async def stream_synthesize_pcm(text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None,
                                voice_id: Optional[str] = None):
    """
    Real-time streaming TTS generator with RAM audio caching & live office room acoustic modeling.
    Yields 16-bit linear PCM audio chunks (multiples of 640 bytes).
    Applies subtle admissions office desk presence and early reflections to transform cold synthetic TTS into a natural office call.
    Controlled by settings.TTS_ENGINE ('edge-tts', 'sarvam', 'deepgram').
    Accepts language_code to lock synthesis to caller's chosen session language.
    Pre-caches greetings and short responses (<220 chars) to eliminate API costs on repeated dialogue.
    """
    clean_text = clean_text_for_speech(text)
    if not clean_text:
        return

    agent_voice = resolve_agent_voice(voice_id)
    engine = getattr(settings, "TTS_ENGINE", "deepgram").lower()  # platform default, used when the agent has no voice
    use_acoustics = getattr(settings, "ENABLE_OFFICE_ACOUSTICS", False)
    wet_mix = getattr(settings, "OFFICE_ACOUSTICS_WET", 0.0)
    use_headset = getattr(settings, "ENABLE_HEADSET_OFFICE_SOUND", False)
    amb_level = getattr(settings, "OFFICE_AMBIENCE_LEVEL", 0.0) if use_headset else 0.0
    # The cache is per voice, so one agent's audio is never replayed in another agent's call
    cache_key = _tts_cache_key(clean_text, target_sample_rate, voice_id)

    # 0. Check in-memory audio chunk cache (0ms latency, 0 API cost)
    if cache_key in _AUDIO_CHUNK_CACHE:
        cached_chunks = list(_AUDIO_CHUNK_CACHE.get(cache_key) or [])
        try:
            _AUDIO_CHUNK_CACHE.move_to_end(cache_key)
        except Exception:
            pass
        for chunk in cached_chunks:
            yield chunk
        return

    warming = TTS_PATIENT.get()
    if warming:
        saved = load_static_clip(cache_key)
        if saved:
            chunks = [saved[i:i + 640] for i in range(0, len(saved), 640)]
            _AUDIO_CHUNK_CACHE[cache_key] = chunks
            for chunk in chunks:
                yield chunk
            return
        _SARVAM_SPOKE.set({})

    can_cache = len(clean_text) <= 220 or warming
    collected_chunks: List[bytes] = []
    flt = OfficeAcousticsFilter(
        sample_rate=target_sample_rate,
        wet_mix=wet_mix,
        ambience_level=amb_level,
        headset_eq=use_headset
    ) if use_acoustics else None

    is_hindi = is_indic_text(clean_text) or (language_code and language_code.startswith("hi"))

    tts_state: Dict = {}

    async def _raw_chunk_generator():
        # Cartesia is the platform voice: it also speaks for agents that saved an Edge voice (same gender)
        if cartesia_primary() and (not agent_voice or agent_voice[0] in ("edge", "cartesia")):
            async for chunk in _cartesia_chunks(clean_text, voice_id, target_sample_rate, language_code, state=tts_state):
                yield chunk
            return
        if agent_voice:
            async for chunk in _agent_voice_chunks(clean_text, voice_id, target_sample_rate, language_code):
                yield chunk
            return
        # 1. Primary when elevenlabs: ElevenLabs Streaming Low-Latency PCM
        if engine == "elevenlabs" and settings.ELEVENLABS_API_KEY:
            eleven_emitted = False
            eleven_voice = getattr(settings, "ELEVENLABS_VOICE_ID", "Xb7hH8MSUJpSbSDYk0k2")
            model_id = getattr(settings, "ELEVENLABS_MODEL_ID", "eleven_turbo_v2_5")
            fmt = "pcm_8000" if target_sample_rate == 8000 else "pcm_16000"
            url = f"https://api.elevenlabs.io/v1/text-to-speech/{eleven_voice}/stream?output_format={fmt}"
            headers = {
                "xi-api-key": settings.ELEVENLABS_API_KEY,
                "Content-Type": "application/json"
            }
            payload = {
                "text": clean_text,
                "model_id": model_id,
                "voice_settings": {"stability": 0.5, "similarity_boost": 0.75}
            }
            client = _get_http_client()
            try:
                async with client.stream("POST", url, headers=headers, json=payload, timeout=12.0) as response:
                    if response.status_code == 200:
                        buffer = bytearray()
                        async for chunk in response.aiter_bytes():
                            buffer.extend(chunk)
                            while len(buffer) >= 640:
                                out_chunk = bytes(buffer[:640])
                                del buffer[:640]
                                eleven_emitted = True
                                yield out_chunk
                        if buffer:
                            rem = bytes(buffer)
                            pad = b"\x00" * (640 - len(rem)) if len(rem) < 640 else b""
                            eleven_emitted = True
                            yield rem + pad
                        return
                    else:
                        err_body = await response.aread()
                        print(f"[TTSEngine] ElevenLabs streaming TTS error ({response.status_code}): {err_body.decode('utf-8', errors='ignore')}")
            except Exception as e:
                print(f"[TTSEngine] ElevenLabs stream exception: {e}")
            if eleven_emitted:
                return

        # 2. Primary when sarvam (Production 100% Real Indian Voice): Sarvam AI WebSocket
        # Sarvam only when it is the configured engine (production); development stays on Edge for every language
        if engine == "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
            sarvam_emitted = False
            eff_lang = language_code or _detect_sarvam_language(clean_text)
            async for chunk in _stream_sarvam_ws_pcm(clean_text, target_sample_rate=target_sample_rate, language_code=eff_lang):
                sarvam_emitted = True
                yield chunk
            if sarvam_emitted:
                return

        # 3. Primary when edge-tts or production: Microsoft Neural Voice (en-IN-NeerjaNeural)
        if engine in ("edge-tts", "edgetts", "edge_tts", "microsoft") or getattr(settings, "IS_PRODUCTION", False):
            async for chunk in _stream_edge_tts_pcm(clean_text, target_sample_rate=target_sample_rate):
                yield chunk
            return

        # Fallback to non-streaming synthesize_pcm if streaming fails or other engine selected
        raw_pcm = await synthesize_pcm(clean_text, target_sample_rate=target_sample_rate)
        if raw_pcm:
            for chunk in chunk_pcm_audio(raw_pcm, chunk_size=640):
                yield chunk
            return

        # Ultimate fail-safe fallback: Microsoft Neural Voice
        async for chunk in _stream_edge_tts_pcm(clean_text, target_sample_rate=target_sample_rate):
            yield chunk

    async for raw_chunk in _trim_tts_silence(_raw_chunk_generator()):
        processed_chunk = flt.process_chunk(raw_chunk) if flt is not None else raw_chunk
        if can_cache:
            collected_chunks.append(processed_chunk)
        yield processed_chunk

    # Room presence tail: only if office sound is explicitly enabled
    if flt is not None and getattr(settings, "ENABLE_HEADSET_OFFICE_SOUND", False):
        for _ in range(3):
            tail_chunk = flt.get_room_presence_chunk(chunk_size=640)
            if can_cache:
                collected_chunks.append(tail_chunk)
            yield tail_chunk

    # Audio Edge spoke in Cartesia's place is not kept under Cartesia's cache key
    if tts_state.get("fallback"):
        can_cache = False
    if can_cache and collected_chunks:
        _AUDIO_CHUNK_CACHE[cache_key] = collected_chunks
        _AUDIO_CHUNK_CACHE.move_to_end(cache_key)
        while len(_AUDIO_CHUNK_CACHE) > MAX_TTS_CACHE_ENTRIES:
            _AUDIO_CHUNK_CACHE.popitem(last=False)
        if warming and (_SARVAM_SPOKE.get() or {}).get("ok"):
            save_static_clip(cache_key, b"".join(collected_chunks))


async def generate_speech(text: str, voice_name: Optional[str] = None) -> bytes:
    """
    Generates spoken audio from text for Web Call Simulator or REST endpoints.
    Priority governed by settings.TTS_ENGINE.
    """
    clean_text = clean_text_for_speech(text)
    if not clean_text:
        clean_text = "Hello from Cloud Intellect."

    engine = getattr(settings, "TTS_ENGINE", "edge-tts").lower()

    # 0. Cartesia
    if cartesia_primary():
        audio = await generate_cartesia_mp3(clean_text)
        if audio:
            return audio

    # 1. Edge-TTS (Default for dev & production: en-IN-NeerjaNeural)
    if engine in ("edge-tts", "edgetts", "edge_tts", "microsoft") or getattr(settings, "IS_PRODUCTION", False):
        selected_voice = voice_name or getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural")
        return await _generate_edge_tts_speech(clean_text, selected_voice)

    # 2. Sarvam AI
    if engine == "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
        try:
            audio_bytes = await _generate_sarvam_speech(clean_text)
            if audio_bytes:
                return audio_bytes
        except Exception as e:
            print(f"[TTSEngine] Sarvam TTS error: {e}. Falling back...")

    # Fallback to Sarvam AI if not already tried
    if engine != "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
        try:
            audio_bytes = await _generate_sarvam_speech(clean_text)
            if audio_bytes:
                return audio_bytes
        except Exception:
            pass

    # Try ElevenLabs next if key is configured
    if settings.ELEVENLABS_API_KEY and settings.ELEVENLABS_API_KEY != "your_elevenlabs_api_key_here":
        try:
            audio_bytes = await _generate_elevenlabs_speech(clean_text)
            if audio_bytes:
                return audio_bytes
        except Exception as e:
            print(f"[TTSEngine] ElevenLabs TTS error: {e}. Falling back to Edge-TTS.")

    # Edge-TTS Fallback (Zero cost, high quality)
    return await _generate_edge_tts_speech(clean_text, voice_name or getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural"))


async def _generate_sarvam_speech(text: str, speaker: Optional[str] = None, language_code: Optional[str] = None) -> Optional[bytes]:
    """Generates audio bytes via Sarvam AI API for web simulator / REST endpoints."""
    speaker = speaker or getattr(settings, "SARVAM_SPEAKER", "ritu")
    model = getattr(settings, "SARVAM_MODEL", "bulbul:v3")
    lang = language_code or _detect_sarvam_language(text)
    url = "https://api.sarvam.ai/text-to-speech"
    headers = {
        "api-subscription-key": settings.SARVAM_API_KEY,
        "Content-Type": "application/json"
    }
    payload = {
        "inputs": [text],
        "target_language_code": lang,
        "speaker": speaker,
        "speech_sample_rate": 24000,
        "model": model,
        **_sarvam_voice_params(),
    }
    client = _get_http_client()
    res = await client.post(url, headers=headers, json=payload)
    if res.status_code == 200:
        data = res.json()
        audios = data.get("audios", [])
        if audios:
            return base64.b64decode(audios[0])
    return None


async def _generate_elevenlabs_speech(text: str) -> Optional[bytes]:
    voice_id = settings.ELEVENLABS_VOICE_ID or "21m00Tcm4TlvDq8ikWAM"
    url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}"
    
    headers = {
        "Accept": "audio/mpeg",
        "Content-Type": "application/json",
        "xi-api-key": settings.ELEVENLABS_API_KEY
    }
    
    payload = {
        "text": text,
        "model_id": getattr(settings, "ELEVENLABS_MODEL_ID", "eleven_turbo_v2_5"),
        "voice_settings": {
            "stability": 0.5,
            "similarity_boost": 0.75
        }
    }
    
    client = _get_http_client()
    res = await client.post(url, json=payload, headers=headers)
    if res.status_code == 200:
        return res.content
    else:
        print(f"[TTSEngine] ElevenLabs HTTP error {res.status_code}: {res.text}")
        return None


_PREVIEW_MP3_CACHE: OrderedDict = OrderedDict()
MAX_PREVIEW_MP3_CACHE: int = 200


async def _generate_edge_tts_speech(text: str, voice_name: str) -> bytes:
    """Uses edge-tts to generate MP3 audio with zero API keys required."""
    cache_key = f"{voice_name}:{text}"
    if cache_key in _PREVIEW_MP3_CACHE:
        _PREVIEW_MP3_CACHE.move_to_end(cache_key)
        return _PREVIEW_MP3_CACHE[cache_key]
    result = b""
    for attempt in range(3):  # same empty-answer retry as the live stream above
        audio_data = bytearray()
        try:
            async for chunk in edge_tts.Communicate(text, voice_name).stream():
                if chunk["type"] == "audio":
                    audio_data.extend(chunk["data"])
        except Exception as e:
            if attempt == 2:
                raise
            print(f"[TTSEngine] Edge-TTS retry {attempt + 1}: {e}")
        result = bytes(audio_data)
        if result:
            break
        await asyncio.sleep(0.25 * (attempt + 1))
    if result:
        _PREVIEW_MP3_CACHE[cache_key] = result
        if len(_PREVIEW_MP3_CACHE) > MAX_PREVIEW_MP3_CACHE:
            _PREVIEW_MP3_CACHE.popitem(last=False)
    return result


async def stream_edge_tts_mp3(text: str, voice_name: Optional[str] = None):
    """Streams Edge-TTS MP3 chunks immediately as they arrive (eliminates 2-3s full-buffer wait)."""
    clean_text = clean_text_for_speech(text) or "Hello! I am your AI conversational agent."
    if voice_name and "Neural" in voice_name and not getattr(settings, "IS_PRODUCTION", False):
        selected_voice = voice_name
    elif not getattr(settings, "IS_PRODUCTION", False) and any('\u0900' <= ch <= '\u097F' for ch in clean_text):
        selected_voice = getattr(settings, "EDGE_TTS_VOICE_HI", "hi-IN-SwaraNeural")
    else:
        selected_voice = getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural")

    cache_key = f"{selected_voice}:{clean_text}"
    if cache_key in _PREVIEW_MP3_CACHE:
        _PREVIEW_MP3_CACHE.move_to_end(cache_key)
        yield _PREVIEW_MP3_CACHE[cache_key]
        return

    communicate = edge_tts.Communicate(clean_text, selected_voice)
    collected = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            data = chunk["data"]
            collected.extend(data)
            yield data
    if collected:
        _PREVIEW_MP3_CACHE[cache_key] = bytes(collected)
        if len(_PREVIEW_MP3_CACHE) > MAX_PREVIEW_MP3_CACHE:
            _PREVIEW_MP3_CACHE.popitem(last=False)


def set_runtime_tts_engine(engine_name: str) -> str:
    """Dynamically toggle between edge-tts (NeerjaNeural), sarvam, and elevenlabs at runtime."""
    normalized = engine_name.strip().lower()
    if normalized in ("sarvam", "edge-tts", "elevenlabs", "cartesia"):
        settings.TTS_ENGINE = normalized
        _AUDIO_CHUNK_CACHE.clear()
        if settings.REDIS_URL:
            try:
                from app.core.session_store import _get_sync_redis
                r = _get_sync_redis()
                if r:
                    r.set("platform:tts_engine", normalized)
            except Exception:
                pass
        print(f"🔄 Switched runtime TTS Engine to: {settings.TTS_ENGINE} (cache cleared)")
        return settings.TTS_ENGINE
    raise ValueError(f"Unsupported TTS engine: {engine_name}")


def _generate_fallback_silence_wav() -> bytes:
    import struct
    sample_rate = 8000
    num_samples = sample_rate
    byte_rate = sample_rate * 2
    data_size = num_samples * 2
    header = struct.pack(
        "<4sI4s4sIHHIIHH4sI",
        b"RIFF", 36 + data_size, b"WAVE",
        b"fmt ", 16, 1, 1, sample_rate, byte_rate, 2, 16,
        b"data", data_size
    )
    return header + b"\x00" * data_size


async def preview_voice_speech(
    text: str,
    voice_engine: Optional[str] = None,
    voice_id: Optional[str] = None,
    language: Optional[str] = None
) -> bytes:
    """Generates speech specifically formatted for audio preview in browser."""
    clean_text = clean_text_for_speech(text) or "Hello! I am your AI conversational agent."
    eng = (voice_engine or getattr(settings, "TTS_ENGINE", "edge-tts")).lower().strip()

    # Cartesia: asked for by name, or the platform voice previewing a default/Edge voice
    if eng == "cartesia" or (cartesia_primary() and not voice_engine):
        audio = await generate_cartesia_mp3(clean_text, voice_id=voice_id, language_code=language)
        if audio:
            return audio

    # 0. Edge-TTS (Primary for dev & production: en-IN-NeerjaNeural)
    if eng in ("edge-tts", "edgetts", "edge_tts", "microsoft") or getattr(settings, "IS_PRODUCTION", False):
        try:
            has_devanagari = any('\u0900' <= ch <= '\u097F' for ch in clean_text)
            if getattr(settings, "IS_PRODUCTION", False):
                selected_voice = getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural")
            elif voice_id and "Neural" in voice_id:
                selected_voice = voice_id
            elif has_devanagari:
                selected_voice = getattr(settings, "EDGE_TTS_VOICE_HI", "hi-IN-SwaraNeural")
            else:
                selected_voice = getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural")
            audio = await _generate_edge_tts_speech(clean_text, selected_voice)
            if audio:
                return audio
        except Exception as e:
            print(f"[TTS Preview] Edge-TTS error: {e}")

    # 1. Try Sarvam if requested
    if eng == "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
        speaker = (voice_id or "ritu").replace("bulbul:", "").strip()
        try:
            audio = await _generate_sarvam_speech(clean_text, speaker=speaker, language_code=language or "hi-IN")
            if audio:
                return audio
        except Exception as e:
            print(f"[TTS Preview] Sarvam error: {e}")

    # 2. Try ElevenLabs
    if eng == "elevenlabs" and getattr(settings, "ELEVENLABS_API_KEY", None):
        try:
            audio = await _generate_elevenlabs_speech(clean_text)
            if audio:
                return audio
        except Exception as e:
            print(f"[TTS Preview] ElevenLabs error: {e}")

    # 3. Fallback Edge-TTS (en-IN-NeerjaNeural)
    try:
        audio = await _generate_edge_tts_speech(clean_text, getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural"))
        if audio:
            return audio
    except Exception as e:
        print(f"[TTS Preview] Edge-TTS fallback error: {e}")

    # 4. Return fallback silent WAV so client player never breaks
    return _generate_fallback_silence_wav()



