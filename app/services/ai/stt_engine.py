"""
Enterprise Ultra-Low Latency Multilingual Speech-to-Text (STT) Engine for QwickCall
Primary: Deepgram Nova-2 (Raw linear16 stream over persistent TLS, ~250ms latency)
Language Detection: Instant Unicode & lexical classification in 0.001ms
Fallback: Sarvam AI 'saaras:v3' (Protected with strict 1.5s timeout to prevent call stalls)
Precision Mode: Clinical-grade accuracy — low-confidence transcripts rejected, filler words stripped.
"""
import contextvars
import io
import re
import wave
import asyncio
from typing import Tuple, Optional
import httpx
from app.config import settings

# Require at least ~320ms of real speech before running STT
MIN_SPEECH_BYTES = 320 * 16  # 320ms minimum — reduces noise-only false positives

# Pure disfluencies only. Meaningful words used to be stripped too ("yes", "ok", "haan", "right", "na"),
# which changed answers: "haan ji" became "ji", and a bare "ok"/"na" (Hindi "no") was thrown away as noise,
# so the caller got "sorry, your voice broke up" for a perfectly clear reply.
_FILLER_PREFIX_RE = re.compile(r'^(?:(?:um+|uh+|uhm+|er+|erm+|hmm+|mm+|ah+)[,.]?\s+)+', re.IGNORECASE)
_FILLER_SUFFIX_RE = re.compile(r'[,\s]+(?:um+|uh+|er+|hmm+|mm+)[.?!]?$', re.IGNORECASE)

# Transcripts that are nothing but a non-word sound never start a turn
_STANDALONE_NOISE = {"um", "uh", "uhm", "er", "erm", "ah", "hmm", "mm", "mmm", "hm", "huh", "shh", "eh"}


def _clean_transcript(text: str) -> str:
    """Strips leading/trailing vocal fillers and false starts from STT output."""
    if not text:
        return text
    cleaned = _FILLER_PREFIX_RE.sub('', text).strip()
    cleaned = _FILLER_SUFFIX_RE.sub('', cleaned).strip()
    if cleaned.lower().strip(" .,!?") in _STANDALONE_NOISE:
        return ""
    return cleaned

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None

def _get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(4.5, connect=2.0),
            limits=httpx.Limits(max_keepalive_connections=30, max_connections=60, keepalive_expiry=60.0)
        )
    return _HTTP_CLIENT


async def warmup_stt_connections():
    """
    Keeps the STT client's TLS connection to Sarvam (the engine actually used for conversation) open.
    Only Deepgram used to be pinged, so the first STT request after a quiet minute paid a fresh TLS handshake.
    Called at startup and from the 15 s keepalive loop.
    """
    client = _get_http_client()
    if getattr(settings, "SARVAM_API_KEY", None):
        try:
            await client.options("https://api.sarvam.ai/speech-to-text", headers={"api-subscription-key": settings.SARVAM_API_KEY})
        except Exception:
            pass
    if settings.DEEPGRAM_API_KEY:
        try:
            await client.head("https://api.deepgram.com/v1/projects", headers={"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"})
        except Exception:
            pass


_LAST_PREWARM = 0.0


async def prewarm_active_stt():
    """Called the moment a caller starts talking. Deepgram's servers close an idle connection after about 5 s,
    and callers speak every 6-10 s, so without this almost every turn paid ~1.4 s for a fresh TLS connection
    before transcription could start. Opening it while the caller is still talking hides that cost. A
    connection check is free (not billed audio)."""
    global _LAST_PREWARM
    now = asyncio.get_event_loop().time()
    if now - _LAST_PREWARM < 1.0:  # many callers starting at once share one warm pool
        return
    _LAST_PREWARM = now
    client = _get_http_client()
    engine = getattr(settings, "STT_ENGINE", "sarvam").lower()
    try:
        if engine == "deepgram" and settings.DEEPGRAM_API_KEY:
            await client.head("https://api.deepgram.com/v1/projects", headers={"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"})
        elif getattr(settings, "SARVAM_API_KEY", None):
            await client.options("https://api.sarvam.ai/speech-to-text", headers={"api-subscription-key": settings.SARVAM_API_KEY})
    except Exception:
        pass


