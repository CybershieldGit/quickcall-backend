"""
Shared turn-taking for the telephony streams (RP Digital SIP and Exotel).

Both stream handlers used to carry their own copy of this logic, with different thresholds and the same bugs
(STT awaited inline in the media loop, caller transferred after two unclear utterances, speech dropped while
the agent was thinking). Everything here is pure, I/O-free logic so it can be unit-tested with synthetic audio.

- TurnDetector: energy VAD with an adaptive noise floor. Emits a *speculative* point shortly before the
  end-of-turn silence elapses so STT can start early, then the real end-of-turn.
- SpeculativeTranscriber: runs STT on the speculative snapshot; if the caller doesn't resume speaking,
  the end-of-turn reuses that result (hides ~250-400ms of STT latency per turn).
- UnclearAudioPolicy: what to do when STT returns nothing (ignore blips, re-prompt, escalate only after 3).
"""
import asyncio
import os
from collections import deque
from dataclasses import dataclass
from typing import Awaitable, Callable, Deque, Optional, Tuple

FRAME_MS = 20
FRAME_BYTES = 320  # 20 ms of 8 kHz 16-bit mono PCM
BYTES_PER_MS = 16


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


# End-of-turn silence. 500 ms keeps replies quick without cutting people off mid-thought (400 starts to clip
# callers who pause between phrases). Speculative STT starts SPECULATIVE_LEAD_MS before it, i.e. 150 ms into a
# pause, so a warm transcription (~0.3 s) is usually finished by the time the turn is confirmed.
END_SILENCE_MS = _env_int("VAD_END_SILENCE_MS", 500)
DICTATION_SILENCE_MS = _env_int("VAD_DICTATION_SILENCE_MS", 1400)
SPECULATIVE_LEAD_MS = _env_int("VAD_SPECULATIVE_LEAD_MS", 350)
MIN_SPEECH_MS = _env_int("VAD_MIN_SPEECH_MS", 320)
MAX_TURN_MS = _env_int("VAD_MAX_TURN_MS", 25000)  # Sarvam REST STT accepts up to ~30 s per request
BASE_THRESHOLD = _env_int("VAD_ENERGY_THRESHOLD", 600)
ADAPTIVE = os.getenv("VAD_ADAPTIVE", "true").lower() in ("true", "1", "yes")
MIN_THRESHOLD = _env_int("VAD_MIN_THRESHOLD", 400)
MAX_THRESHOLD = _env_int("VAD_MAX_THRESHOLD", 1000)
NOISE_MULTIPLIER = float(os.getenv("VAD_NOISE_MULTIPLIER", "3.0"))


@dataclass
class TurnEvent:
    kind: str  # "speech_start" | "speculate" | "resumed" | "end" | "discard"
    audio: bytes = b""
    speculation_valid: bool = False  # for "end": no new speech since the speculative snapshot

    @property
    def audio_ms(self) -> int:
        return len(self.audio) // BYTES_PER_MS


