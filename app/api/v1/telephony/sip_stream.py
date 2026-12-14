"""
Asterisk WebRTC / SIP Audio Stream Router for QwickCall
Implements:
- Full-Duplex 16-bit Linear PCM audio streaming over WebSocket
- Sub-second speech turnaround (< 800ms) with Deepgram Nova + Groq LLM + Sarvam AI / Deepgram Aura TTS
- Voice Activity Detection (VAD) with instant barge-in interruption
- PostgreSQL call session, duration, transcript, and summary telemetry
"""
import asyncio
import base64
import json
import time
import traceback
import httpx
from app.services.ai.stt_engine import prewarm_active_stt
from collections import deque
from typing import Optional, Dict, Any, List, Tuple
from urllib.parse import parse_qs

from app.core.audio_utils import pcm_rms, OfficeAcousticsFilter

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from app.config import settings
from fastapi import Depends
from app.core.auth import verify_internal_bridge_token, get_current_admin
from app.core.tenant_service import resolve_tenant_from_did, resolve_did_route, load_tenant_config
from app.core.voice_agent import (
    VoiceAgent, SESSIONS, _log_call_end, generate_executive_summary
)
from app.core.tts_engine import (
    chunk_pcm_audio, stream_synthesize_pcm, clean_text_for_speech, is_tts_cached
)
from app.core.fillers import (
    should_use_filler, get_conversational_filler, strip_duplicate_filler
)
from app.core.stt_engine import transcribe_pcm
from app.db.session import sync_engine
from sqlalchemy import text as sql_text
from app.services.voice_agent.turn_taking import TurnDetector, SpeculativeTranscriber, UnclearAudioPolicy, BargeInDetector, tail_frames as _tail_frames

router = APIRouter(tags=["Asterisk WebRTC SIP Stream"])

# Audio & VAD configuration (8000Hz, 16-bit mono Linear PCM)
FRAME_SIZE_BYTES = 320             # 20ms frame of 8kHz 16-bit PCM (160 samples * 2 bytes)
OUTBOUND_CHUNK_BYTES = 640         # 40ms chunk
VAD_ENERGY_THRESHOLD = int(getattr(settings, "VAD_ENERGY_THRESHOLD", 600))         # Calibrated for human speech (>600 RMS) above telephony line noise (~200-400 RMS)

# Barge-In (Interruption) configuration while AI is speaking
# Calibrated: human speech (>=800 RMS sustained for ~80ms), rejects background hiss/line noise & acoustic echo
ENABLE_BARGE_IN = getattr(settings, "ENABLE_BARGE_IN", True)
BARGE_IN_ENERGY_THRESHOLD = int(getattr(settings, "BARGE_IN_ENERGY_THRESHOLD", 800))
BARGE_IN_SPEECH_TRIGGER_FRAMES = int(getattr(settings, "BARGE_IN_SPEECH_TRIGGER_FRAMES", 4))   # ~80ms (4 * 20ms) of human speech to interrupt AI playback
BARGE_IN_IMMUNITY_SECONDS = float(getattr(settings, "BARGE_IN_IMMUNITY_SECONDS", 0.8))        # 0.8s protects initial onset from self-echo

_HTTP_CLIENT: Optional[httpx.AsyncClient] = None

def _get_http_client() -> httpx.AsyncClient:
    global _HTTP_CLIENT
    if _HTTP_CLIENT is None or _HTTP_CLIENT.is_closed:
        _HTTP_CLIENT = httpx.AsyncClient(
            timeout=httpx.Timeout(4.0, connect=1.5),
            limits=httpx.Limits(max_keepalive_connections=25, max_connections=50, keepalive_expiry=15.0)
        )
    return _HTTP_CLIENT


async def transcribe_audio_pcm(pcm_data: bytes, sample_rate: int = 8000, language_hint: Optional[str] = None, is_dictating: bool = False) -> Tuple[str, str]:
    """Fast multilingual transcription (Deepgram Nova-2 prioritized for alphanumeric dictation, Sarvam saaras:v3 for conversational speech)."""
    return await transcribe_pcm(pcm_data, sample_rate=sample_rate, language_hint=language_hint, is_dictating=is_dictating)


async def warmup_sip_stt():
    """Pre-warms persistent TLS socket to Deepgram STT for SIP calls."""
    if not settings.DEEPGRAM_API_KEY:
        return
    try:
        client = _get_http_client()
        headers = {
            "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
            "Content-Type": "audio/raw"
        }
        url = "https://api.deepgram.com/v1/listen?model=nova-2&language=en&encoding=linear16&sample_rate=8000"
        await client.post(url, headers=headers, content=b"\x00\x00" * 160)
    except Exception:
        pass


async def keepalive_ping_sip_stt():
    """Background heartbeat ping to keep SIP Deepgram STT TLS connection hot."""
    if not settings.DEEPGRAM_API_KEY:
        return
    try:
        client = _get_http_client()
        headers = {"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"}
        await client.head("https://api.deepgram.com/v1/projects", headers=headers)
    except Exception:
        pass