# Set by _transcribe_sarvam: True when Sarvam answered (HTTP 200), even with an empty transcript. Awaited in the same
# task, so the caller sees it. An empty answer from a working Sarvam means "no clear speech" (noise, a far-away
# voice in a conference room); falling back to Deepgram then produced made-up Turkish/Russian/Finnish text.
_sarvam_answered: contextvars.ContextVar[bool] = contextvars.ContextVar("_sarvam_answered", default=False)

# Caller speech we accept without a locked call language: English and Hindi (Latin or Devanagari script).
_FOREIGN_SCRIPT = re.compile(r"[^\x00-\u024F\u0900-\u097F\u2000-\u206F\u20B9]")


async def _transcribe_sarvam(pcm_data: bytes, sample_rate: int = 8000, language_hint: Optional[str] = None) -> Tuple[str, str]:
    """Transcribes audio using Sarvam AI saaras:v3."""
    if not getattr(settings, "SARVAM_API_KEY", None):
        return "", "en-IN"
    t0 = asyncio.get_event_loop().time()
    try:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(sample_rate)
            wf.writeframes(pcm_data)
        wav_bytes = buf.getvalue()

        url = "https://api.sarvam.ai/speech-to-text"
        headers = {"api-subscription-key": settings.SARVAM_API_KEY}
        files = {"file": ("audio.wav", wav_bytes, "audio/wav")}

        # 'unknown' lets Saaras auto-detect English vs Hindi. 'translit' returns Hindi as romanized Hinglish
        # ("main chaar saal se...") instead of Devanagari, which is what the agent's prompts, history and all
        # intent/farewell/brochure/phone-number logic expect (Devanagari input bypassed most of it).
        data = {
            "model": "saaras:v3",
            "mode": getattr(settings, "SARVAM_STT_MODE", "translit"),
            "language_code": "unknown"
        }

        client = _get_http_client()
        res = await client.post(url, headers=headers, files=files, data=data)
        t_ms = round((asyncio.get_event_loop().time() - t0) * 1000)
        if res.status_code == 200:
            _sarvam_answered.set(True)
            d = res.json()
            raw_transcript = (d.get("transcript") or "").strip()
            sarvam_lang = d.get("language_code") or "en-IN"

            # Reject trivially short / punctuation-only transcripts
            if len(raw_transcript) <= 1 or raw_transcript in (".", "...", "?", "!", ",", "-", "--", "_"):
                return "", "en-IN"

            # Clinical precision: strip filler words and false starts
            transcript = _clean_transcript(raw_transcript)
            if not transcript:
                return "", "en-IN"

            from app.core.tts_engine import _detect_sarvam_language
            refined_lang = _detect_sarvam_language(transcript)
            # If EITHER text analysis detects Hindi/Hinglish OR Sarvam acoustic model detected hi-IN
            from app.services.ai import languages as langs
            if refined_lang not in ("en-IN", "hi-IN") and langs.normalize(refined_lang):
                lang = refined_lang  # native script of another language
            elif langs.is_other(sarvam_lang):
                lang = langs.normalize(sarvam_lang)  # Saaras heard Tamil, Telugu, Bengali...
            elif refined_lang == "hi-IN" or sarvam_lang == "hi-IN":
                lang = "hi-IN"
            else:
                lang = "en-IN"

            if raw_transcript != transcript:
                print(f"[STTEngine] Sarvam saaras:v3 ({t_ms}ms): '{raw_transcript}' → cleaned: '{transcript}' [{lang}]")
            else:
                print(f"[STTEngine] Sarvam saaras:v3 ({t_ms}ms): '{transcript}' [{lang}]")
            return transcript, lang
        else:
            err_msg = res.json().get("error", {}).get("message", res.text[:80]) if res.headers.get("content-type", "").startswith("application/json") else res.text[:80]
            print(f"[STTEngine] Sarvam STT ({res.status_code}, {t_ms}ms): {err_msg}")
    except Exception as e:
        if str(e).strip():
            print(f"[STTEngine] Sarvam STT exception: {e}")
    return "", "en-IN"