class TurnDetector:
    """Frame-by-frame caller turn detection. Feed only while the caller has the floor (agent silent)."""

    def __init__(
        self,
        end_silence_ms: int = END_SILENCE_MS,
        dictation_silence_ms: int = DICTATION_SILENCE_MS,
        speculative_lead_ms: int = SPECULATIVE_LEAD_MS,
        min_speech_ms: int = MIN_SPEECH_MS,
        max_turn_ms: int = MAX_TURN_MS,
        speech_trigger_ms: int = 60,
        base_threshold: int = BASE_THRESHOLD,
        adaptive: bool = ADAPTIVE,
        min_threshold: int = MIN_THRESHOLD,
        max_threshold: int = MAX_THRESHOLD,
        preroll_frames: int = 10,
    ):
        self.end_silence_ms = end_silence_ms
        self.dictation_silence_ms = dictation_silence_ms
        self.speculative_lead_ms = speculative_lead_ms
        # Minimum *voiced* audio for a real turn. (The old check measured the whole buffer, trailing silence
        # included, so 600 ms of silence alone passed it and every click/cough became an STT call.)
        # All timing is in milliseconds derived from chunk length, so 20 ms (SIP bridge) and 100 ms (Exotel)
        # chunks behave the same. Counting frames made Exotel wait 30 x 100 ms = 3 s before every reply.
        self.min_voiced_ms = min_speech_ms
        self.max_turn_bytes = max_turn_ms * BYTES_PER_MS
        self.speech_trigger_ms = speech_trigger_ms
        self.preroll_ms = preroll_frames * FRAME_MS
        self.base_threshold = base_threshold
        self.adaptive = adaptive
        self.min_threshold = min_threshold
        self.max_threshold = max_threshold
        self.preroll: Deque[bytes] = deque()
        self.noise_floor: Optional[float] = None
        self.reset()

    # ------------------------------------------------------------------ state
    def reset(self):
        self.speaking = False
        self.buffer = bytearray()
        self.speech_ms = 0
        self.silence_ms = 0
        self.voiced_ms = 0
        self.speculated = False

    @property
    def threshold(self) -> int:
        if not self.adaptive or self.noise_floor is None:
            return self.base_threshold
        return int(min(self.max_threshold, max(self.min_threshold, self.noise_floor * NOISE_MULTIPLIER)))

    def _update_noise_floor(self, energy: int):
        if self.noise_floor is None:
            self.noise_floor = float(max(energy, 50))
        else:
            self.noise_floor = 0.95 * self.noise_floor + 0.05 * max(energy, 50)

    def start_from_frames(self, frames, prefix_audio: bytes = b""):
        """Caller started talking over the agent (barge-in): open a turn seeded with the recent frames."""
        self.reset()
        self.speaking = True
        self.buffer.extend(prefix_audio)
        for f in frames:
            self.buffer.extend(f)
        # Interrupting speech was already confirmed by the barge-in detector; prefix audio is a real utterance.
        self.voiced_ms = sum(len(f) for f in frames) // BYTES_PER_MS + len(prefix_audio) // BYTES_PER_MS
        self.preroll.clear()

    # ------------------------------------------------------------------ feed
    def feed(self, frame: bytes, energy: int, dictating: bool = False) -> Optional[TurnEvent]:
        frame_ms = max(1, len(frame) // BYTES_PER_MS)
        is_speech = energy >= self.threshold

        if not self.speaking:
            self.preroll.append(frame)
            while sum(len(f) for f in self.preroll) > self.preroll_ms * BYTES_PER_MS and len(self.preroll) > 1:
                self.preroll.popleft()
            if is_speech:
                self.speech_ms += frame_ms
                self.silence_ms = 0
                if self.speech_ms >= self.speech_trigger_ms:
                    self.speaking = True
                    self.voiced_ms = self.speech_ms
                    for f in self.preroll:
                        self.buffer.extend(f)
                    self.preroll.clear()
                    return TurnEvent("speech_start")
            else:
                self.silence_ms += frame_ms
                if self.silence_ms > 40:
                    self.speech_ms = 0
                self._update_noise_floor(energy)
            return None

        # Caller has the floor
        self.buffer.extend(frame)
        if is_speech:
            self.silence_ms = 0
            self.voiced_ms += frame_ms
            if self.speculated:
                self.speculated = False
                return TurnEvent("resumed")
        else:
            self.silence_ms += frame_ms

        limit_ms = self.dictation_silence_ms if dictating else self.end_silence_ms

        if self.silence_ms >= limit_ms or len(self.buffer) >= self.max_turn_bytes:
            audio = bytes(self.buffer)
            valid = self.speculated
            voiced = self.voiced_ms
            self.reset()
            if voiced < self.min_voiced_ms:
                return TurnEvent("discard", audio)
            return TurnEvent("end", audio, speculation_valid=valid)

        spec_at = max(frame_ms, limit_ms - self.speculative_lead_ms)
        if not self.speculated and self.silence_ms >= spec_at and self.voiced_ms >= self.min_voiced_ms:
            self.speculated = True
            return TurnEvent("speculate", bytes(self.buffer))
        return None


class BargeInDetector:
    """
    Detects the caller talking over the agent (or resuming while it's thinking). Duration-based so it behaves the
    same for 20 ms and 100 ms chunks; requires at least two loud chunks so a single click can't interrupt.
    """

    def __init__(self, trigger_ms: int = 80):
        self.trigger_ms = trigger_ms
        self.loud_ms = 0
        self.loud_chunks = 0

    def reset(self):
        self.loud_ms = 0
        self.loud_chunks = 0

    def feed(self, frame_len: int, energy: int, threshold: int, enabled: bool = True) -> bool:
        frame_ms = max(1, frame_len // BYTES_PER_MS)
        if enabled and energy >= threshold:
            self.loud_ms += frame_ms
            self.loud_chunks += 1
            if self.loud_ms >= self.trigger_ms and self.loud_chunks >= 2:
                self.reset()
                return True
        else:
            # Gentle decay so syllable gaps don't wipe out the count
            self.loud_ms = max(0, self.loud_ms - frame_ms)
            self.loud_chunks = max(0, self.loud_chunks - 1)
        return False


TranscribeFn = Callable[[bytes, bool], Awaitable[Tuple[str, str]]]


def _ignore_result(task: "asyncio.Task"):
    if not task.cancelled():
        task.exception()  # mark any error as seen so asyncio doesn't log "exception never retrieved"


# Every early transcription is billed, used or not. A caller who pauses again and again mid-sentence would have the same
# growing audio billed each time, so after this many wasted ones the turn is transcribed once, at its end (~0.3 s later).
MAX_WASTED_PER_TURN = _env_int("STT_MAX_WASTED_PER_TURN", 2)


class SpeculativeTranscriber:
    """Starts STT on the speculative snapshot and reuses it at end-of-turn when the caller didn't resume."""

    def __init__(self, transcribe: TranscribeFn, timeout_s: float = 3.0, live_factory=None):
        self._transcribe = transcribe
        self._task: Optional[asyncio.Task] = None
        self.timeout_s = timeout_s
        self.reused = 0
        self.wasted = 0
        self._wasted_this_turn = 0
        # Streaming STT (optional): live_factory() returns a live session for a new turn, or None when streaming
        # is off. While a live session is open, the one-shot speculative upload is skipped.
        self._live_factory = live_factory
        self.live = None

    # ---------------------------------------------------------------- streaming
    # live_factory() returns the call's live STT connection (reused across turns, reopened when needed), or None
    # when streaming is off.
    def prepare_live(self):
        """Open the call's live connection early (e.g. during the greeting) so the first turn doesn't wait for it."""
        if self._live_factory is not None:
            try:
                self._live_factory()
            except Exception as e:  # noqa: BLE001
                print(f"[TurnTaking] Live STT unavailable: {e}")

    def start_live(self, initial_audio: bytes = b""):
        """Caller started a turn: stream it, starting with the audio buffered so far."""
        self.end_live()
        if self._live_factory is None:
            return
        try:
            self.live = self._live_factory()
        except Exception as e:  # noqa: BLE001
            print(f"[TurnTaking] Live STT unavailable: {e}")
            self.live = None
        if self.live is not None:
            self.live.begin_turn(initial_audio)

    def feed_live(self, frame: bytes):
        if self.live is not None:
            self.live.send(frame)

    def end_live(self):
        """Turn discarded or replaced: forget its text (the connection stays open for the next turn)."""
        if self.live is not None:
            self.live.abandon_turn()
            self.live = None

    # ---------------------------------------------------------------- one-shot
    def speculate(self, audio: bytes, dictating: bool = False):
        if self.live is not None and not self.live.failed:
            self.live.finalize_now()  # ask for the final text now, while the pause is being confirmed
            return
        self.invalidate()
        if self._wasted_this_turn >= MAX_WASTED_PER_TURN:
            return
        self._task = asyncio.ensure_future(self._transcribe(audio, dictating))

    def invalidate(self):
        # Let an outdated speculative request finish in the background instead of cancelling it: cancelling an
        # in-flight HTTP request closes its connection, and the next transcription then paid ~1 s to reconnect.
        # The audio is billed either way; only the result is ignored.
        if self._task is not None:
            self._wasted_this_turn += 1
        if self._task is not None and not self._task.done():
            self.wasted += 1
            self._task.add_done_callback(_ignore_result)
        self._task = None

    async def finalize(self, audio: bytes, speculation_valid: bool, dictating: bool = False) -> Tuple[str, str]:
        live, self.live = self.live, None
        if live is not None:
            try:
                result = await live.result(no_speech_since_finalize=speculation_valid)
                if result and result[0]:
                    self.reused += 1
                    return result
            except Exception as e:  # noqa: BLE001 - fall back to the one-shot upload below
                print(f"[TurnTaking] Live STT failed ({e}); using one-shot transcription")
        task, self._task = self._task, None
        self._wasted_this_turn = 0
        if speculation_valid and task is not None:
            try:
                result = await asyncio.wait_for(task, timeout=self.timeout_s)
                if result and result[0]:
                    self.reused += 1
                    return result
            except (asyncio.TimeoutError, asyncio.CancelledError):
                pass
            except Exception as e:  # noqa: BLE001 - provider errors fall through to a fresh attempt
                print(f"[TurnTaking] Speculative STT failed ({e}); retrying on final audio")
        elif task is not None and not task.done():
            task.add_done_callback(_ignore_result)  # don't cancel: keeps the STT connection warm (see invalidate)
        try:
            return await asyncio.wait_for(self._transcribe(audio, dictating), timeout=self.timeout_s)
        except asyncio.TimeoutError:
            print(f"[TurnTaking] STT timed out after {self.timeout_s}s")
        except Exception as e:  # noqa: BLE001
            print(f"[TurnTaking] STT error: {e}")
        return "", ""


class UnclearAudioPolicy:
    """
    Decides what to do when a caller turn produced no usable transcript.
    Old behaviour transferred the call to a human after just two unclear utterances (a cough, a TV, a horn).
    """

    def __init__(self, min_audio_ms_to_prompt: int = 700, escalate_after: int = 3):
        self.min_audio_ms_to_prompt = min_audio_ms_to_prompt
        self.escalate_after = escalate_after
        self.count = 0

    def on_clear(self):
        self.count = 0

    def on_unclear(self, audio_ms: int, can_escalate: bool) -> str:
        """Returns 'ignore' | 'reprompt' | 'reprompt_again' | 'escalate'."""
        if audio_ms < self.min_audio_ms_to_prompt:
            return "ignore"  # short blip: cough, click, background noise. Stay quiet and keep listening.
        self.count += 1
        if self.count == 1:
            return "reprompt"
        if self.count >= self.escalate_after and can_escalate:
            self.count = 0
            return "escalate"
        return "reprompt_again"


def tail_frames(frames, ms: int):
    """The most recent frames covering about `ms` milliseconds (works for any chunk size)."""
    out, total = [], 0
    for f in reversed(list(frames)):
        out.append(f)
        total += len(f) // BYTES_PER_MS
        if total >= ms:
            break
    return list(reversed(out))
