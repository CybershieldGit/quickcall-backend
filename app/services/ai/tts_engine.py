"""
Enterprise TTS Pipeline for QwickCall
Primary: Deepgram Aura TTS (16-bit Linear PCM for Exotel streaming)
Fallback: ElevenLabs / Microsoft Edge-TTS Neural Voice
"""
import io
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
    """Second consecutive unclear turn: suggest a fix instead of repeating the same line."""
    lang = (language or "hi-IN").lower()
    if lang.startswith("en"):
        return "I'm still having a little trouble hearing you. Could you speak a bit closer to the phone?"
    return "Abhi bhi aawaz thodi clear nahi aa rahi. Phone thoda paas rakh ke bolenge?"


def is_tts_cached(text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None) -> bool:
    """Checks if audio for this exact text and settings is already cached in RAM (0ms latency, ₹0.00 cost)."""
    clean_text = clean_text_for_speech(text)
    if not clean_text:
        return False
    engine = getattr(settings, "TTS_ENGINE", "deepgram").lower()
    speaker = getattr(settings, "SARVAM_SPEAKER", "ritu") if engine == "sarvam" else getattr(settings, "DEEPGRAM_VOICE_MODEL", "aura-asteria-en")
    use_acoustics = getattr(settings, "ENABLE_OFFICE_ACOUSTICS", False)
    wet_mix = getattr(settings, "OFFICE_ACOUSTICS_WET", 0.0)
    use_headset = getattr(settings, "ENABLE_HEADSET_OFFICE_SOUND", False)
    amb_level = getattr(settings, "OFFICE_AMBIENCE_LEVEL", 0.0) if use_headset else 0.0
    is_hindi = is_indic_text(clean_text) or (language_code and language_code.startswith("hi"))
    eff_lang = "dg" if (engine in ("deepgram", "deepgram-aura") and not is_hindi) else _detect_sarvam_language(clean_text)
    cache_key = f"{clean_text.lower().strip()}_{target_sample_rate}_{eff_lang}_{speaker}_{engine}_{use_acoustics}_{wet_mix}_{use_headset}_{amb_level}"
    return cache_key in _AUDIO_CHUNK_CACHE


async def warmup_tts():
    """Pre-warms persistent TLS connection to TTS and pre-caches common greetings and emergency fallbacks for 0ms, 0-cost playback."""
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
        try:
            from app.db.session import sync_engine
            from sqlalchemy import text
            with sync_engine.connect() as conn:
                rows = conn.execute(text("SELECT greeting FROM agents WHERE is_active = true")).fetchall()
                for r in rows:
                    if r[0] and r[0].strip() and r[0].strip() not in common_greetings:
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
        if getattr(settings, "TTS_ENGINE", "deepgram").lower() == "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
            headers = {"api-subscription-key": settings.SARVAM_API_KEY}
            await client.options("https://api.sarvam.ai/text-to-speech", headers=headers)
        elif settings.DEEPGRAM_API_KEY:
            headers = {"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"}
            await client.head("https://api.deepgram.com/v1/projects", headers=headers)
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

    # 1. Native Devanagari script presence -> always hi-IN
    if any('\u0900' <= c <= '\u097F' for c in text):
        return "hi-IN"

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


async def _stream_edge_tts_pcm(text: str, target_sample_rate: int = 8000):
    """
    True real-time streaming TTS generator for Microsoft Neural Voice.
    Yields 640-byte 16-bit linear PCM audio chunks the instant MP3 packets arrive,
    eliminating batch waiting latency.
    """
    if any('\u0900' <= char <= '\u097F' for char in text):
        voice = getattr(settings, "EDGE_TTS_VOICE_HI", "hi-IN-SwaraNeural")
    else:
        voice = getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural")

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