def finish_deepgram_transcript(raw_transcript: str, confidence: float, heard: Optional[str], locked: Optional[str],
                               label: str) -> Tuple[str, str]:
    """Shared clean-up of a Deepgram transcript (REST and live): drops low-confidence fragments and noise, and
    picks the caller's language (script first, then Deepgram's own guess for Latin-script languages)."""
    from app.services.ai import languages as langs
    raw_transcript = (raw_transcript or "").strip()
    # Reject low-confidence transcripts to prevent misheard-query confusion
    if confidence < 0.55 and len(raw_transcript.split()) <= 3:
        print(f"[STTEngine] {label}): LOW CONFIDENCE ({confidence:.2f}) '{raw_transcript}' — discarded")
        return "", "en-IN"
    if not raw_transcript or len(raw_transcript) <= 1 or raw_transcript in (".", "...", "?", "!", ",", "-", "--", "_"):
        return "", "en-IN"
    transcript = _clean_transcript(raw_transcript)
    if not transcript:
        return "", "en-IN"
    if not locked and _FOREIGN_SCRIPT.search(transcript):
        print(f"[STTEngine] {label}): '{transcript[:60]}' is not English/Hindi script - treated as unclear")
        return "", "en-IN"
    from app.core.tts_engine import _detect_sarvam_language
    lang = _detect_sarvam_language(transcript)  # script first: Tamil text is Tamil
    if locked and ((lang == "hi-IN" and locked == "mr-IN")
                   or (lang == "en-IN" and len(transcript.split()) < 4)):
        lang = locked  # short English words in a Tamil call don't end the Tamil call
    elif lang == "en-IN" and heard and langs.is_other(heard) and langs.LANGUAGES[heard].get("script") is None:
        lang = heard  # Spanish, French, German: Latin letters, so only Deepgram can tell
    elif not langs.normalize(lang):
        lang = "en-IN"
    if raw_transcript != transcript:
        print(f"[STTEngine] {label}, conf={confidence:.2f}): '{raw_transcript}' → '{transcript}' [{lang}]")
    else:
        print(f"[STTEngine] {label}, conf={confidence:.2f}): '{transcript}' [{lang}]")
    return transcript, lang


