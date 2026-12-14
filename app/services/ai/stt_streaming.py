"""
Streaming speech-to-text: one Deepgram live connection per call, used turn by turn.

Each caller turn's audio is sent while the caller is still talking, so when they stop only Deepgram's final pass
is left (~0.3 s, usually finished during the end-of-speech pause) instead of uploading the whole utterance and
waiting 0.3-2.4 s.

Why one connection per call and not per turn: opening a connection takes ~1 s. Opened at the start of each turn,
the first second of speech queued up and reached Deepgram in one burst together with the finalize request, and
Deepgram answered before it had processed all of it, dropping the caller's last words. A connection kept open
between turns (a free KeepAlive every few seconds; Deepgram bills only for audio sent) has no such burst.

Flow, driven by the turn detector:
    begin_turn(pre-roll)   -> the caller started talking
    send(frame)            -> every frame while the caller has the floor
    finalize_now()         -> at the speculative point (a pause): ask for the final text early
    result(...)            -> at end of turn: the turn's text, re-finalizing only if the caller spoke again
    abandon_turn()         -> a click or cough that wasn't a turn
    close()                -> the call ended (also closes by itself after IDLE_CLOSE_S without a turn)

Safety: if Deepgram's final pass covers less audio than had been sent when it was requested, or anything fails or
is late, the turn returns no text and the caller falls back to the one-shot REST transcription of the same audio.
"""
import asyncio
import json
import time
from typing import List, Optional, Tuple

from app.config import settings

FINALIZE = object()
CLOSE = object()
KEEPALIVE_S = 4.0       # Deepgram closes a live connection after ~10 s without audio or KeepAlive
IDLE_CLOSE_S = 60.0     # no caller turn for this long: close; the next turn reconnects
BYTES_PER_S = 16000     # 8 kHz, 16-bit mono
COVERAGE_SLACK_S = 0.3  # final pass may end this much short of the audio sent (trailing silence)

# Words worth boosting on education/sales calls (nova-3 "keyterm" prompting)
KEYTERMS = ["fees", "placement", "syllabus", "batches", "admission", "internship", "WhatsApp", "brochure", "EMI"]


def streaming_enabled() -> bool:
    return (bool(getattr(settings, "STT_STREAMING", False))
            and getattr(settings, "STT_ENGINE", "").lower() == "deepgram"
            and bool(getattr(settings, "DEEPGRAM_API_KEY", None)))


def _language_key(language_hint: Optional[str]) -> Optional[str]:
    from app.services.ai import languages as langs
    return langs.normalize(language_hint) if langs.is_other(language_hint) else None


def _url(locked: Optional[str], sample_rate: int) -> str:
    from app.services.ai import languages as langs
    # English/Hindi/Hinglish: nova-3 "multi" handles code-switching within a sentence. Live audio can't use
    # automatic language detection, so other languages (Tamil, Telugu...) are named once the call is in them.
    lang = langs.LANGUAGES[locked]["deepgram"] if locked else "multi"
    q = (f"model=nova-3&language={lang}&encoding=linear16&sample_rate={sample_rate}&channels=1"
         "&punctuate=true&smart_format=true&interim_results=true&endpointing=false&filler_words=false")
    if not locked:
        q += "".join(f"&keyterm={k}" for k in KEYTERMS)
    return f"wss://api.deepgram.com/v1/listen?{q}"