async def _synthesize_sarvam_rest_pcm(clean_text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None) -> bytes:
    """Fallback: HTTP REST synthesis via Sarvam AI."""
    if not getattr(settings, "SARVAM_API_KEY", None):
        return b""
    speaker = getattr(settings, "SARVAM_SPEAKER", "ritu")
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
    def _key(lang: str) -> tuple:
        params = _sarvam_voice_params()
        return (lang, getattr(settings, "SARVAM_SPEAKER", "ritu"), getattr(settings, "SARVAM_MODEL", "bulbul:v3"),
                params.get("pace"), params.get("temperature"))

    def _fresh(self, sock: _SarvamSocket) -> bool:
        now = time.monotonic()
        try:
            is_open = sock.ws.state.name == "OPEN"
        except Exception:
            is_open = False
        return (is_open and now - sock.created < self.MAX_AGE_S and now - sock.last_used < self.MAX_IDLE_S
                and sock.chars < self.MAX_CHARS)

    async def _connect(self, lang: str) -> _SarvamSocket:
        url = f"wss://api.sarvam.ai/text-to-speech/ws?model={getattr(settings, 'SARVAM_MODEL', 'bulbul:v3')}&send_completion_event=true"
        ws = await websockets.connect(
            url, additional_headers={"Api-Subscription-Key": settings.SARVAM_API_KEY},
            ping_interval=15, ping_timeout=10, close_timeout=2, open_timeout=4,
        )
        await ws.send(json.dumps({"type": "config", "data": {
            "language_code": lang, "speaker": getattr(settings, "SARVAM_SPEAKER", "ritu"), **_sarvam_voice_params(),
        }}))
        return _SarvamSocket(ws)

    async def acquire(self, lang: str) -> Tuple[_SarvamSocket, bool]:
        """Returns (socket, was_warm)."""
        key = self._key(lang)
        idle = self._idle.setdefault(key, [])
        while idle:
            sock = idle.pop()
            if self._fresh(sock):
                self._schedule_refill(lang)
                return sock, True
            asyncio.ensure_future(self._close(sock))
        sock = await self._connect(lang)
        self._schedule_refill(lang)
        return sock, False

    def release(self, sock: _SarvamSocket, lang: str, reusable: bool):
        sock.last_used = time.monotonic()
        idle = self._idle.setdefault(self._key(lang), [])
        if reusable and self._fresh(sock) and len(idle) < self.IDLE_PER_KEY:
            idle.append(sock)
        else:
            asyncio.ensure_future(self._close(sock))

    def _schedule_refill(self, lang: str):
        key = self._key(lang)
        if key in self._refilling:
            return
        self._refilling.add(key)

        async def _refill():
            try:
                idle = self._idle.setdefault(key, [])
                idle[:] = [s for s in idle if self._fresh(s)]
                while len(idle) < self.IDLE_PER_KEY:
                    idle.append(await self._connect(lang))
            except Exception as e:  # noqa: BLE001
                print(f"[TTSEngine] Sarvam socket pool refill failed ({lang}): {e}")
            finally:
                self._refilling.discard(key)

        try:
            asyncio.get_running_loop().create_task(_refill())
        except RuntimeError:
            self._refilling.discard(key)

    async def prewarm(self, langs=("en-IN", "hi-IN")):
        if not getattr(settings, "SARVAM_API_KEY", None):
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


