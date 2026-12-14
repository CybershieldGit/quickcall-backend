"""
Enterprise Exotel Voicebot WebSocket Stream Router
Implements:
- Full-Duplex 16-bit Linear PCM audio streaming
- Sub-second speech turnaround (< 800ms)
- Tenant resolution from dialed Indian DID (Tier-1 architecture)
- Voice Activity Detection (VAD) with instant barge-in interruption via Exotel 'clear' event
- Deepgram Aura TTS (16-bit Linear PCM) + Deepgram Nova STT
- Automatic escalation bridge & slot-filled lead capture fallback
"""
import time
import asyncio
import base64
import json
import re
import traceback
import httpx
from app.services.ai.stt_engine import prewarm_active_stt
from collections import deque
from typing import Optional, Dict, Any, List, Tuple
from urllib.parse import parse_qs

from app.core.audio_utils import pcm_rms, OfficeAcousticsFilter

from fastapi import APIRouter, WebSocket, WebSocketDisconnect, Response, Request

from app.config import settings
from app.core.auth import verify_exotel_token
from app.core.tenant_service import get_tenant_exotel_credentials
from app.core.voice_agent import (
    VoiceAgent, SESSIONS, _log_call_end, generate_executive_summary, _resolve_tenant_from_did, _resolve_did_route
)
from app.core.tts_engine import (
    synthesize_pcm, stream_synthesize_pcm, chunk_pcm_audio, clean_text_for_speech, is_tts_cached
)
from app.core.fillers import (
    should_use_filler, get_conversational_filler, strip_duplicate_filler
)
from app.core.stt_engine import transcribe_pcm
from app.services.voice_agent.turn_taking import TurnDetector, SpeculativeTranscriber, UnclearAudioPolicy, BargeInDetector, tail_frames as _tail_frames
from app.core.call_monitor import CallMonitor

router = APIRouter(tags=["Exotel Voicebot Realtime"])

# Audio & VAD configuration (8000Hz, 16-bit mono Linear PCM)
FRAME_SIZE_BYTES = 320             # 20ms frame of 8kHz 16-bit PCM (160 samples * 2 bytes)
OUTBOUND_CHUNK_BYTES = 640         # 40ms chunk (multiple of 320 bytes per Exotel specification)
VAD_ENERGY_THRESHOLD = int(getattr(settings, "VAD_ENERGY_THRESHOLD", 600))         # RMS threshold for caller voice in 16-bit PCM during caller turn
VAD_SPEECH_TRIGGER_FRAMES = 3      # ~60ms (3 * 20ms) of speech to begin buffering caller audio
VAD_SILENCE_TRIGGER_FRAMES = 30    # 30 * 20ms = 600ms of sustained silence for complete natural turn-end
MIN_SPEECH_BYTES = 320 * 16        # Minimum caller audio required (~320ms) to process turn — matches STT engine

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
            timeout=httpx.Timeout(5.0, connect=2.0),
            limits=httpx.Limits(max_keepalive_connections=25, max_connections=50, keepalive_expiry=300.0)
        )
    return _HTTP_CLIENT


KEYTERMS = [
    "Riya", "Cloud Intellect", "Salesforce", "counselor", "admissions",
    "placement", "fees", "demo class", "curriculum", "digital marketing",
    "scholarship", "internship", "EMI", "specialist", "executive",
    "master", "version", "versions", "syllabus", "modules", "certification",
    "offline", "online", "course", "career", "duration", "batches",
    "Salesforce", "SFDC", "SFMC", "Apex", "LWC", "Cloud Intellect", "Nagpur", "Pune"
]
KEYWORDS_QUERY = "&".join([f"keywords={k}" for k in KEYTERMS])

DEEPGRAM_STT_URL = (
    f"https://api.deepgram.com/v1/listen"
    f"?model=nova-2"
    f"&language=en"
    f"&smart_format=false"
    f"&punctuate=true"
    f"&endpointing=false"
    f"&encoding=linear16"
    f"&sample_rate=8000"
    f"&{KEYWORDS_QUERY}"
)


async def warmup_streaming_clients():
    """Pre-warms persistent TLS connection to Deepgram STT."""
    if not settings.DEEPGRAM_API_KEY:
        return
    try:
        client = _get_http_client()
        headers = {
            "Authorization": f"Token {settings.DEEPGRAM_API_KEY}",
            "Content-Type": "audio/x-raw"
        }
        await client.post(DEEPGRAM_STT_URL, headers=headers, content=b"\x00\x00" * 160)
    except Exception:
        pass


async def keepalive_ping_stt():
    """Background heartbeat ping to keep Deepgram STT TLS connection hot at all times."""
    if not settings.DEEPGRAM_API_KEY:
        return
    try:
        client = _get_http_client()
        headers = {"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"}
        await client.head("https://api.deepgram.com/v1/projects", headers=headers)
    except Exception:
        pass


def _split_speech_sentences(full_text: str) -> List[str]:
    """Splits response text into natural conversational sentence units for pipelined TTS."""
    clean = full_text.strip()
    raw = re.split(r'(?<=[.!?])\s+', clean)
    sentences = []
    for part in raw:
        p = part.strip()
        if not p:
            continue
        if sentences and len(p) < 15:
            sentences[-1] = sentences[-1] + " " + p
        else:
            sentences.append(p)
    return sentences if sentences else [clean]