class DeepgramLiveCall:
    def __init__(self, language_hint: Optional[str] = None, sample_rate: int = 8000):
        self.locked = _language_key(language_hint)
        self.url = _url(self.locked, sample_rate)
        self.queue: asyncio.Queue = asyncio.Queue()
        self.failed = False
        self.closed = False
        self._sent_bytes = 0                 # audio sent on this connection
        self._turn_start_s = 0.0             # stream time where the current turn began
        self._turn_failed = False
        self._finals: List[Tuple[float, str, float]] = []  # (start s, text, confidence), current turn only
        self._covered_s = 0.0                # stream time up to which Deepgram has given final results
        self._finalize_at_s = 0.0            # audio sent when the latest Finalize was requested
        self._requested = 0                  # Finalize messages queued
        self._acked = 0                      # Finalize replies received
        self._sent_since_finalize = False    # Deepgram never answers a Finalize with no new audio behind it
        self._last_turn = time.perf_counter()
        self._turn_opened = time.perf_counter()
        self._changed = asyncio.Event()
        self._task = asyncio.ensure_future(self._run())

    @property
    def usable(self) -> bool:
        return not (self.failed or self.closed)

    def matches(self, language_hint: Optional[str]) -> bool:
        return _language_key(language_hint) == self.locked

    # -------------------------------------------------------------- driving
    def begin_turn(self, initial_audio: bytes = b""):
        self._finals = []
        self._turn_failed = False
        self._turn_start_s = self._sent_bytes / BYTES_PER_S
        self._turn_opened = self._last_turn = time.perf_counter()
        self.send(initial_audio)

    def abandon_turn(self):
        self._finals = []

    def send(self, pcm: bytes):
        if pcm and self.usable:
            self._sent_bytes += len(pcm)
            self._sent_since_finalize = True
            self.queue.put_nowait(pcm)

    def finalize_now(self):
        if self.usable and self._sent_since_finalize:
            self._sent_since_finalize = False
            self._requested += 1
            self._finalize_at_s = self._sent_bytes / BYTES_PER_S
            self.queue.put_nowait(FINALIZE)

    def close(self):
        if not self.closed:
            self.closed = True
            self.queue.put_nowait(CLOSE)

    async def result(self, no_speech_since_finalize: bool, timeout: float = 1.5) -> Tuple[str, str]:
        """Final transcript of the current turn. When the caller said nothing after the early finalize, its reply
        covers the whole turn; otherwise finalize again for the newer audio."""
        if not (no_speech_since_finalize and self._requested):
            self.finalize_now()
        target = self._requested
        deadline = time.perf_counter() + timeout
        while self.usable and not self._turn_failed and self._acked < target:
            left = deadline - time.perf_counter()
            if left <= 0:
                print(f"[STTLive] No final transcript within {timeout}s; falling back")
                self._turn_failed = True
                break
            self._changed.clear()
            try:
                await asyncio.wait_for(self._changed.wait(), timeout=left)
            except asyncio.TimeoutError:
                pass
        self._last_turn = time.perf_counter()
        if self.failed or self._turn_failed or self._acked < target:
            return "", ""
        if self._covered_s + COVERAGE_SLACK_S < self._finalize_at_s:
            # Deepgram answered before processing everything it was sent: the last words would be missing.
            print(f"[STTLive] Final pass covers {self._covered_s:.2f}s of {self._finalize_at_s:.2f}s sent; falling back")
            return "", ""
        raw = " ".join(t for _, t, _ in sorted(self._finals)).strip()
        conf = min((c for _, _, c in self._finals), default=1.0)
        from app.services.ai.stt_engine import finish_deepgram_transcript
        took = round((time.perf_counter() - self._turn_opened) * 1000)
        return finish_deepgram_transcript(raw, conf, None, self.locked, f"Deepgram live ({took}ms turn")

    # -------------------------------------------------------------- connection
    async def _run(self):
        import websockets
        headers = {"Authorization": f"Token {settings.DEEPGRAM_API_KEY}"}
        try:
            try:
                ws = await websockets.connect(self.url, additional_headers=headers, open_timeout=4, max_size=None)
            except TypeError:  # websockets < 14
                ws = await websockets.connect(self.url, extra_headers=headers, open_timeout=4, max_size=None)
        except Exception as e:
            print(f"[STTLive] Could not connect: {type(e).__name__}: {e}")
            self._fail()
            return
        rx = asyncio.ensure_future(self._receive(ws))
        try:
            while True:
                try:
                    item = await asyncio.wait_for(self.queue.get(), timeout=KEEPALIVE_S)
                except asyncio.TimeoutError:
                    if time.perf_counter() - self._last_turn > IDLE_CLOSE_S:
                        break
                    await ws.send(json.dumps({"type": "KeepAlive"}))
                    continue
                if item is CLOSE:
                    break
                if item is FINALIZE:
                    await ws.send(json.dumps({"type": "Finalize"}))
                else:
                    await ws.send(item)
            try:
                await ws.send(json.dumps({"type": "CloseStream"}))
            except Exception:
                pass
        except Exception as e:
            print(f"[STTLive] Send failed: {type(e).__name__}: {e}")
            self._fail()
        finally:
            self.closed = True
            self._changed.set()
            await asyncio.sleep(0.2)  # let the CloseStream reply arrive
            rx.cancel()
            try:
                await ws.close()
            except Exception:
                pass

    async def _receive(self, ws):
        try:
            async for msg in ws:
                if isinstance(msg, bytes):
                    continue
                d = json.loads(msg)
                if d.get("type") != "Results":
                    if d.get("type") == "Error":
                        print(f"[STTLive] Deepgram error: {d}")
                        self._fail()
                    continue
                alt = (d.get("channel", {}).get("alternatives") or [{}])[0]
                if d.get("is_final"):
                    start = float(d.get("start") or 0.0)
                    end = start + float(d.get("duration") or 0.0)
                    self._covered_s = max(self._covered_s, end)
                    text = (alt.get("transcript") or "").strip()
                    if text and end > self._turn_start_s:  # leftovers of an earlier turn are not this turn's
                        self._finals.append((start, text, float(alt.get("confidence", 1.0))))
                if d.get("from_finalize"):
                    self._acked += 1
                self._changed.set()
        except asyncio.CancelledError:
            pass
        except Exception as e:
            print(f"[STTLive] Receive failed: {type(e).__name__}: {e}")
            self._fail()

    def _fail(self):
        self.failed = True
        self._changed.set()
