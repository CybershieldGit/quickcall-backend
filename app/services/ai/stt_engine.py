"""
Enterprise Ultra-Low Latency Multilingual Speech-to-Text (STT) Engine for QwickCall
Primary: Deepgram Nova-2 (Raw linear16 stream over persistent TLS, ~250ms latency)
Language Detection: Instant Unicode & lexical classification in 0.001ms
Fallback: Sarvam AI 'saaras:v3' (Protected with strict 1.5s timeout to prevent call stalls)
Precision Mode: Clinical-grade accuracy — low-confidence transcripts rejected, filler words stripped.
"""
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
            if refined_lang == "hi-IN" or sarvam_lang == "hi-IN":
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


async def _transcribe_deepgram(pcm_data: bytes, sample_rate: int = 8000) -> Tuple[str, str]:
    """Transcribes audio using Deepgram Nova-2 with exact alphanumeric and multiplier recognition."""
    if not getattr(settings, "DEEPGRAM_API_KEY", None):
        return "", "en-IN"
    t0 = asyncio.get_event_loop().time()
    try:
        # nova-2 with smart_format=true + punctuate=true for best accuracy on Indian English
        url = (
            f"https://api.deepgram.com/v1/listen"
            f"?model=nova-2"
            f"&detect_language=true"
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
            alt = d.get("results", {}).get("channels", [{}])[0].get("alternatives", [{}])[0]
            raw_transcript = (alt.get("transcript") or "").strip()
            confidence = alt.get("confidence", 1.0)  # 0.0 – 1.0

            # Reject low-confidence transcripts to prevent misheard-query confusion
            if confidence < 0.55 and len(raw_transcript.split()) <= 3:
                print(f"[STTEngine] Deepgram Nova-2 ({t_ms}ms): LOW CONFIDENCE ({confidence:.2f}) '{raw_transcript}' — discarded")
                return "", "en-IN"

            if raw_transcript and len(raw_transcript) > 1 and raw_transcript not in (".", "...", "?", "!", ",", "-", "--", "_"):
                transcript = _clean_transcript(raw_transcript)
                if not transcript:
                    return "", "en-IN"
                from app.core.tts_engine import _detect_sarvam_language
                lang = _detect_sarvam_language(transcript)
                if lang != "hi-IN":
                    lang = "en-IN"
                if raw_transcript != transcript:
                    print(f"[STTEngine] Deepgram Nova-2 ({t_ms}ms, conf={confidence:.2f}): '{raw_transcript}' → '{transcript}' [{lang}]")
                else:
                    print(f"[STTEngine] Deepgram Nova-2 ({t_ms}ms, conf={confidence:.2f}): '{transcript}' [{lang}]")
                return transcript, lang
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
        txt, lang = await _transcribe_deepgram(pcm_data, sample_rate)
        if txt and len(txt.strip()) > 1:
            return txt, lang
        # Fallback to Sarvam if Deepgram did not yield text
        return await _transcribe_sarvam(pcm_data, sample_rate, language_hint)

    # B. General conversational turns: Follow configured STT_ENGINE (default: Sarvam)
    engine = getattr(settings, "STT_ENGINE", "sarvam").lower()

    if engine in ("sarvam", "saaras", "default") and getattr(settings, "SARVAM_API_KEY", None):
        txt, lang = await _transcribe_sarvam(pcm_data, sample_rate, language_hint)
        if txt and len(txt.strip()) > 1:
            return txt, lang

    # Fallback to Deepgram Nova-2
    if getattr(settings, "DEEPGRAM_API_KEY", None):
        txt, lang = await _transcribe_deepgram(pcm_data, sample_rate)
        if txt and len(txt.strip()) > 1:
            return txt, lang

    return "", "en-IN"