async def _stream_sarvam_ws_pcm(clean_text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None):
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
            sock, was_warm = await SARVAM_SOCKET_POOL.acquire(lang)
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
                SARVAM_SOCKET_POOL.release(sock, lang, reusable=completed)
        if emitted_any or completed:
            return
        # A pooled socket can be silently dead (server-side idle close): retry once on a fresh one.

    print(f"[TTSEngine] Sarvam WS produced no audio for '{clean_text[:30]}...', falling back to REST")
    rest_pcm = await _synthesize_sarvam_rest_pcm(clean_text, target_sample_rate=target_sample_rate, language_code=lang)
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
    1. 'deepgram' -> Deepgram Aura TTS (default for development & testing)
    2. 'sarvam'   -> Sarvam AI (ritu, bulbul:v3 via WebSocket streaming or REST - production Indian voice)
    3. 'edge-tts' -> Microsoft Neural Voice (en-IN-NeerjaNeural / hi-IN-SwaraNeural) [Zero cost, studio quality]
    """
    clean_text = clean_text_for_speech(text)
    if not clean_text:
        return b""

    engine = getattr(settings, "TTS_ENGINE", "deepgram").lower()
    is_hindi = is_indic_text(clean_text) or (language_code and language_code.startswith("hi"))

    # 1. Primary when deepgram (only for pure English, never for Hindi/Hinglish as Deepgram Aura is American English)
    if engine == "deepgram" and not is_hindi and settings.DEEPGRAM_API_KEY:
        voice_model = getattr(settings, "DEEPGRAM_VOICE_MODEL", "aura-asteria-en")
        url = f"https://api.deepgram.com/v1/speak?model={voice_model}&encoding=linear16&sample_rate={target_sample_rate}&container=none"
        headers = {
            "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
            "Content-Type": "application/json"
        }
        payload = {"text": clean_text}
        
        for attempt in range(2):
            try:
                client = _get_http_client()
                res = await client.post(url, headers=headers, json=payload)
                if res.status_code == 200 and len(res.content) > 0:
                    cleaned = clean_pcm_audio(res.content) + (b"\x00" * 640 * 3)
                    return _postprocess_pcm(cleaned, target_sample_rate)
                else:
                    print(f"[TTSEngine] Deepgram Aura TTS error ({res.status_code}): {res.text}")
                    break
            except RuntimeError as re:
                if "Event loop is closed" in str(re):
                    global _HTTP_CLIENT
                    _HTTP_CLIENT = None
                    continue
                print(f"[TTSEngine] Deepgram TTS runtime error: {re}")
                break
            except Exception as e:
                print(f"[TTSEngine] Deepgram TTS error: {e}")
                break

    # 2. Primary when edge-tts: Microsoft Neural Voice (en-IN-NeerjaNeural / hi-IN-SwaraNeural)
    if engine in ("edge-tts", "edgetts", "microsoft"):
        pcm = await _synthesize_edge_tts_pcm(clean_text, target_sample_rate=target_sample_rate)
        if pcm:
            return _postprocess_pcm(pcm, target_sample_rate)

    # 3. Primary when sarvam (Production) OR Indic text fallback (Hindi/Hinglish)
    if (engine == "sarvam" or is_hindi) and getattr(settings, "SARVAM_API_KEY", None):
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

    # 4. Fallback to Deepgram Aura TTS if not already attempted
    if engine != "deepgram" and settings.DEEPGRAM_API_KEY:
        voice_model = getattr(settings, "DEEPGRAM_VOICE_MODEL", "aura-asteria-en")
        url = f"https://api.deepgram.com/v1/speak?model={voice_model}&encoding=linear16&sample_rate={target_sample_rate}&container=none"
        headers = {
            "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
            "Content-Type": "application/json"
        }
        payload = {"text": clean_text}
        
        for attempt in range(2):
            try:
                client = _get_http_client()
                res = await client.post(url, headers=headers, json=payload)
                if res.status_code == 200 and len(res.content) > 0:
                    cleaned = clean_pcm_audio(res.content) + (b"\x00" * 640 * 3)
                    return _postprocess_pcm(cleaned, target_sample_rate)
                else:
                    print(f"[TTSEngine] Deepgram Aura TTS fallback error ({res.status_code}): {res.text}")
                    break
            except Exception as e:
                print(f"[TTSEngine] Deepgram TTS error: {e}")
                break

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


async def stream_synthesize_pcm(text: str, target_sample_rate: int = 8000, language_code: Optional[str] = None):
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

    engine = getattr(settings, "TTS_ENGINE", "deepgram").lower()
    speaker = getattr(settings, "SARVAM_SPEAKER", "ritu") if engine == "sarvam" else getattr(settings, "DEEPGRAM_VOICE_MODEL", "aura-asteria-en")
    use_acoustics = getattr(settings, "ENABLE_OFFICE_ACOUSTICS", False)
    wet_mix = getattr(settings, "OFFICE_ACOUSTICS_WET", 0.0)
    use_headset = getattr(settings, "ENABLE_HEADSET_OFFICE_SOUND", False)
    amb_level = getattr(settings, "OFFICE_AMBIENCE_LEVEL", 0.0) if use_headset else 0.0
    eff_lang = "dg" if engine in ("deepgram", "deepgram-aura") else _detect_sarvam_language(clean_text)
    cache_key = f"{clean_text.lower().strip()}_{target_sample_rate}_{eff_lang}_{speaker}_{engine}_{use_acoustics}_{wet_mix}_{use_headset}_{amb_level}"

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

    can_cache = len(clean_text) <= 220
    collected_chunks: List[bytes] = []
    flt = OfficeAcousticsFilter(
        sample_rate=target_sample_rate,
        wet_mix=wet_mix,
        ambience_level=amb_level,
        headset_eq=use_headset
    ) if use_acoustics else None

    is_hindi = is_indic_text(clean_text) or (language_code and language_code.startswith("hi"))

    async def _raw_chunk_generator():
        # 1. Primary when elevenlabs: ElevenLabs Streaming Low-Latency PCM
        if engine == "elevenlabs" and settings.ELEVENLABS_API_KEY:
            eleven_emitted = False
            voice_id = getattr(settings, "ELEVENLABS_VOICE_ID", "Xb7hH8MSUJpSbSDYk0k2")
            model_id = getattr(settings, "ELEVENLABS_MODEL_ID", "eleven_turbo_v2_5")
            fmt = "pcm_8000" if target_sample_rate == 8000 else "pcm_16000"
            url = f"https://api.elevenlabs.io/v1/text-to-speech/{voice_id}/stream?output_format={fmt}"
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
        if (engine == "sarvam" or (is_hindi and engine not in ("deepgram", "elevenlabs"))) and getattr(settings, "SARVAM_API_KEY", None):
            sarvam_emitted = False
            eff_lang = language_code or _detect_sarvam_language(clean_text)
            async for chunk in _stream_sarvam_ws_pcm(clean_text, target_sample_rate=target_sample_rate, language_code=eff_lang):
                sarvam_emitted = True
                yield chunk
            if sarvam_emitted:
                return

        # 3. Primary when deepgram: Deepgram Aura TTS
        if engine == "deepgram" and settings.DEEPGRAM_API_KEY:
            deepgram_emitted = False
            voice_model = getattr(settings, "DEEPGRAM_VOICE_MODEL", "aura-asteria-en")
            url = f"https://api.deepgram.com/v1/speak?model={voice_model}&encoding=linear16&sample_rate={target_sample_rate}&container=none"
            headers = {
                "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
                "Content-Type": "application/json"
            }
            payload = {"text": clean_text}

            for attempt in range(2):
                client = _get_http_client()
                try:
                    async with client.stream("POST", url, headers=headers, json=payload) as response:
                        if response.status_code == 200:
                            buffer = bytearray()
                            is_first_chunk = True
                            async for chunk in response.aiter_bytes():
                                buffer.extend(chunk)
                                while len(buffer) >= 640:
                                    send_chunk = bytes(buffer[:640])
                                    del buffer[:640]
                                    if is_first_chunk:
                                        send_chunk = clean_pcm_audio(send_chunk, fade_samples=20)
                                        is_first_chunk = False
                                    deepgram_emitted = True
                                    yield send_chunk
                            if buffer:
                                remainder = len(buffer) % 320
                                remainder_bytes = b"\x00" * (320 - remainder) if remainder != 0 else b""
                                final_chunk = bytes(buffer) + remainder_bytes
                                if is_first_chunk:
                                    final_chunk = clean_pcm_audio(final_chunk, fade_samples=20)
                                deepgram_emitted = True
                                yield final_chunk
                            return
                        else:
                            print(f"[TTSEngine] Deepgram streaming TTS error ({response.status_code}): {await response.aread()}")
                            break
                except Exception as e:
                    global _HTTP_CLIENT
                    if _HTTP_CLIENT is not None:
                        try:
                            await _HTTP_CLIENT.aclose()
                        except Exception:
                            pass
                        _HTTP_CLIENT = None
                    if attempt == 0:
                        continue
                    print(f"[TTSEngine] Deepgram stream exception: {e}")
            if deepgram_emitted:
                return

        # 3. Primary when edge-tts: Microsoft Neural Voice (Neerja / Swara)
        if engine in ("edge-tts", "edgetts", "microsoft"):
            async for chunk in _stream_edge_tts_pcm(clean_text, target_sample_rate=target_sample_rate):
                yield chunk
            return

        # 4. Fallback to Deepgram Aura TTS if not already attempted
        if engine != "deepgram" and settings.DEEPGRAM_API_KEY:
            voice_model = getattr(settings, "DEEPGRAM_VOICE_MODEL", "aura-asteria-en")
            url = f"https://api.deepgram.com/v1/speak?model={voice_model}&encoding=linear16&sample_rate={target_sample_rate}&container=none"
            headers = {
                "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
                "Content-Type": "application/json"
            }
            payload = {"text": clean_text}

            for attempt in range(2):
                client = _get_http_client()
                try:
                    async with client.stream("POST", url, headers=headers, json=payload) as response:
                        if response.status_code == 200:
                            buffer = bytearray()
                            is_first_chunk = True
                            async for chunk in response.aiter_bytes():
                                buffer.extend(chunk)
                                while len(buffer) >= 640:
                                    send_chunk = bytes(buffer[:640])
                                    del buffer[:640]
                                    if is_first_chunk:
                                        send_chunk = clean_pcm_audio(send_chunk, fade_samples=20)
                                        is_first_chunk = False
                                    yield send_chunk
                            if buffer:
                                remainder = len(buffer) % 320
                                remainder_bytes = b"\x00" * (320 - remainder) if remainder != 0 else b""
                                final_chunk = bytes(buffer) + remainder_bytes
                                if is_first_chunk:
                                    final_chunk = clean_pcm_audio(final_chunk, fade_samples=20)
                                yield final_chunk
                            return
                        else:
                            print(f"[TTSEngine] Deepgram fallback streaming TTS error ({response.status_code}): {await response.aread()}")
                            break
                except Exception as e:
                    if attempt == 0:
                        continue
                    print(f"[TTSEngine] Deepgram fallback stream exception: {e}")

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

    if can_cache and collected_chunks:
        _AUDIO_CHUNK_CACHE[cache_key] = collected_chunks
        _AUDIO_CHUNK_CACHE.move_to_end(cache_key)
        while len(_AUDIO_CHUNK_CACHE) > MAX_TTS_CACHE_ENTRIES:
            _AUDIO_CHUNK_CACHE.popitem(last=False)


async def generate_speech(text: str, voice_name: Optional[str] = None) -> bytes:
    """
    Generates spoken audio from text for Web Call Simulator or REST endpoints.
    Priority governed by settings.TTS_ENGINE.
    """
    clean_text = clean_text_for_speech(text)
    if not clean_text:
        clean_text = "Hello from Cloud Intellect."

    engine = getattr(settings, "TTS_ENGINE", "deepgram").lower()

    # 1. Deepgram Aura TTS (Fastest & Cost-Effective for Development & Testing)
    if engine in ("deepgram", "deepgram-aura") and settings.DEEPGRAM_API_KEY:
        try:
            audio_bytes = await _generate_deepgram_speech(clean_text)
            if audio_bytes:
                return audio_bytes
        except Exception as e:
            print(f"[TTSEngine] Deepgram speech generation error: {e}")

    # 2. Sarvam AI (Production Indian Regional Voice)
    if engine == "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
        try:
            audio_bytes = await _generate_sarvam_speech(clean_text)
            if audio_bytes:
                return audio_bytes
        except Exception as e:
            print(f"[TTSEngine] Sarvam TTS error: {e}. Falling back...")

    # 3. Edge-TTS if configured
    if engine in ("edge-tts", "edgetts", "microsoft"):
        selected_voice = voice_name or (
            getattr(settings, "EDGE_TTS_VOICE_HI", "hi-IN-SwaraNeural")
            if any('\u0900' <= c <= '\u097F' for c in clean_text)
            else getattr(settings, "EDGE_TTS_VOICE_EN", "en-IN-NeerjaNeural")
        )
        return await _generate_edge_tts_speech(clean_text, selected_voice)

    # Fallback to Sarvam AI if not already tried
    if engine != "sarvam" and getattr(settings, "SARVAM_API_KEY", None):
        try:
            audio_bytes = await _generate_sarvam_speech(clean_text)
            if audio_bytes:
                return audio_bytes
        except Exception:
            pass

    # Fallback to Deepgram Aura TTS if not already tried
    if engine not in ("deepgram", "deepgram-aura") and settings.DEEPGRAM_API_KEY:
        try:
            audio_bytes = await _generate_deepgram_speech(clean_text)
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
    return await _generate_edge_tts_speech(clean_text, voice_name)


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


async def _generate_edge_tts_speech(text: str, voice_name: str) -> bytes:
    """Uses edge-tts to generate MP3 audio with zero API keys required."""
    communicate = edge_tts.Communicate(text, voice_name)
    audio_data = bytearray()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio_data.extend(chunk["data"])
    return bytes(audio_data)


async def _generate_deepgram_speech(text: str, model: Optional[str] = None) -> Optional[bytes]:
    """Generates MP3 audio using Deepgram Aura TTS for testing endpoints."""
    if not settings.DEEPGRAM_API_KEY:
        return None
    voice_model = model or getattr(settings, "DEEPGRAM_VOICE_MODEL", "aura-asteria-en")
    url = f"https://api.deepgram.com/v1/speak?model={voice_model}"
    headers = {
        "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
        "Content-Type": "application/json"
    }
    client = _get_http_client()
    res = await client.post(url, headers=headers, json={"text": text})
    if res.status_code == 200 and len(res.content) > 0:
        return res.content
    else:
        print(f"[TTSEngine] Deepgram speech error ({res.status_code}): {res.text}")
        return None


def set_runtime_tts_engine(engine_name: str) -> str:
    """Dynamically toggle between deepgram (testing/dev) and sarvam (production) at runtime."""
    normalized = engine_name.strip().lower()
    if normalized in ("deepgram", "sarvam", "edge-tts", "elevenlabs"):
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
    eng = (voice_engine or getattr(settings, "TTS_ENGINE", "sarvam")).lower().strip()
    
    # 1. Try Sarvam if requested or configured
    if (eng == "sarvam" or not settings.DEEPGRAM_API_KEY) and getattr(settings, "SARVAM_API_KEY", None):
        speaker = (voice_id or "ritu").replace("bulbul:", "").strip()
        try:
            audio = await _generate_sarvam_speech(clean_text, speaker=speaker, language_code=language or "hi-IN")
            if audio:
                return audio
        except Exception as e:
            print(f"[TTS Preview] Sarvam error: {e}")
            
    # 2. Try Deepgram Aura
    if settings.DEEPGRAM_API_KEY:
        dg_model = voice_id if (voice_id and "aura" in voice_id) else "aura-asteria-en"
        try:
            audio = await _generate_deepgram_speech(clean_text, model=dg_model)
            if audio:
                return audio
        except Exception as e:
            print(f"[TTS Preview] Deepgram error: {e}")

    # 3. Try ElevenLabs
    if getattr(settings, "ELEVENLABS_API_KEY", None):
        try:
            audio = await _generate_elevenlabs_speech(clean_text)
            if audio:
                return audio
        except Exception as e:
            print(f"[TTS Preview] ElevenLabs error: {e}")

    # 4. Try Edge-TTS
    try:
        selected_voice = "hi-IN-SwaraNeural" if (language and "hi" in language) else "en-IN-NeerjaNeural"
        audio = await _generate_edge_tts_speech(clean_text, selected_voice)
        if audio:
            return audio
    except Exception as e:
        print(f"[TTS Preview] Edge-TTS error: {e}")

    # 5. Return fallback silent WAV so client player never breaks
    return _generate_fallback_silence_wav()