@router.websocket("/sip/stream")
async def sip_webrtc_stream_handler(websocket: WebSocket):
    """
    Full-duplex WebSocket handler for Asterisk WebRTC SIP audio stream.
    Receives caller audio, runs VAD & Deepgram STT, generates response with VoiceAgent,
    and streams synthesized speech back to the caller in real-time.
    """
    query_params = parse_qs(str(websocket.url.query))
    # Loopback bridge only: the in-process SIP client presents an HMAC-derived token
    if not verify_internal_bridge_token(query_params.get("bridge_token", [""])[0]):
        await websocket.close(code=1008, reason="Invalid bridge token")
        return
    await websocket.accept()
    print("[SIPStream] Client WebSocket connected.")
    sip_call_start = time.perf_counter()

    url_call_id = query_params.get("call_id", [""])[0]
    url_caller = query_params.get("caller", [""])[0] or "unknown"
    url_called = query_params.get("called", [""])[0] or ""
    url_tenant = query_params.get("tenant_id", [""])[0] or ""

    stream_id = f"sip_stream_{asyncio.get_event_loop().time()}"
    call_id: str = url_call_id or f"sip_{asyncio.get_event_loop().time()}"
    caller_phone: str = url_caller
    called_phone: str = url_called
    # DID lookup hits the DB (unknown numbers aren't cached): off the event loop so other live calls keep their audio
    tid, aid = await asyncio.to_thread(resolve_did_route, called_phone or caller_phone)
    tenant_id: str = url_tenant or tid
    agent_id: Optional[str] = aid
    agent: Optional[VoiceAgent] = None

    # State tracking
    is_speaking: bool = False
    is_processing: bool = False
    playback_generation: int = 0
    playback_task: Optional[asyncio.Future[Any]] = None
    turn_task: Optional[asyncio.Task] = None
    call_connect_time: float = asyncio.get_event_loop().time()

    # VAD & Turn state
    speaking_start_time: float = 0.0
    counted_call: bool = False  # registered against the client's simultaneous-call limit

    # Barge-In rolling window & speech detection (~700ms audio buffer to capture first words of interruption)
    recent_audio_frames: deque = deque(maxlen=35)

    async def send_media_msg(chunk: bytes):
        """Direct, zero-overhead outbound telephony audio chunk sender."""
        if not chunk:
            return
        try:
            payload = base64.b64encode(chunk).decode("utf-8")
            await websocket.send_text(json.dumps({
                "event": "media",
                "media": {"payload": payload}
            }))
        except (WebSocketDisconnect, RuntimeError):
            pass
        except Exception as e:
            print(f"[SIPStream] Error sending media chunk: {e}")

    async def clear_playback():
        """Clears playback queue immediately for instant barge-in."""
        nonlocal is_speaking, is_processing, playback_generation, playback_task, turn_task
        is_speaking = False
        is_processing = False
        playback_generation += 1
        if playback_task and not playback_task.done():
            playback_task.cancel()
        if turn_task and not turn_task.done():
            turn_task.cancel()
        try:
            await websocket.send_text(json.dumps({"event": "clear"}))
        except Exception:
            pass

    async def speak_text(text: str, is_final: bool = False, is_escalation: bool = False, esc_num: str = ""):
        """Synthesizes text via Sarvam AI / Deepgram Aura and streams chunks to caller."""
        nonlocal playback_generation, playback_task, is_speaking, is_processing, speaking_start_time
        playback_generation += 1
        current_gen = playback_generation
        is_speaking = True
        is_processing = False
        speaking_start_time = asyncio.get_event_loop().time()
        _loop = asyncio.get_event_loop()

        clean_text = clean_text_for_speech(text)
        active_lang = agent.session.get("language") if agent and hasattr(agent, "session") else None
        cached = is_tts_cached(clean_text, target_sample_rate=8000, language_code=active_lang,
                               voice_id=(getattr(agent, "config", None) or {}).get("voice_id"))
        if call_id in SESSIONS:
            sess_data = SESSIONS[call_id]
            sess_data["tts_characters"] = sess_data.get("tts_characters", 0) + len(clean_text)
            if cached:
                sess_data["tts_cached_characters"] = sess_data.get("tts_cached_characters", 0) + len(clean_text)
            else:
                sess_data["tts_billable_characters"] = sess_data.get("tts_billable_characters", 0) + len(clean_text)
            SESSIONS[call_id] = sess_data
        print(f"[SIPStream] Synthesizing speech ({len(clean_text)} chars, cached={cached}, lang={active_lang}): '{clean_text[:60]}...'")
        pacing_t0 = None
        chunk_idx = 0
        try:
            async for chunk in stream_synthesize_pcm(clean_text, target_sample_rate=8000, language_code=active_lang,
                                                   voice_id=(getattr(agent, "config", None) or {}).get("voice_id")):
                if current_gen != playback_generation:
                    break
                chunk_idx += 1
                if chunk_idx == 1:
                    is_speaking = True
                    is_processing = False
                    speaking_start_time = asyncio.get_event_loop().time()
                await send_media_msg(chunk)
                # Real-time pacing, fixed 200 ms lead (see process_caller_turn._pace)
                now = time.perf_counter()
                if pacing_t0 is None or pacing_t0 + (chunk_idx - 1) * 0.040 < now:
                    pacing_t0 = now - (chunk_idx - 1) * 0.040
                delay = pacing_t0 + (chunk_idx - 1) * 0.040 - 0.20 - now
                await asyncio.sleep(delay if delay > 0.001 else 0)
        except asyncio.CancelledError:
            print(f"[SIPStream] Speech playback cancelled by barge-in")
        except Exception as e:
            print(f"[SIPStream] Error in speech playback: {e}")
        finally:
            is_processing = False
            if current_gen == playback_generation:
                # Keep is_speaking True for 400ms hangover to let final WebRTC frames play out cleanly
                await asyncio.sleep(0.4)
                if current_gen == playback_generation:
                    is_speaking = False

        if is_escalation and esc_num and current_gen == playback_generation:
            print(f"[SIPStream] 📞 Signaling transfer to {esc_num} for call {call_id}...")
            try:
                await websocket.send_text(json.dumps({
                    "event": "transfer",
                    "target_number": esc_num
                }))
            except Exception as te:
                print(f"[SIPStream] Error signaling transfer: {te}")

        if is_final and current_gen == playback_generation:
            try:
                await websocket.send_text(json.dumps({"event": "hangup"}))
            except Exception:
                pass
            await asyncio.sleep(1.5)
            try:
                await websocket.close(code=1000, reason="Completed normally")
            except Exception:
                pass

    async def process_caller_turn(caller_text: str, eot_time: Optional[float] = None, marks: Optional[Dict[str, float]] = None):
        """
        Pipelined sentence-streaming processing for sub-400ms turnaround time:
        - 0ms instant conversational filler playback (if applicable)
        - Groq sentence-level streaming generator (first sentence in ~180ms)
        - Concurrent TTS synthesis per sentence
        - Immediate audio streaming to Asterisk/SIP caller
        """
        nonlocal agent, is_speaking, is_processing, playback_task, playback_generation, speaking_start_time
        if not agent or not caller_text.strip():
            return
        print(f"[SIPStream] Caller Said: '{caller_text}'")

        playback_generation += 1
        current_gen = playback_generation
        is_speaking = False
        is_processing = True
        marks = marks if marks is not None else {}
        _loop = asyncio.get_event_loop()

        filler_info = None
        if should_use_filler(caller_text, getattr(agent, "session", None)):
            # Intent matching runs an embedding model (CPU): off the event loop so other calls' audio isn't stalled
            filler_info = await asyncio.to_thread(get_conversational_filler, caller_text, getattr(agent, "session", None),
                                                  voice_id=(getattr(agent, "config", None) or {}).get("voice_id"))

        has_filler = bool(filler_info)
        filler_word = filler_info[0] if filler_info else None
        filler_chunks = filler_info[1] if filler_info else []

        if has_filler:
            print(f"[SIPStream] ⚡ Immediate conversational filler triggered: '{filler_word}' ({len(filler_chunks)} chunks, 0ms latency)")
            if call_id in SESSIONS and filler_word:
                sess_data = SESSIONS[call_id]
                sess_data["tts_characters"] = sess_data.get("tts_characters", 0) + len(filler_word)
                sess_data["tts_cached_characters"] = sess_data.get("tts_cached_characters", 0) + len(filler_word)
                SESSIONS[call_id] = sess_data

        # Master queue receives ordered sentence queues
        sentence_master_queue: asyncio.Queue = asyncio.Queue()
        tts_workers = []

        # If filler chunks exist, insert them as the first queue
        if filler_chunks:
            filler_q = asyncio.Queue()
            for chunk in filler_chunks:
                await filler_q.put(chunk)
            # 120ms breathing pause between filler and answer
            for _ in range(3):
                await filler_q.put(b"\x00" * 640)
            await filler_q.put(None)
            await sentence_master_queue.put(filler_q)

        async def _synth_sentence_worker(s_text: str, is_final: bool, s_queue: asyncio.Queue, is_escalation: bool = False,
                                         esc_num: str = "", prev_started: Optional[asyncio.Event] = None,
                                         my_started: Optional[asyncio.Event] = None):
            try:
                # Start after the previous sentence has begun producing audio: launching every sentence at once made
                # them compete at the TTS provider, and the FIRST sentence (the one the caller is waiting on) could
                # finish last. The next sentence is still prefetched long before it's needed.
                if prev_started is not None:
                    try:
                        await asyncio.wait_for(prev_started.wait(), timeout=2.0)
                    except asyncio.TimeoutError:
                        pass
                if current_gen != playback_generation:
                    return
                clean_s = clean_text_for_speech(s_text)
                if not clean_s:
                    return
                active_lang = agent.session.get("language") if agent and hasattr(agent, "session") else None
                cached = is_tts_cached(clean_s, target_sample_rate=8000, language_code=active_lang,
                               voice_id=(getattr(agent, "config", None) or {}).get("voice_id"))
                if call_id in SESSIONS:
                    sess_data = SESSIONS[call_id]
                    sess_data["tts_characters"] = sess_data.get("tts_characters", 0) + len(clean_s)
                    if cached:
                        sess_data["tts_cached_characters"] = sess_data.get("tts_cached_characters", 0) + len(clean_s)
                    else:
                        sess_data["tts_billable_characters"] = sess_data.get("tts_billable_characters", 0) + len(clean_s)
                    SESSIONS[call_id] = sess_data
                print(f"[SIPStream] Synthesizing sentence ({len(clean_s)} chars, cached={cached}, lang={active_lang}): '{clean_s[:50]}...'")
                async for chunk in stream_synthesize_pcm(clean_s, target_sample_rate=8000, language_code=active_lang,
                                                   voice_id=(getattr(agent, "config", None) or {}).get("voice_id")):
                    if current_gen != playback_generation:
                        break
                    if my_started is not None and not my_started.is_set():
                        my_started.set()
                        marks.setdefault("tts", _loop.time())  # sentence 1 starts first (ordered synthesis)
                    await s_queue.put(chunk)
                await s_queue.put(("end", is_final, is_escalation, esc_num))
            except Exception as e:
                print(f"[SIPStream] Sentence synth error on '{s_text[:20]}': {e}")
                if is_escalation and current_gen == playback_generation:
                    await s_queue.put(("end", is_final, True, esc_num))
            finally:
                if my_started is not None:
                    my_started.set()
                await s_queue.put(None)

        async def producer():
            if not agent:
                return
            sentence_count = 0
            prev_started: Optional[asyncio.Event] = None
            try:
                async for item in agent.stream_turn(caller_text, has_filler=has_filler):
                    if current_gen != playback_generation:
                        break
                    sentence, is_final, state, escalate, esc_num = item
                    if not sentence or not sentence.strip():
                        continue
                    sentence_count += 1
                    marks.setdefault("llm", _loop.time())
                    s_queue = asyncio.Queue()
                    await sentence_master_queue.put(s_queue)
                    my_started = asyncio.Event()
                    w_task = asyncio.create_task(_synth_sentence_worker(
                        sentence, is_final, s_queue, is_escalation=escalate, esc_num=esc_num,
                        prev_started=prev_started, my_started=my_started))
                    prev_started = my_started
                    tts_workers.append(w_task)
                if tts_workers:
                    await asyncio.gather(*tts_workers, return_exceptions=True)

                # If this turn asked for email/details with a beep, append the audible beep tone
                if agent and hasattr(agent, "session") and agent.session.get("play_beep") and current_gen == playback_generation:
                    agent.session["play_beep"] = False
                    from app.core.audio_utils import get_beep_audio_8k
                    beep_queue = asyncio.Queue()
                    await sentence_master_queue.put(beep_queue)
                    await beep_queue.put(get_beep_audio_8k())
                    await beep_queue.put(None)
            except Exception as e:
                print(f"[SIPStream Producer Error] {e}")
            finally:
                # Fail-safe check: If no sentences were queued (e.g. LLM timeout or error), play graceful transfer apology
                if sentence_count == 0 and current_gen == playback_generation:
                    try:
                        from app.core.tts_engine import get_graceful_transfer_message
                        from app.core.tenant_service import get_tenant_escalation_target
                        active_lang = agent.session.get("language", "hi-IN") if agent and hasattr(agent, "session") else "hi-IN"
                        esc_num, _ = get_tenant_escalation_target(tenant_id, caller_text)
                        fallback_msg = get_graceful_transfer_message(active_lang)
                        print(f"[SIPStream] 🛡️ Fail-safe activated: Zero sentences produced -> Queueing graceful apology and escalation to {esc_num}")

                        s_queue = asyncio.Queue()
                        await sentence_master_queue.put(s_queue)
                        sentence_count += 1
                        fb_task = asyncio.create_task(_synth_sentence_worker(fallback_msg, False, s_queue, is_escalation=True, esc_num=esc_num))
                        tts_workers.append(fb_task)
                        await fb_task
                    except Exception as fe:
                        print(f"[SIPStream] Error during fail-safe synthesis: {fe}")

                for w in tts_workers:
                    if not w.done():
                        w.cancel()
                await sentence_master_queue.put(None)

        async def consumer():
            nonlocal is_speaking, is_processing, speaking_start_time
            is_final_call = False
            is_escalate_call = False
            escalate_target_number = ""
            chunk_idx = 0
            pacing_t0: Optional[float] = None
            LEAD_S = 0.20  # stay exactly this far ahead of real-time playback in the WebRTC track queue

            async def _pace(idx: int):
                # Real-time pacing with a fixed lead. The old 38 ms-per-40 ms-chunk clock ran 5% fast, so the bridge
                # queue grew (~0.5 s after a 10 s reply) and "agent finished speaking" fired while audio was still
                # queued: caller speech in that tail wasn't treated as barge-in and agent echo could open a turn.
                nonlocal pacing_t0
                now = time.perf_counter()
                if pacing_t0 is None or (pacing_t0 + (idx - 1) * 0.040) < now:
                    # Start, or the queue ran dry (e.g. next sentence's TTS arrived late): re-anchor so this chunk
                    # plays now and the next ~200 ms go out immediately to rebuild the lead, instead of bursting
                    # everything we "fell behind" by into the queue.
                    pacing_t0 = now - (idx - 1) * 0.040
                target_t = pacing_t0 + (idx - 1) * 0.040 - LEAD_S
                delay = target_t - now
                await asyncio.sleep(delay if delay > 0.001 else 0)

            try:
                while True:
                    if current_gen != playback_generation:
                        break
                    s_queue = await sentence_master_queue.get()
                    if s_queue is None:
                        break
                    while True:
                        if current_gen != playback_generation:
                            break
                        item = await s_queue.get()
                        if item is None:
                            break
                        if isinstance(item, tuple) and item[0] == "end":
                            if item[1]:
                                is_final_call = True
                            if len(item) > 2 and item[2]:
                                is_escalate_call = True
                                escalate_target_number = item[3]
                            continue
                        if isinstance(item, bytes):
                            chunk_idx += 1
                            if not is_speaking:
                                is_speaking = True
                                is_processing = False
                                speaking_start_time = asyncio.get_event_loop().time()
                                if eot_time:
                                    # One line per turn, split by stage (all relative to the end-of-turn decision)
                                    t_out = speaking_start_time
                                    def _d(a, b):
                                        return f"{(marks[b] - marks[a]) * 1000:.0f}" if a in marks and b in marks else "-"
                                    marks["eot"], marks["out"] = eot_time, t_out
                                    gap_ms = (t_out - eot_time) * 1000
                                    print(f"[SIPStream] ⏱️ Turn latency: caller silence {detector.end_silence_ms}ms (VAD) + "
                                          f"STT wait {_d('eot', 'stt')}ms + LLM 1st sentence {_d('stt', 'llm')}ms + "
                                          f"TTS 1st audio {_d('llm', 'tts')}ms + send {_d('tts', 'out')}ms = "
                                          f"{gap_ms + detector.end_silence_ms:.0f}ms after caller stopped talking")
                            await send_media_msg(item)
                            await _pace(chunk_idx)

                    # Natural inter-sentence conversational breathing pause (~200ms)
                    if chunk_idx > 0 and not is_final_call and not is_escalate_call and current_gen == playback_generation:
                        for _ in range(5):
                            if current_gen != playback_generation:
                                break
                            chunk_idx += 1
                            await send_media_msg(b"\x00" * 640)
                            await _pace(chunk_idx)
            except Exception as e:
                print(f"[SIPStream Consumer Error] {e}")
            finally:
                is_processing = False
                if current_gen == playback_generation:
                    # Hangover guard: Keep is_speaking=True for 400ms after the last chunk
                    # to ensure Asterisk WebRTC track completely plays out the last word without self-barge-in!
                    await asyncio.sleep(0.4)
                    if current_gen == playback_generation:
                        is_speaking = False
                if is_escalate_call and current_gen == playback_generation:
                    print(f"[SIPStream] 📞 Escalation transfer triggered for call {call_id} -> Target: {escalate_target_number}")
                    try:
                        await websocket.send_text(json.dumps({
                            "event": "transfer",
                            "target_number": escalate_target_number
                        }))
                    except Exception as e:
                        print(f"[SIPStream] Error signaling transfer to telephony client: {e}")
                if is_final_call and current_gen == playback_generation:
                    print(f"[SIPStream] 📴 Final farewell playback completed for call {call_id}. Signaling hangup to telephony client...")
                    try:
                        await websocket.send_text(json.dumps({"event": "hangup"}))
                    except Exception:
                        pass
                    # Allow 1.5s for audio queue in sip_client to completely play out to caller before closing websocket
                    await asyncio.sleep(1.5)
                    try:
                        await websocket.close(code=1000, reason="Completed normally")
                    except Exception:
                        pass

        producer_task = asyncio.create_task(producer())
        consumer_task = asyncio.create_task(consumer())
        playback_task = asyncio.gather(producer_task, consumer_task, return_exceptions=True)
        try:
            await playback_task
        except asyncio.CancelledError:
            pass

    # ---------------- Turn taking (shared module) ----------------
    detector = TurnDetector()
    barge_in = BargeInDetector(trigger_ms=BARGE_IN_SPEECH_TRIGGER_FRAMES * 20)  # setting is in 20 ms frames
    thinking_barge_in = BargeInDetector(trigger_ms=160)
    unclear_policy = UnclearAudioPolicy()
    pending_turn_audio: bytes = b""  # caller audio whose transcript hasn't reached the agent yet

    async def _stt_for_turn(audio: bytes, dictating: bool):
        lang_hint = agent.session.get("language", "en-IN") if agent and getattr(agent, "session", None) else "en-IN"
        from app.services.telemetry.call_cost import meter_stt
        meter_stt(SESSIONS.get(call_id), len(audio))
        return await transcribe_audio_pcm(audio, sample_rate=8000, language_hint=lang_hint, is_dictating=dictating)

    live_stt = {"call": None}  # this call's live STT connection, reused turn to turn

    def _live_for_turn():
        from app.services.ai.stt_streaming import DeepgramLiveCall, streaming_enabled
        if not streaming_enabled():
            return None
        lang_hint = agent.session.get("language", "en-IN") if agent and getattr(agent, "session", None) else "en-IN"
        cur = live_stt["call"]
        if cur is None or not cur.usable or not cur.matches(lang_hint):
            if cur is not None:
                cur.close()
            cur = live_stt["call"] = DeepgramLiveCall(lang_hint, sample_rate=8000)
        return cur

    def _close_live_stt():
        if live_stt["call"] is not None:
            live_stt["call"].close()
            live_stt["call"] = None

    speculative = SpeculativeTranscriber(_stt_for_turn, live_factory=_live_for_turn)

    def _apply_caller_language(user_text: str, detected_lang: str):
        if not (agent and getattr(agent, "session", None)):
            return
        from app.core.voice_agent import detect_language_switch_intent
        switch_intent = detect_language_switch_intent(user_text, tenant_id=agent.tenant_id, config=agent.config)
        if switch_intent:
            agent.session["language"] = switch_intent[0]
        elif detected_lang:
            neutral_words = {"hello", "hi", "hey", "ok", "okay", "yes", "yeah", "yep", "hmm", "haan", "ji"}
            if not (user_text.lower().strip(" .!?") in neutral_words and agent.session.get("language")):
                agent.session["language"] = detected_lang
        elif not agent.session.get("language"):
            agent.session["language"] = "en-IN"

    async def handle_end_of_turn(audio: bytes, speculation_valid: bool, dictating: bool, eot_time: float):
        """Runs as a task so the media loop keeps reading audio (STT used to be awaited inline)."""
        nonlocal is_processing, pending_turn_audio
        t0 = time.perf_counter()
        user_text, detected_lang = await speculative.finalize(audio, speculation_valid, dictating)
        stt_ms = (time.perf_counter() - t0) * 1000
        audio_ms = len(audio) // 16
        if call_id in SESSIONS:
            sess_data = SESSIONS[call_id]
            sess_data["stt_audio_seconds"] = sess_data.get("stt_audio_seconds", 0.0) + audio_ms / 1000.0
            if user_text:
                sess_data["stt_characters"] = sess_data.get("stt_characters", 0) + len(user_text)
            SESSIONS[call_id] = sess_data

        if not user_text or len(user_text.strip()) <= 1:
            pending_turn_audio = b""
            active_lang = agent.session.get("language", "en-IN") if agent and getattr(agent, "session", None) else "en-IN"
            from app.core.tenant_service import get_tenant_escalation_target
            esc_num, _ = get_tenant_escalation_target(tenant_id)
            from app.services.tenant.entitlements import feature_enabled
            action = unclear_policy.on_unclear(audio_ms, can_escalate=bool(esc_num) and feature_enabled(tenant_id, "human_transfer"))
            if action != "ignore" and agent and getattr(agent, "session", None) is not None:
                streak = int(agent.session.get("unclear_streak", 0)) + 1
                agent.session["unclear_streak"] = streak
                if action == "reprompt" and streak >= 2:
                    action = "reprompt_again"  # the previous turn was already unclear: noisy-place message
            print(f"[SIPStream] Unclear caller audio ({audio_ms}ms, stt {stt_ms:.0f}ms) -> {action}")
            is_processing = False
            from app.core.tts_engine import get_inaudible_prompt_message, get_still_unclear_message, get_graceful_transfer_message
            if action == "reprompt":
                await speak_text(get_inaudible_prompt_message(active_lang))
            elif action == "reprompt_again":
                await speak_text(get_still_unclear_message(active_lang))
            elif action == "escalate":
                await speak_text(get_graceful_transfer_message(active_lang), is_escalation=True, esc_num=esc_num)
            return

        unclear_policy.on_clear()
        pending_turn_audio = b""
        _apply_caller_language(user_text, detected_lang)
        reused = "speculative" if speculation_valid and stt_ms < 50 else "fresh"
        print(f"[SIPStream] 🎙️ Caller ({audio_ms}ms audio, STT wait {stt_ms:.0f}ms {reused}): '{user_text}' "
              f"[{detected_lang} -> {agent.session.get('language') if agent else '-'}]")
        await process_caller_turn(user_text, eot_time=eot_time, marks={"stt": asyncio.get_event_loop().time()})

    max_call_sec: float = float(settings.MAX_CALL_DURATION_SECONDS)

    # Main WebSocket Loop
    try:
        while True:
            message = await websocket.receive_text()
            if time.perf_counter() - sip_call_start > max_call_sec:
                print(f"[SIPStream] ⏱️ Call {call_id} hit prepaid balance/duration limit ({max_call_sec}s); hanging up.")
                await websocket.close(code=1000, reason="Prepaid balance or duration limit reached")
                break
            try:
                data = json.loads(message)
            except (json.JSONDecodeError, TypeError) as jde:
                print(f"[SIPStream] Skipping malformed non-JSON frame: {jde}")
                continue
            if not isinstance(data, dict):  # e.g. "null" or a bare list: skip it instead of dropping the call
                continue
            event = data.get("event")

            # 1. START EVENT (Call Connected)
            if event == "start":
                caller_phone = data.get("caller") or caller_phone
                called_phone = data.get("called") or called_phone
                call_id = data.get("call_id") or call_id
                
                tid, aid = await asyncio.to_thread(resolve_did_route, called_phone) if called_phone else ("", None)
                if not tid and caller_phone:
                    tid, aid = await asyncio.to_thread(resolve_did_route, caller_phone)
                
                if not tid and call_id:
                    def _lookup_call_route(cid: str):
                        with sync_engine.connect() as conn:
                            return conn.execute(sql_text("SELECT tenant_id, agent_id FROM calls WHERE call_id = :cid"), {"cid": cid}).fetchone()
                    try:
                        db_row = await asyncio.to_thread(_lookup_call_route, call_id)
                        if db_row and db_row[0]:
                            tid = db_row[0]
                            aid = aid or db_row[1]
                    except Exception:
                        pass

                # Unknown DID: resolve_did_route already fell back to DEFAULT_TENANT_ID; if that's unset the call is
                # refused by the wallet check below instead of being billed to an arbitrary (pilot) tenant.
                tenant_id = data.get("tenant_id") or tenant_id or tid or settings.DEFAULT_TENANT_ID
                if not tenant_id:
                    print(f"[SIPStream] ⚠️ No tenant owns dialed number {called_phone!r} and DEFAULT_TENANT_ID is unset; refusing call {call_id}")
                agent_id = data.get("agent_id") or agent_id or aid
                call_connect_time = asyncio.get_event_loop().time()

                print(f"[SIPStream] Call Started: call_id={call_id}, caller={caller_phone}, called={called_phone}, tenant={tenant_id}, agent={agent_id}")

                # Financial Guardrail: Verify prepaid wallet balance before processing call
                from app.services.tenant.tenant_service import check_tenant_wallet_balance
                bal_ok, curr_bal, bal_msg = await asyncio.to_thread(check_tenant_wallet_balance, tenant_id, 10.0)
                if not bal_ok:
                    print(f"[SIPStream] 🛑 Inbound SIP call rejected for {tenant_id}: {bal_msg}")
                    rejection_msg = "Sorry, this line isn't able to take calls right now. Please try again a little later. Thank you!"
                    # Awaited: as a background task it was cancelled by the cleanup below before a word was played
                    await speak_text(rejection_msg, is_final=True)
                    break

                # Plan entitlements: inbound AI enabled, and the client's simultaneous-call limit
                from app.services.tenant import entitlements as ent
                await asyncio.to_thread(ent.get_entitlements, tenant_id)  # warm cache off the event loop
                if not str(call_id).startswith("sip_out_") and not ent.feature_enabled(tenant_id, "inbound_calls"):
                    print(f"[SIPStream] 🛑 Inbound AI calls not enabled for {tenant_id}")
                    await speak_text("Sorry, this line isn't able to take calls right now. Please try again later. Thank you!", is_final=True)
                    break
                if not ent.call_started(tenant_id, call_id):
                    print(f"[SIPStream] 🛑 {tenant_id} is at its simultaneous-call limit; declining {call_id}")
                    await speak_text("Sorry, all our lines are busy right now. Please call back in a few minutes. Thank you!", is_final=True)
                    break
                counted_call = True

                # Dynamic maximum duration bounded by prepaid balance (assuming max retail rate ~₹5/min)
                max_call_sec = min(float(settings.MAX_CALL_DURATION_SECONDS), max(60.0, (curr_bal / 5.0) * 60.0))

                # DB-backed setup runs in a worker thread: on the event loop it stalled every live call's audio.
                agent = await asyncio.to_thread(VoiceAgent, call_id=call_id, tenant_id=tenant_id, caller_number=caller_phone, agent_id=agent_id)
                # Pre-warm tenant knowledge in RAM so Turn 1 has 0ms lookup latency
                from app.core import rag_engine
                await asyncio.to_thread(rag_engine.get_tenant_knowledge_text, tenant_id)
                greeting = agent.get_greeting()
                speculative.prepare_live()  # streaming STT connects while the greeting plays
                playback_task = asyncio.create_task(speak_text(greeting))

            # 2. TRANSFER FAILED EVENT (Asterisk trunk could not bridge to senior counselor)
            elif event == "transfer_failed":
                print(f"[SIPStream] ⚠️ Transfer failed on Asterisk gateway for call {call_id}. Initiating graceful apology and continuing call...")
                active_lang = agent.session.get("language", "hi-IN") if agent and hasattr(agent, "session") and agent.session else "hi-IN"
                if active_lang.startswith("en"):
                    apology = (
                        "Ah, I'm sorry, it looks like our counselors are all on other calls right now. "
                        "I've put you down for a priority callback on this number, so someone will call you shortly. "
                        "In the meantime, I'm happy to keep helping. What else would you like to know?"
                    )
                else:
                    apology = (
                        "Sorry, abhi hamare counselors doosri calls par busy hain. "
                        "Maine aapka number priority callback ke liye note kar liya hai, team aapko jaldi call karegi. "
                        "Tab tak main help karti rahun? Aur kya jaanna hai aapko?"
                    )

                # Reset escalation state so agent returns to active dialogue
                if agent and hasattr(agent, "session") and agent.session:
                    agent.session["state"] = "MAIN_LOOP"
                    agent.session["escalation_attempted"] = False
                    agent.session["transfer_requested"] = False
                    agent.session["lead_pending"] = False  # the callback lead is recorded right below

                # Auto-record priority callback lead in Leads CRM
                try:
                    from app.services.telemetry.call_logger import log_lead
                    log_lead(
                        tenant_id=tenant_id,
                        call_id=call_id,
                        name="Student Inquiry (Escalation Priority)",
                        phone=caller_phone,
                        reason="Senior Counselor Transfer Unavailable - Urgent Callback Requested"
                    )
                    print(f"[SIPStream] 📝 Auto-captured urgent callback lead for {caller_phone} in Leads CRM!")
                except Exception as le:
                    print(f"[SIPStream] Warning capturing callback lead: {le}")

                playback_task = asyncio.create_task(speak_text(apology))

            # 3. MEDIA EVENT (Caller 16-bit PCM Audio Chunk)
            elif event == "media":
                media_payload = data.get("media", {}).get("payload", "")
                if not media_payload:
                    continue

                raw_bytes = base64.b64decode(media_payload)
                if not raw_bytes:
                    continue

                energy = pcm_rms(raw_bytes, 2)
                now_t = asyncio.get_event_loop().time()
                call_elapsed = now_t - call_connect_time
                turn_speech_elapsed = now_t - speaking_start_time

                # A. Caller talks over the agent (barge-in)
                if is_speaking:
                    if not ENABLE_BARGE_IN:
                        continue
                    recent_audio_frames.append(raw_bytes)
                    barge_thresh = max(BARGE_IN_ENERGY_THRESHOLD, detector.threshold + 200)
                    can_barge_in = (call_elapsed > 1.2) and (turn_speech_elapsed > BARGE_IN_IMMUNITY_SECONDS)
                    if barge_in.feed(len(raw_bytes), energy, barge_thresh, enabled=can_barge_in):
                        print(f"[SIPStream] >>> BARGE-IN (energy={energy} >= {barge_thresh}). Halting speech...")
                        await clear_playback()
                        speculative.invalidate()
                        # ~200 ms before the trigger so the first syllable isn't clipped
                        detector.start_from_frames(_tail_frames(recent_audio_frames, 200))
                        asyncio.create_task(prewarm_active_stt())
                        speculative.start_live(bytes(detector.buffer))
                        recent_audio_frames.clear()
                    continue

                # B. Caller keeps talking while the agent is still thinking (STT/LLM in flight). The agent is
                # silent, so there's no echo: use the normal speech threshold (was a fixed 900 RMS, which dropped
                # normal-volume continuations). Words not yet transcribed are merged into the new turn.
                if is_processing:
                    recent_audio_frames.append(raw_bytes)
                    if thinking_barge_in.feed(len(raw_bytes), energy, detector.threshold, enabled=ENABLE_BARGE_IN):
                        prefix = pending_turn_audio
                        print(f"[SIPStream] >>> Caller continued speaking while agent was thinking (merge {len(prefix) // 16}ms of earlier audio)")
                        await clear_playback()
                        speculative.invalidate()
                        detector.start_from_frames(_tail_frames(recent_audio_frames, 200), prefix_audio=prefix)
                        asyncio.create_task(prewarm_active_stt())
                        speculative.start_live(bytes(detector.buffer))
                        pending_turn_audio = b""
                        recent_audio_frames.clear()
                    continue

                # C. Caller has the floor: VAD with adaptive noise floor + speculative STT
                barge_in.reset()
                thinking_barge_in.reset()
                recent_audio_frames.append(raw_bytes)
                sess_check = SESSIONS.get(call_id, {}) or {}
                b_ctx = sess_check.get("brochure_context", {}) or {}
                is_dictating = bool(b_ctx.get("active") and b_ctx.get("step") in ("ask_email", "ask_whatsapp_number")) or (
                    sess_check.get("state") == "LEAD_CAPTURE" and sess_check.get("lead_step") == "phone")

                had_live = speculative.live is not None
                ev = detector.feed(raw_bytes, energy, dictating=is_dictating)
                if had_live:
                    speculative.feed_live(raw_bytes)  # streaming STT hears the turn as it is spoken
                if ev is not None and ev.kind == "speech_start":
                    asyncio.create_task(prewarm_active_stt())  # connection ready by the time they finish
                    speculative.start_live(bytes(detector.buffer))
                    continue
                if ev is None:
                    continue
                if ev.kind == "speculate":
                    speculative.speculate(ev.audio, is_dictating)
                elif ev.kind == "resumed":
                    speculative.invalidate()
                elif ev.kind == "discard":
                    speculative.invalidate()
                    speculative.end_live()
                elif ev.kind == "end":
                    if turn_task and not turn_task.done():
                        turn_task.cancel()
                    is_processing = True
                    pending_turn_audio = ev.audio
                    turn_task = asyncio.create_task(
                        handle_end_of_turn(ev.audio, ev.speculation_valid, is_dictating, now_t)
                    )

            # 3. STOP EVENT (Call Ended)
            elif event == "stop":
                print(f"[SIPStream] Received stop event for call_id={call_id}")
                break

    except (WebSocketDisconnect, RuntimeError):
        print(f"[SIPStream] WebSocket closed for call_id={call_id}")
    except Exception as e:
        print(f"[SIPStream] WebSocket error: {e}")
        traceback.print_exc()
    finally:
        _close_live_stt()
        try:
            if playback_task and not playback_task.done():
                playback_task.cancel()
        except Exception:
            pass
        try:
            if turn_task and not turn_task.done():
                turn_task.cancel()
        except Exception:
            pass
        if counted_call:
            from app.services.tenant import entitlements as ent
            ent.call_ended(tenant_id, call_id)
        if call_id in SESSIONS:
            sess = SESSIONS[call_id]
            is_tr = sess.get("transfer_requested", False) or sess.get("state") == "TRANSFERRED"
            if agent and not is_tr:
                agent.save_pending_lead()  # caller hung up halfway through giving callback details
            outcome = "transferred" if is_tr else "escalation_failed_lead_captured" if sess.get("lead_saved") else (
                "completed" if sess.get("state") == "COMPLETED" else "ended")
            try:
                _log_call_end(call_id, outcome, is_tr)
            except Exception as le:
                print(f"[SIPStream] Error logging call end: {le}")
            # The summary is generated once by log_call_end (in a background thread). It used to also run here,
            # synchronously, freezing every live call's audio and doubling LLM usage per call.
        print(f"[SIPStream] Call session closed: {call_id}")


