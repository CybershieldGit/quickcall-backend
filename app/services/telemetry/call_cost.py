"""
What one call costs us: Groq + Sarvam voice + Sarvam speech-to-text.
The server is our own and RP Digital calls are unlimited, so neither is counted.
Target: an AVERAGE of COST_TARGET_PER_MIN (+/- COST_TARGET_BAND) across calls. See scripts/cost_report.py.
"""
import math
import os
from typing import Any, Dict, Optional

TARGET = float(os.getenv("COST_TARGET_PER_MIN", "2.00"))
BAND = float(os.getenv("COST_TARGET_BAND", "0.20"))
USD_INR = float(os.getenv("COST_USD_INR", "90"))

# Provider list prices (checked 2026-12-11)
SARVAM_TTS_PER_CHAR = float(os.getenv("COST_SARVAM_TTS_PER_10K", "30")) / 10_000
SARVAM_STT_PER_SEC = float(os.getenv("COST_SARVAM_STT_PER_HOUR", "30")) / 3600
DEEPGRAM_TTS_PER_CHAR = 0.030 / 1000 * USD_INR
DEEPGRAM_STT_PER_SEC = 0.0043 / 60 * USD_INR
CARTESIA_TTS_PER_CHAR = 39.2 / 1_000_000 * USD_INR
GROQ_USD_PER_M = {"openai/gpt-oss-20b": (0.075, 0.30), "openai/gpt-oss-120b": (0.15, 0.60), "qwen/qwen3.8-27b": (0.80, 4.00)}
# Measured on a real Hinglish turn: 16,165 prompt characters = 3,625 tokens
PROMPT_CHARS_PER_TOKEN = 4.46
REPLY_CHARS_PER_TOKEN = 3.4
HIDDEN_REASONING_TOKENS = 35
SUMMARY_PROMPT_TOKENS = 400  # instructions of the end-of-call summary, on top of the transcript
SUMMARY_REPLY_TOKENS = 350


def meter_stt(session: Optional[Dict[str, Any]], pcm_bytes: int, sample_rate: int = 8000):
    """Counts every upload to speech-to-text, including early ones thrown away because the caller kept talking."""
    if session is not None:
        session["stt_billed_seconds"] = session.get("stt_billed_seconds", 0) + math.ceil(pcm_bytes / 2 / sample_rate)


def meter_llm(session: Optional[Dict[str, Any]], model: str, prompt_chars: int, reply_chars: int):
    if session is None:
        return
    usd_in, usd_out = GROQ_USD_PER_M.get(model, (0.15, 0.60))
    tokens_in = prompt_chars / PROMPT_CHARS_PER_TOKEN
    tokens_out = reply_chars / REPLY_CHARS_PER_TOKEN + HIDDEN_REASONING_TOKENS
    session["llm_tokens_in"] = session.get("llm_tokens_in", 0) + int(tokens_in)
    session["llm_tokens_out"] = session.get("llm_tokens_out", 0) + int(tokens_out)
    session["llm_cost_inr"] = session.get("llm_cost_inr", 0.0) + (tokens_in * usd_in + tokens_out * usd_out) / 1e6 * USD_INR


def tts_rate(voice_engine: str) -> float:
    e = (voice_engine or "").lower()
    if e.startswith("edge") or e in ("edgetts", "microsoft"):
        return 0.0
    return {"deepgram": DEEPGRAM_TTS_PER_CHAR, "cartesia": CARTESIA_TTS_PER_CHAR}.get(e, SARVAM_TTS_PER_CHAR)


def voice_engine_for(session: Dict[str, Any]) -> str:
    """The voice provider this call really used: the agent's own voice, else the platform default."""
    from app.config import settings
    from app.services.ai.tts_engine import cartesia_primary, resolve_agent_voice
    own = resolve_agent_voice((session.get("config") or {}).get("voice_id"))
    if cartesia_primary() and (not own or own[0] in ("edge", "cartesia")):
        return "cartesia"
    return own[0] if own else getattr(settings, "TTS_ENGINE", "sarvam").lower()


def compute(session: Dict[str, Any], duration_s: float, agent_chars: int, caller_chars: int, caller_turns: int,
            voice_engine: str, stt_engine: str = "sarvam") -> Dict[str, Any]:
    """Cost of one finished call. Uses what was metered live; estimates from the transcript only if nothing was."""
    metered = "tts_characters" in session
    billed_chars = int(session.get("tts_billable_characters", 0)) if metered else agent_chars
    stt_s = session.get("stt_billed_seconds") or session.get("stt_audio_seconds")
    if not stt_s:
        stt_s = min(duration_s * 0.5, caller_turns * 3.5)
    tts = billed_chars * tts_rate(voice_engine)
    stt = stt_s * (DEEPGRAM_STT_PER_SEC if stt_engine == "deepgram" else SARVAM_STT_PER_SEC)
    summary_in = SUMMARY_PROMPT_TOKENS + (agent_chars + caller_chars) / PROMPT_CHARS_PER_TOKEN
    usd_in, usd_out = GROQ_USD_PER_M["openai/gpt-oss-20b"]
    groq = session.get("llm_cost_inr", 0.0) + (summary_in * usd_in + SUMMARY_REPLY_TOKENS * usd_out) / 1e6 * USD_INR
    total = tts + stt + groq
    return {"tts": round(tts, 4), "stt": round(stt, 4), "groq": round(groq, 4), "total": round(total, 4),
            "per_min": round(total / (duration_s / 60), 2) if duration_s > 0 else 0.0,
            "tts_billed_chars": billed_chars, "tts_cached_chars": max(0, agent_chars - billed_chars), "stt_seconds": round(stt_s, 1),
            "llm_tokens": int(session.get("llm_tokens_in", 0) + session.get("llm_tokens_out", 0)), "voice_engine": voice_engine}


def verdict(per_min: float) -> str:
    if per_min > TARGET + BAND:
        return "ABOVE the target range"
    return "below the target range" if per_min < TARGET - BAND else "on target"