async def transcribe_linear_pcm(audio_bytes: bytes, language_hint: Optional[str] = None) -> Tuple[str, str]:
    """Fast multilingual transcription (Sarvam saaras:v3 primary, Deepgram Nova-2 fallback)."""
    return await transcribe_pcm(audio_bytes, sample_rate=8000, language_hint=language_hint)


async def trigger_exotel_transfer_call(caller: str, escalation_number: str, virtual_did: str, tenant_id: str = "cloudintellect") -> bool:
    """
    Transfers active call to human admissions counselor via Exotel Customer Connect API.
    Supports Hybrid Telephony: uses custom enterprise Exotel credentials if BYOC, else master pool.
    """
    creds = get_tenant_exotel_credentials(tenant_id)
    sid = creds.get("account_sid")
    api_key = creds.get("api_key")
    api_token = creds.get("api_token")
    subdomain = creds.get("subdomain", "api.exotel.com")
    caller_id = creds.get("caller_id") or virtual_did or settings.EXOTEL_CALLER_ID

    if not (sid and api_key and api_token):
        print(f"[ExotelStream] Exotel credentials not configured for live transfer (tenant={tenant_id}).")
        return False

    url = f"https://{api_key}:{api_token}@{subdomain}/v1/Accounts/{sid}/Calls/connect.json"
    data = {
        "From": caller,
        "To": escalation_number,
        "CallerId": caller_id,
        "TimeLimit": 30,
        "StatusCallback": f"{settings.BASE_URL}/exotel/transfer-callback"
    }
    try:
        client = _get_http_client()
        res = await client.post(url, data=data)
        if res.status_code in (200, 201):
            print(f"[ExotelStream] Live transfer initiated for tenant '{tenant_id}': {caller} -> {escalation_number}")
            return True
        elif res.status_code == 403 and "KYC" in res.text:
            print(f"[ExotelStream] Exotel Account KYC pending for outbound API. Exotel Inbound Flow (Passthru -> Connect applet) will bridge call directly on active line.")
            return False
        else:
            print(f"[ExotelStream] Exotel transfer API error ({res.status_code}): {res.text}")
            return False
    except Exception as e:
        print(f"[ExotelStream] Exception during Exotel transfer: {e}")
        return False