@router.post("/sip/reconnect", tags=["Asterisk WebRTC SIP Stream"])
async def reconnect_sip(admin_user: dict = Depends(get_current_admin)):
    """Forces Asterisk WebRTC SIP client to disconnect and reconnect with a fresh REGISTER."""
    try:
        from app.core.sip_client import get_asterisk_sip_client
        sc = get_asterisk_sip_client()
        if sc.ws:
            await sc.ws.close()
            return {"status": "reconnecting", "message": f"Closed existing WebSocket for {sc.username}, client loop will reconnect immediately."}
        else:
            asyncio.create_task(sc.start())
            return {"status": "started", "message": f"Started SIP client loop for {sc.username}."}
    except Exception as e:
        print(f"[SIPStream] Reconnect error: {e}")
        return {"status": "error", "error": "Failed to reconnect SIP client."}



@router.get("/sip/status", tags=["Asterisk WebRTC SIP Stream"])
async def sip_status(admin_user: dict = Depends(get_current_admin)):
    """Returns current Asterisk SIP client status."""
    from app.core.sip_client import get_asterisk_sip_client
    sc = get_asterisk_sip_client()
    return {
        "user": sc.username,
        "host": sc.host,
        "did_number": sc.did_number,
        "is_running": sc.is_running,
        "is_registered": sc.is_registered,
        "active_calls_count": len(sc.active_calls)
    }