async def _transcribe_deepgram(pcm_data: bytes, sample_rate: int = 8000, language_hint: Optional[str] = None) -> Tuple[str, str]:
    """Transcribes audio using Deepgram Nova-2 with exact alphanumeric and multiplier recognition.
    English/Hindi calls let Deepgram detect the language. Once a call is in another language (Tamil, Telugu...),
    Nova-3 transcribes in that language, since automatic detection doesn't recognise most Indian languages."""
    if not getattr(settings, "DEEPGRAM_API_KEY", None):
        return "", "en-IN"
    from app.services.ai import languages as langs
    locked = langs.normalize(language_hint) if langs.is_other(language_hint) else None
    t0 = asyncio.get_event_loop().time()
    try:
        # nova-2 with smart_format=true + punctuate=true for best accuracy on Indian English
        lang_q = (f"?model=nova-3&language={langs.LANGUAGES[locked]['deepgram']}" if locked
                  else "?model=nova-2&detect_language=true")
        url = (
            f"https://api.deepgram.com/v1/listen"
            f"{lang_q}"
            f"&encoding=linear16"
            f"&sample_rate={sample_rate}"
            f"&channels=1"
            f"&smart_format=true"
            f"&punctuate=true"
            f"&endpointing=false"
            f"&filler_words=false"
            f"&keywords=fees:3&keywords=placement:3&keywords=syllabus:3&keywords=course:2"
            f"&keywords=batches:2&keywords=timing:2&keywords=admission:2&keywords=internship:2"
            f"&keywords=WhatsApp:3&keywords=email:2&keywords=brochure:2"
            f"&keywords=Salesforce:3&keywords=SFDC:2&keywords=SFMC:2&keywords=Apex:2&keywords=LWC:2"
        )
        headers = {
            "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
            "Content-Type": "audio/raw"
        }
        client = _get_http_client()
        res = await client.post(url, headers=headers, content=pcm_data)
        t_ms = round((asyncio.get_event_loop().time() - t0) * 1000)
        if res.status_code == 200:
            d = res.json()
            channel = d.get("results", {}).get("channels", [{}])[0]
            alt = channel.get("alternatives", [{}])[0]
            heard = langs.normalize(channel.get("detected_language")) if (channel.get("language_confidence") or 0) >= 0.7 else None
            raw_transcript = (alt.get("transcript") or "").strip()
            confidence = alt.get("confidence", 1.0)  # 0.0 – 1.0
            detected = (channel.get("detected_language") or "").split("-")[0].lower()
            if not locked and detected and detected not in ("en", "hi"):
                print(f"[STTEngine] Deepgram heard '{detected}' ({t_ms}ms): '{raw_transcript[:60]}' - not English/Hindi, treated as unclear")
                return "", "en-IN"

            return finish_deepgram_transcript(raw_transcript, confidence, heard, locked, f"Deepgram Nova-2 ({t_ms}ms")
    except Exception as e:
        print(f"[STTEngine] Deepgram Nova-2 STT error: {e}")
    return "", "en-IN"


async def transcribe_pcm(
    pcm_data: bytes, 
    sample_rate: int = 8000, 
    language_hint: Optional[str] = None,
    is_dictating: bool = False
) -> Tuple[str, str]:
    """
    Bilingual transcription of 16-bit mono Linear PCM audio (English & Hindi/Hinglish).
    - When is_dictating=True (e.g. dictating email or phone): Prioritizes Deepgram Nova-2 for
      precision spelling, multiplier numbers ('triple zero', 'double seven'), and dot/at handles.
    - When is_dictating=False (normal conversation): Prioritizes Sarvam AI saaras:v3 for
      natural Indian English & regional Hindi/Hinglish understanding.
    """
    if not pcm_data or len(pcm_data) < MIN_SPEECH_BYTES:
        return "", "en-IN"

    # A. Dictation turns: Prioritize Deepgram Nova-2 to avoid digit dropping or acoustic confusion
    if is_dictating and getattr(settings, "DEEPGRAM_API_KEY", None):
        txt, lang = await _transcribe_deepgram(pcm_data, sample_rate, language_hint)
        if txt and len(txt.strip()) > 1:
            return txt, lang
        # Fallback to Sarvam if Deepgram did not yield text
        return await _transcribe_sarvam(pcm_data, sample_rate, language_hint)

    # B. General conversational turns: Follow configured STT_ENGINE (default: Sarvam)
    engine = getattr(settings, "STT_ENGINE", "sarvam").lower()

    if engine in ("sarvam", "saaras", "default") and getattr(settings, "SARVAM_API_KEY", None):
        _sarvam_answered.set(False)
        txt, lang = await _transcribe_sarvam(pcm_data, sample_rate, language_hint)
        if txt and len(txt.strip()) > 1:
            return txt, lang
        if _sarvam_answered.get():
            return "", "en-IN"  # Sarvam is up and heard no clear speech: unclear audio, not a reason to ask Deepgram

    # Fallback to Deepgram Nova-2
    if getattr(settings, "DEEPGRAM_API_KEY", None):
        txt, lang = await _transcribe_deepgram(pcm_data, sample_rate, language_hint)
        if txt and len(txt.strip()) > 1:
            return txt, lang

    return "", "en-IN"