@router.websocket("/exotel/stream")
@router.websocket("/media-stream")
async def websocket_exotel_stream(websocket: WebSocket):
    """
    Full-duplex WebSocket handler for Exotel Voicebot Applet.
    Supports 16-bit Linear PCM, sub-second latency, and instant VAD barge-in.
    """
    # Parse query parameters if passed in URL
    query_params = parse_qs(str(websocket.url.query))
    if not verify_exotel_token(query_params.get("token", [""])[0]):
        await websocket.close(code=1008, reason="Invalid stream token")
        return
    await websocket.accept()
    print("[ExotelStream] Client WebSocket connected.")
    url_call_sid = query_params.get("call_sid", [""])[0] or query_params.get("CallSid", [""])[0]
    url_caller = (
        query_params.get("caller", [""])[0] 
        or query_params.get("from", [""])[0] 
        or query_params.get("From", [""])[0] 
        or "unknown"
    )
    url_called = (
        query_params.get("called", [""])[0] 
        or query_params.get("Called", [""])[0] 
        or query_params.get("to", [""])[0] 
        or query_params.get("To", [""])[0] 
        or query_params.get("CallTo", [""])[0] 
        or query_params.get("exophone", [""])[0] 
        or query_params.get("ExoPhone", [""])[0] 
        or query_params.get("DialWhomNumber", [""])[0] 
        or ""
    )
    url_direction = query_params.get("direction", ["inbound"])[0]

    stream_id: Optional[str] = None
    call_id: str = url_call_sid or f"call_{asyncio.get_event_loop().time()}"
    caller_phone: str = url_caller
    called_phone: str = url_called
    tenant_id, agent_id = await asyncio.to_thread(_resolve_did_route, called_phone)
    agent: Optional[VoiceAgent] = None

    # State & Monitoring tracking
    call_turn_idx: int = 0
    call_start_time: float = time.perf_counter()
    call_connect_time: float = asyncio.get_event_loop().time()
    is_speaking: bool = False
    is_processing: bool = False
    speaking_start_time: float = 0.0
    playback_generation: int = 0
    playback_task: Optional[asyncio.Task] = None
    turn_task: Optional[asyncio.Task] = None

    # Barge-In rolling window & speech detection (~700ms audio buffer to capture first words of interruption)
    recent_audio_frames: deque = deque(maxlen=35)

    # Exotel requires outbound media messages of >= 3.2 KB (100 ms), in multiples of 320 bytes; smaller chunks
    # "risk audio distortion" and gaps. The handler used to send 640-byte (40 ms) messages on a clock running 5%
    # fast. Now audio is aggregated into 100 ms messages and paced in real time with a fixed lead.
    EXOTEL_CHUNK = 3200
    EXOTEL_LEAD_S = 0.30
    out_buf = bytearray()
    out_clock = {"t0": None, "n": 0}

    async def _send_exotel_chunk(chunk: bytes):
        try:
            await websocket.send_text(json.dumps({
                "event": "media",
                "stream_id": stream_id,
                "media": {"payload": base64.b64encode(chunk).decode("utf-8")}
            }))
        except (WebSocketDisconnect, RuntimeError):
            pass
        except Exception as e:
            print(f"[ExotelStream] Error sending media chunk: {e}")
        # Real-time pacing with a fixed lead; re-anchor after an underrun instead of bursting
        out_clock["n"] += 1
        now = time.perf_counter()
        if out_clock["t0"] is None or out_clock["t0"] + (out_clock["n"] - 1) * 0.1 < now:
            out_clock["t0"] = now - (out_clock["n"] - 1) * 0.1
        delay = out_clock["t0"] + (out_clock["n"] - 1) * 0.1 - EXOTEL_LEAD_S - now
        if delay > 0.001:
            await asyncio.sleep(delay)

    async def send_media_msg(chunk: bytes):
        """Queues PCM for the caller; sends 100 ms Exotel-compliant messages as they fill."""
        if not stream_id or not chunk:
            return
        out_buf.extend(chunk)
        while len(out_buf) >= EXOTEL_CHUNK:
            piece = bytes(out_buf[:EXOTEL_CHUNK])
            del out_buf[:EXOTEL_CHUNK]
            await _send_exotel_chunk(piece)

    async def flush_media_msg():
        """Sends the final partial message of a reply, padded with silence to 100 ms."""
        if not stream_id or not out_buf:
            return
        piece = bytes(out_buf) + b"\x00" * (EXOTEL_CHUNK - len(out_buf))
        out_buf.clear()
        await _send_exotel_chunk(piece)

    def reset_media_out():
        out_buf.clear()
        out_clock["t0"] = None
        out_clock["n"] = 0

    async def clear_exotel_playback():
        """Clears Exotel playback queue immediately for instant barge-in."""
        nonlocal is_speaking, is_processing, playback_generation, playback_task, turn_task
        if not stream_id:
            return
        is_speaking = False
        is_processing = False
        playback_generation += 1
        reset_media_out()
        if playback_task and not playback_task.done():
            playback_task.cancel()
        if turn_task and not turn_task.done():
            turn_task.cancel()
        try:
            clear_event = json.dumps({
                "event": "clear",
                "stream_id": stream_id,
                "stream_sid": stream_id,
                "streamSid": stream_id
            })
            await websocket.send_text(clear_event)
            print(f"[ExotelStream] Sent 'clear' event to Exotel (stream_id={stream_id})")
        except (WebSocketDisconnect, RuntimeError):
            pass
        except Exception as e:
            print(f"[ExotelStream] Error sending clear event: {e}")

    async def stream_pcm_chunks(pcm_bytes: bytes, gen_id: int):
        """
        Streams 16-bit Linear PCM chunks to Exotel with drift-compensated clock pacing.
        Initial burst (first 2 chunks @ 1ms) primes telephony jitter buffer, followed by uniform 38ms clock.
        """
        nonlocal is_speaking
        is_speaking = True

        chunks = chunk_pcm_audio(pcm_bytes, chunk_size=OUTBOUND_CHUNK_BYTES)
        try:
            for chunk in chunks:
                if gen_id != playback_generation:
                    break
                await send_media_msg(chunk)  # aggregates + paces
            if gen_id == playback_generation:
                await flush_media_msg()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[ExotelStream] Audio streaming error: {e}")
        finally:
            if gen_id == playback_generation:
                is_speaking = False

    async def speak_text(text: str, is_final: bool = False, escalate: bool = False, esc_num: str = ""):
        """
        Synthesizes text via Deepgram Aura and streams to Exotel.
        Uses Pipelined First-Sentence TTFA: synthesizes sentence 1 first and starts streaming
        immediately to the caller, while synthesising remaining sentences in the background.
        """
        nonlocal playback_generation, playback_task, is_speaking, speaking_start_time
        playback_generation += 1
        current_gen = playback_generation
        is_speaking = True
        speaking_start_time = asyncio.get_event_loop().time()

        try:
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
            async for chunk in stream_synthesize_pcm(clean_text, target_sample_rate=8000, language_code=active_lang,
                                                   voice_id=(getattr(agent, "config", None) or {}).get("voice_id")):
                if current_gen != playback_generation:
                    break
                await send_media_msg(chunk)  # aggregates into 100 ms messages + real-time pacing
            if current_gen == playback_generation:
                await flush_media_msg()
                await asyncio.sleep(EXOTEL_LEAD_S)  # let the queued lead play out before listening again
        except asyncio.CancelledError:
            print(f"[ExotelStream] speak_text cancelled by barge-in (gen={current_gen})")
        except Exception as e:
            print(f"[ExotelStream] Error in speak_text: {e}")
            traceback.print_exc()
        finally:
            if current_gen == playback_generation:
                is_speaking = False

        # Handle escalation if triggered
        if escalate and esc_num and current_gen == playback_generation:
            print(f"[ExotelStream] Escalation triggered -> Initiating transfer to {esc_num}")
            if agent:
                agent.mark_transferred()
            if call_id in SESSIONS:
                SESSIONS[call_id]["transfer_requested"] = True
                SESSIONS[call_id]["escalated"] = True
                SESSIONS[call_id]["escalation_number"] = esc_num
                SESSIONS[call_id]["state"] = "TRANSFERRED"
            if caller_phone:
                c_clean = caller_phone.strip()
                c_no_91 = c_clean.replace("+91", "").lstrip("0")
                for k in [c_clean, f"+91{c_no_91}", f"0{c_no_91}", c_no_91]:
                    SESSIONS[k] = SESSIONS.get(call_id, {
                        "transfer_requested": True,
                        "escalated": True,
                        "escalation_number": esc_num,
                        "state": "TRANSFERRED"
                    })
            _log_call_end(call_id, "transferred", True)

            # In Exotel Voicebot Applet, closing the WebSocket after the spoken announcement
            # automatically triggers Exotel to advance the caller to the Next Applet (Connect Applet to counselor)
            # We also launch the Exotel Customer Connect API as an automatic outbound transfer bridge
            asyncio.create_task(
                trigger_exotel_transfer_call(caller_phone, esc_num, called_phone, tenant_id)
            )
            is_speaking = True
            print(f"[ExotelStream] Escalation announcement finished -> Closing WebSocket to trigger Exotel transfer to {esc_num} for {call_id}...")
            await asyncio.sleep(1.2)
            try:
                await websocket.close(code=1000, reason=f"Escalated to counselor {esc_num}")
                print(f"[ExotelStream] WebSocket closed for escalation transfer to {esc_num} (call_id={call_id})")
            except Exception as ce:
                print(f"[ExotelStream] Error closing websocket on escalation: {ce}")
            return

        # Handle call hangup if is_final
        if is_final and current_gen == playback_generation:
            is_speaking = True
            print(f"[ExotelStream] speak_text is_final=True -> Hanging up call for {call_id}...")
            await asyncio.sleep(1.2)
            try:
                await websocket.close(code=1000, reason="Conversation completed normally")
                print(f"[ExotelStream] WebSocket closed (call ended) for {call_id}")
            except Exception as ce:
                print(f"[ExotelStream] Error closing websocket on hangup: {ce}")

    async def stream_and_play_turn(
        caller_text: str,
        turn_start_time: float = 0.0,
        stt_ms: float = 0.0,
        filler_info: Optional[Tuple[str, List[bytes]]] = None,
        turn_idx: int = 1
    ):
        """
        Ultra-low latency non-interleaved streaming pipeline:
        - Instant 0ms conversational filler acknowledgment (e.g. 'Ji bilkul!', 'Sure!')
        - AsyncGroq LLM token generation (non-blocking)
        - Background parallel sentence TTS pre-synthesis
        - Chronologically ordered sentence audio queues (zero interleaving)
        - Monotonic drift-compensated Exotel WebSocket clock pacing with 2-chunk initial jitter buffer burst
        """
        nonlocal playback_generation, playback_task, is_speaking, is_processing, agent, speaking_start_time
        playback_generation += 1
        current_gen = playback_generation
        is_speaking = False
        is_processing = True

        if not agent:
            agent = VoiceAgent(call_id=call_id, tenant_id=tenant_id, caller_number=caller_phone, agent_id=agent_id)

        # Master queue holding individual sentence queues in strict chronological order
        sentence_master_queue: asyncio.Queue = asyncio.Queue()
        tts_workers = []
        t_llm_start = time.perf_counter()
        first_sentence_ms: float = 0.0
        sentence_count: int = 0
        has_filler = False
        filler_name = ""

        # 1. If conversational filler is available, immediately enqueue its audio chunks at the head of sentence_master_queue!
        if filler_info:
            filler_name, filler_chunks = filler_info
            if filler_chunks:
                has_filler = True
                if call_id in SESSIONS and filler_name:
                    sess_data = SESSIONS[call_id]
                    sess_data["tts_characters"] = sess_data.get("tts_characters", 0) + len(filler_name)
                    sess_data["tts_cached_characters"] = sess_data.get("tts_cached_characters", 0) + len(filler_name)
                    SESSIONS[call_id] = sess_data
                filler_queue = asyncio.Queue()
                for fchunk in filler_chunks:
                    await filler_queue.put(("chunk", fchunk, False, False, ""))
                
                # Insert 120ms (3 chunks of 640-byte silence) transition breathing room
                # Prevents filler and sentence #1 from crashing into each other artificially
                comfort_silence = b"\x00" * 640
                for _ in range(3):
                    await filler_queue.put(("chunk", comfort_silence, False, False, ""))

                await filler_queue.put(("sentence_end", None, False, False, ""))
                await filler_queue.put((None, None, False, False, ""))
                await sentence_master_queue.put(filler_queue)

        async def _synthesize_sentence_worker(s_index: int, s_text: str, s_final: bool, s_esc: bool, s_esc_num: str, s_queue: asyncio.Queue,
                                              prev_started: Optional[asyncio.Event] = None, my_started: Optional[asyncio.Event] = None):
            """Synthesizes a single sentence in the background and pushes chunks to its private queue."""
            try:
                # Wait until the previous sentence is producing audio so sentence 1 never competes for the TTS provider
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
                t_synth_start = time.perf_counter()
                chunk_idx = 0
                async for chunk in stream_synthesize_pcm(clean_s, target_sample_rate=8000, language_code=active_lang,
                                                   voice_id=(getattr(agent, "config", None) or {}).get("voice_id")):
                    if current_gen != playback_generation:
                        break
                    if chunk_idx == 0:
                        synth_ttfb_ms = (time.perf_counter() - t_synth_start) * 1000.0
                        CallMonitor.tts_sentence(s_index, synth_ttfb_ms)
                        if my_started is not None:
                            my_started.set()
                    await s_queue.put(("chunk", chunk, False, False, ""))
                    chunk_idx += 1

                if current_gen == playback_generation:
                    await s_queue.put(("sentence_end", None, s_final, s_esc, s_esc_num))
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[ExotelStream] Synth worker error on '{s_text[:20]}': {e}")
                # If this sentence was meant to escalate, ensure escalation flag is still delivered!
                if s_esc and current_gen == playback_generation:
                    await s_queue.put(("sentence_end", None, s_final, True, s_esc_num))
            finally:
                if my_started is not None:
                    my_started.set()
                await s_queue.put((None, None, False, False, ""))

        async def producer():
            nonlocal first_sentence_ms, sentence_count
            active_agent = agent
            if not active_agent:
                return
            prev_started: Optional[asyncio.Event] = None
            try:
                # Iterate asynchronously over LLM stream
                async for item in active_agent.stream_turn(caller_text, has_filler=has_filler):
                    if current_gen != playback_generation:
                        break
                    sentence, is_final, state, escalate, esc_num = item
                    sentence_count += 1
                    
                    if sentence_count == 1:
                        first_sentence_ms = (time.perf_counter() - t_llm_start) * 1000.0
                    CallMonitor.llm_sentence(sentence_count, sentence, (time.perf_counter() - t_llm_start) * 1000.0)

                    # Create dedicated ordered queue for this sentence
                    sent_queue = asyncio.Queue()
                    await sentence_master_queue.put(sent_queue)

                    # Launch background synthesis immediately in parallel
                    my_started = asyncio.Event()
                    worker_task = asyncio.create_task(
                        _synthesize_sentence_worker(sentence_count, sentence, is_final, escalate, esc_num, sent_queue,
                                                    prev_started=prev_started, my_started=my_started)
                    )
                    prev_started = my_started
                    tts_workers.append(worker_task)

                # Await all background synthesis tasks to complete
                if tts_workers:
                    await asyncio.gather(*tts_workers, return_exceptions=True)

                # If this turn asked for email/details with a beep, append the audible beep tone
                if active_agent.session.get("play_beep") and current_gen == playback_generation:
                    active_agent.session["play_beep"] = False
                    from app.core.audio_utils import get_beep_audio_8k
                    beep_queue = asyncio.Queue()
                    await sentence_master_queue.put(beep_queue)
                    await beep_queue.put(("chunk", get_beep_audio_8k(), False, False, ""))
                    await beep_queue.put(("sentence_end", None, False, False, ""))
                    await beep_queue.put((None, None, False, False, ""))

            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[ExotelStream Producer Error] {e}")
            finally:
                # Fail-safe check: If no sentences were queued (e.g. LLM timeout/rate-limit or error), play graceful transfer apology
                if sentence_count == 0 and current_gen == playback_generation:
                    try:
                        from app.core.tts_engine import get_graceful_transfer_message
                        from app.core.tenant_service import get_tenant_escalation_target
                        active_lang = agent.session.get("language", "hi-IN") if agent and hasattr(agent, "session") else "hi-IN"
                        esc_num, _ = get_tenant_escalation_target(tenant_id, caller_text)
                        fallback_msg = get_graceful_transfer_message(active_lang)
                        print(f"[ExotelStream] 🛡️ Fail-safe activated: Zero sentences produced -> Queueing graceful apology and escalation to {esc_num}")

                        sent_queue = asyncio.Queue()
                        await sentence_master_queue.put(sent_queue)
                        sentence_count += 1

                        fb_task = asyncio.create_task(
                            _synthesize_sentence_worker(sentence_count, fallback_msg, False, True, esc_num, sent_queue)
                        )
                        tts_workers.append(fb_task)
                        await fb_task
                    except Exception as fe:
                        print(f"[ExotelStream] Error during fail-safe synthesis: {fe}")

                for w in tts_workers:
                    if not w.done():
                        w.cancel()
                await sentence_master_queue.put(None)

        async def consumer():
            # is_processing / speaking_start_time must be nonlocal: they were silently local here, so the handler's
            # is_processing stayed True after turn 1 and normal-volume callers were no longer heard.
            nonlocal is_speaking, is_processing, speaking_start_time
            should_hangup = False
            should_escalate_transfer = False
            target_esc_num = ""
            first_chunk_delivered = False
            chunk_idx = 0

            try:
                while True:
                    sent_queue = await sentence_master_queue.get()
                    if sent_queue is None or current_gen != playback_generation:
                        break

                    # Drain this sentence queue completely before moving to next sentence
                    while True:
                        item = await sent_queue.get()
                        kind, chunk_bytes, is_final, escalate, esc_num = item
                        if kind is None or current_gen != playback_generation:
                            break

                        if kind == "chunk" and chunk_bytes and current_gen == playback_generation:
                            chunk_idx += 1
                            if not first_chunk_delivered and turn_start_time > 0:
                                first_chunk_delivered = True
                                total_turnaround_ms = (time.perf_counter() - turn_start_time) * 1000.0
                                CallMonitor.turn_timeline(
                                    turn_idx=turn_idx,
                                    vad_ms=200.0,
                                    stt_ms=stt_ms,
                                    first_audio_ms=total_turnaround_ms,
                                    total_audio_chunks=chunk_idx,
                                    has_filler=has_filler,
                                    filler_name=filler_name,
                                    is_cache_hit=False
                                )

                            if chunk_idx == 1 and not is_speaking:
                                is_speaking = True
                                is_processing = False
                                speaking_start_time = asyncio.get_event_loop().time()
                            await send_media_msg(chunk_bytes)  # aggregates + paces

                        elif kind == "sentence_end" and current_gen == playback_generation:
                            if escalate and esc_num:
                                print(f"[ExotelStream] Consumer: Escalation triggered -> Transferring to {esc_num}")
                                if agent:
                                    agent.mark_transferred()
                                if call_id in SESSIONS:
                                    SESSIONS[call_id]["transfer_requested"] = True
                                    SESSIONS[call_id]["escalated"] = True
                                    SESSIONS[call_id]["escalation_number"] = esc_num
                                    SESSIONS[call_id]["state"] = "TRANSFERRED"
                                if caller_phone:
                                    c_clean = caller_phone.strip()
                                    c_no_91 = c_clean.replace("+91", "").lstrip("0")
                                    for k in [c_clean, f"+91{c_no_91}", f"0{c_no_91}", c_no_91]:
                                        SESSIONS[k] = SESSIONS.get(call_id, {
                                            "transfer_requested": True,
                                            "escalated": True,
                                            "escalation_number": esc_num,
                                            "state": "TRANSFERRED"
                                        })
                                _log_call_end(call_id, "transferred", True)
                                should_escalate_transfer = True
                                target_esc_num = esc_num

                            if is_final:
                                should_hangup = True
                            elif not should_escalate_transfer and chunk_idx > 0:
                                # Natural inter-sentence conversational breathing pause (~200ms)
                                if current_gen == playback_generation:
                                    await send_media_msg(b"\x00" * 6400)

                if current_gen == playback_generation:
                    await flush_media_msg()
                    await asyncio.sleep(EXOTEL_LEAD_S)  # queued lead plays out before we switch to listening
            except asyncio.CancelledError:
                pass
            except Exception as e:
                print(f"[ExotelStream Consumer Error] {e}")
            finally:
                if should_escalate_transfer and current_gen == playback_generation:
                    is_speaking = True
                    print(f"[ExotelStream] Escalation announcement finished -> Closing WebSocket to trigger Exotel transfer to {target_esc_num} for {call_id}...")
                    asyncio.create_task(
                        trigger_exotel_transfer_call(caller_phone, target_esc_num, called_phone, tenant_id)
                    )
                    await asyncio.sleep(1.2)
                    try:
                        await websocket.close(code=1000, reason=f"Escalated to counselor {target_esc_num}")
                        print(f"[ExotelStream] WebSocket closed for escalation (call_id={call_id})")
                    except Exception as ce:
                        print(f"[ExotelStream] Error closing websocket on escalation: {ce}")
                elif should_hangup and current_gen == playback_generation:
                    is_speaking = True
                    print(f"[ExotelStream] Final farewell finished -> Hanging up call for {call_id}...")
                    await asyncio.sleep(1.2)
                    try:
                        await websocket.close(code=1000, reason="Conversation completed normally")
                        print(f"[ExotelStream] WebSocket closed (call ended) for {call_id}")
                    except Exception as ce:
                        print(f"[ExotelStream] Error closing websocket on hangup: {ce}")
                elif current_gen == playback_generation:
                    is_speaking = False
                is_processing = False

        async def _run_stream_playback():
            await asyncio.gather(producer(), consumer())

        playback_task = asyncio.create_task(_run_stream_playback())
        try:
            await playback_task
        except asyncio.CancelledError:
            print(f"[ExotelStream] stream_and_play_turn cancelled by barge-in (gen={current_gen})")
            if playback_task and not playback_task.done():
                playback_task.cancel()
            for w in tts_workers:
                if not w.done():
                    w.cancel()

    # ---------------- Turn taking (shared module) ----------------
    detector = TurnDetector()
    barge_in = BargeInDetector(trigger_ms=BARGE_IN_SPEECH_TRIGGER_FRAMES * 20)  # setting is in 20 ms frames
    thinking_barge_in = BargeInDetector(trigger_ms=160)
    unclear_policy = UnclearAudioPolicy()
    pending_turn_audio: bytes = b""

    async def _stt_for_turn(audio: bytes, dictating: bool):
        lang_hint = agent.session.get("language", "en-IN") if agent and getattr(agent, "session", None) else "en-IN"
        from app.services.telemetry.call_cost import meter_stt
        meter_stt(SESSIONS.get(call_id), len(audio))
        return await transcribe_pcm(audio, sample_rate=8000, language_hint=lang_hint, is_dictating=dictating)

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

    async def handle_end_of_turn(audio: bytes, speculation_valid: bool, dictating: bool, eot_perf: float):
        """Runs as a task so the media loop keeps reading audio (STT used to be awaited inline)."""
        nonlocal is_processing, pending_turn_audio, call_turn_idx, agent, playback_task
        t_stt_0 = time.perf_counter()
        user_text, detected_lang = await speculative.finalize(audio, speculation_valid, dictating)
        stt_elapsed_ms = (time.perf_counter() - t_stt_0) * 1000.0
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
            action = unclear_policy.on_unclear(audio_ms, can_escalate=bool(esc_num))
            print(f"[ExotelStream] Unclear caller audio ({audio_ms}ms) -> {action}")
            is_processing = False
            from app.core.tts_engine import get_inaudible_prompt_message, get_still_unclear_message, get_graceful_transfer_message
            if action == "reprompt":
                await speak_text(get_inaudible_prompt_message(active_lang))
            elif action == "reprompt_again":
                await speak_text(get_still_unclear_message(active_lang))
            elif action == "escalate":
                await speak_text(get_graceful_transfer_message(active_lang), escalate=True, esc_num=esc_num)
            return

        unclear_policy.on_clear()
        pending_turn_audio = b""
        call_turn_idx += 1
        CallMonitor.stt_result(call_turn_idx, user_text, stt_elapsed_ms)

        if not agent:
            agent = VoiceAgent(call_id=call_id, tenant_id=tenant_id, caller_number=caller_phone, agent_id=agent_id)
        if agent and getattr(agent, "session", None):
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

        filler_info = None
        if should_use_filler(user_text, getattr(agent, "session", None)):
            filler_info = await asyncio.to_thread(get_conversational_filler, user_text, getattr(agent, "session", None),
                                                  voice_id=(getattr(agent, "config", None) or {}).get("voice_id"))
        CallMonitor.filler_event(bool(filler_info), filler_info[0] if filler_info else None, len(filler_info[1]) if filler_info else 0)

        await stream_and_play_turn(
            user_text,
            turn_start_time=eot_perf,
            stt_ms=stt_elapsed_ms,
            filler_info=filler_info,
            turn_idx=call_turn_idx,
        )

    max_call_sec: float = float(settings.MAX_CALL_DURATION_SECONDS)

    # Main WebSocket Loop
    try:
        while True:
            message = await websocket.receive_text()
            if time.perf_counter() - call_start_time > max_call_sec:
                print(f"[ExotelStream] ⏱️ Call {call_id} hit prepaid balance/duration limit ({max_call_sec}s); hanging up.")
                await websocket.close(code=1000, reason="Prepaid balance or duration limit reached")
                break
            try:
                data = json.loads(message)
            except (json.JSONDecodeError, TypeError) as jde:
                print(f"[ExotelStream] Skipping malformed non-JSON frame: {jde}")
                continue
            event = data.get("event")

            # 1. START EVENT (Exotel Call Connected)
            if event == "start":
                start_meta = data.get("start", {})
                stream_id = (
                    data.get("stream_sid") 
                    or data.get("stream_id") 
                    or data.get("streamSid") 
                    or start_meta.get("stream_sid") 
                    or start_meta.get("streamSid") 
                    or start_meta.get("stream_id") 
                    or "stream_default"
                )
                extracted_call_sid = (
                    data.get("call_sid")
                    or data.get("callSid")
                    or data.get("CallSid")
                    or start_meta.get("call_sid")
                    or start_meta.get("callSid")
                    or start_meta.get("CallSid")
                    or data.get("call_id")
                    or start_meta.get("call_id")
                    or url_call_sid
                )
                if extracted_call_sid:
                    call_id = extracted_call_sid
                custom_params = (
                    start_meta.get("custom_parameters") 
                    or start_meta.get("customParameters") 
                    or data.get("custom_parameters") 
                    or {}
                )
                caller_phone = (
                    custom_params.get("caller")
                    or custom_params.get("from")
                    or custom_params.get("Caller")
                    or custom_params.get("From")
                    or data.get("from") 
                    or data.get("From") 
                    or start_meta.get("from") 
                    or start_meta.get("From") 
                    or (url_caller if url_caller and url_caller != "unknown" else "")
                    or caller_phone
                )
                called_phone = (
                    custom_params.get("called")
                    or custom_params.get("to")
                    or custom_params.get("Called")
                    or custom_params.get("To")
                    or url_called
                    or data.get("called") 
                    or data.get("Called") 
                    or data.get("exophone") 
                    or data.get("ExoPhone") 
                    or data.get("to") 
                    or data.get("To") 
                    or start_meta.get("called") 
                    or start_meta.get("Called") 
                    or start_meta.get("to") 
                    or start_meta.get("To") 
                    or called_phone
                )

                # Tier-1 Tenant & Agent Resolution
                # Unknown DID with no DEFAULT_TENANT_ID yields "", which the wallet check below rejects
                tenant_id, agent_id = await asyncio.to_thread(_resolve_did_route, called_phone)

                # Financial Guardrail: Verify prepaid wallet balance before processing call
                from app.services.tenant.tenant_service import check_tenant_wallet_balance
                bal_ok, curr_bal, bal_msg = await asyncio.to_thread(check_tenant_wallet_balance, tenant_id, 10.0)
                if not bal_ok:
                    print(f"[ExotelStream] 🛑 Inbound call rejected for {tenant_id}: {bal_msg}")
                    rejection_msg = "Sorry, this line isn't able to take calls right now. Please try again a little later. Thank you!"
                    playback_task = asyncio.create_task(speak_text(rejection_msg, is_final=True))
                    break

                # Dynamic maximum duration bounded by prepaid balance
                max_call_sec = min(float(settings.MAX_CALL_DURATION_SECONDS), max(60.0, (curr_bal / 5.0) * 60.0))

                try:
                    # DB-backed setup runs in a worker thread: on the event loop it stalled every live call's audio.
                    agent = await asyncio.to_thread(VoiceAgent, call_id=call_id, tenant_id=tenant_id, caller_number=caller_phone, agent_id=agent_id)
                    from app.core import rag_engine
                    await asyncio.to_thread(rag_engine.get_tenant_knowledge_text, tenant_id)
                    greeting = agent.get_greeting()
                    speculative.prepare_live()  # streaming STT connects while the greeting plays
                except Exception as ge:
                    print(f"[ExotelStream] Error initializing agent or greeting: {ge}")
                    greeting = "Namaste! Hamari service mein aapka swagat hai. Main aapki kya madad kar sakti hoon?"

                CallMonitor.greeting(call_id, greeting)

                # Speak greeting immediately with fail-safe recovery
                try:
                    playback_task = asyncio.create_task(speak_text(greeting))
                except Exception as pe:
                    print(f"[ExotelStream] Error starting greeting playback: {pe}")

            # 2. MEDIA EVENT (Caller 16-bit PCM Audio Chunk)
            elif event == "media":
                media_payload = data.get("media", {}).get("payload", "")
                if not media_payload:
                    continue

                raw_bytes = base64.b64decode(media_payload)
                if not raw_bytes:
                    continue

                energy = pcm_rms(raw_bytes, 2)
                now_t = asyncio.get_event_loop().time()

                # A. Caller talks over the agent (barge-in)
                if is_speaking:
                    if not ENABLE_BARGE_IN:
                        continue
                    recent_audio_frames.append(raw_bytes)
                    barge_thresh = max(BARGE_IN_ENERGY_THRESHOLD, detector.threshold + 200)
                    can_barge_in = (now_t - call_connect_time > 1.2) and (now_t - speaking_start_time > BARGE_IN_IMMUNITY_SECONDS)
                    if barge_in.feed(len(raw_bytes), energy, barge_thresh, enabled=can_barge_in):
                        print(f"[ExotelStream] >>> BARGE-IN (energy={energy} >= {barge_thresh}). Halting speech...")
                        CallMonitor.barge_in(call_id, energy, barge_thresh)
                        await clear_exotel_playback()
                        speculative.invalidate()
                        # ~200 ms before the trigger so the first syllable isn't clipped
                        detector.start_from_frames(_tail_frames(recent_audio_frames, 200))
                        asyncio.create_task(prewarm_active_stt())
                        speculative.start_live(bytes(detector.buffer))
                        recent_audio_frames.clear()
                    continue

                # B. Caller keeps talking while the agent is still thinking: merge untranscribed audio into a new turn
                if is_processing:
                    recent_audio_frames.append(raw_bytes)
                    if thinking_barge_in.feed(len(raw_bytes), energy, detector.threshold, enabled=ENABLE_BARGE_IN):
                        prefix = pending_turn_audio
                        print(f"[ExotelStream] >>> Caller continued speaking while agent was thinking (merge {len(prefix) // 16}ms of earlier audio)")
                        await clear_exotel_playback()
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
                    recent_audio_frames.clear()
                    turn_task = asyncio.create_task(
                        handle_end_of_turn(ev.audio, ev.speculation_valid, is_dictating, time.perf_counter())
                    )

            # 3. DTMF EVENT
            elif event == "dtmf":
                digit = data.get("dtmf", {}).get("digit")
                if digit == "0":
                    # Instant transfer request via keypad
                    esc_num = settings.DEFAULT_ESCALATION_NUMBER
                    playback_task = asyncio.create_task(speak_text("Connecting you to our admissions counselor.", escalate=True, esc_num=esc_num))

            # 4. STOP EVENT (Call Ended)
            elif event == "stop":
                break

    except (WebSocketDisconnect, RuntimeError):
        pass
    except Exception as e:
        print(f"[ExotelStream Error] {e}")
        CallMonitor.error(call_id, "ExotelStream", f"Unhandled WebSocket loop exception: {e}", exc=e)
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
        if call_id in SESSIONS:
            sess = SESSIONS[call_id]
            is_transferred = sess.get("transfer_requested", False) or sess.get("transfer_accepted", False) or sess.get("state") == "TRANSFERRED"
            if agent and not is_transferred:
                agent.save_pending_lead()  # caller hung up halfway through giving callback details
            outcome = "transferred" if is_transferred else "escalation_failed_lead_captured" if sess.get("lead_saved") else (
                "completed" if sess.get("state") == "COMPLETED" else "ended")
            try:
                _log_call_end(call_id, outcome, is_transferred)
            except Exception as le:
                print(f"[ExotelStream] Error in _log_call_end: {le}")
            dur = time.perf_counter() - call_start_time if call_start_time > 0 else 0.0
            try:
                CallMonitor.call_ended(call_id, dur, outcome, is_transferred, esc_num=sess.get("escalation_number", ""))
            except Exception as me:
                print(f"[ExotelStream] Error in CallMonitor.call_ended: {me}")
            # The summary is generated once by log_call_end (in a background thread). It used to also run here,
            # synchronously, freezing every live call's audio and doubling LLM usage per call.
