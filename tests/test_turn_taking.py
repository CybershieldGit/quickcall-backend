"""Turn-taking: VAD end-of-turn, speculative STT reuse, adaptive threshold and unclear-audio policy."""
import asyncio
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.services.voice_agent.turn_taking import (
    FRAME_BYTES, SpeculativeTranscriber, TurnDetector, UnclearAudioPolicy,
)

SPEECH, NOISE = 2500, 150
FRAME = b"\x01\x00" * (FRAME_BYTES // 2)


def feed(det, energy, n, dictating=False):
    events = []
    for _ in range(n):
        ev = det.feed(FRAME, energy, dictating=dictating)
        if ev:
            events.append(ev)
    return events


def test_end_of_turn_after_600ms_with_speculation_first():
    det = TurnDetector(adaptive=False)
    feed(det, NOISE, 10)
    evs = feed(det, SPEECH, 50)                     # 1 s of speech
    assert [e.kind for e in evs] == ["speech_start"]
    evs = feed(det, NOISE, 30)                      # 600 ms silence
    kinds = [e.kind for e in evs]
    assert kinds == ["speculate", "end"]
    spec_idx = None
    # speculative point is 300 ms before the end
    det2 = TurnDetector(adaptive=False)
    feed(det2, SPEECH, 50)
    for i in range(30):
        ev = det2.feed(FRAME, NOISE)
        if ev and ev.kind == "speculate":
            spec_idx = i
    assert spec_idx == 14                           # 15th silent frame = 300 ms
    assert evs[-1].speculation_valid is True
    assert evs[-1].audio_ms >= 1000


def test_resumed_speech_invalidates_speculation():
    det = TurnDetector(adaptive=False)
    feed(det, SPEECH, 40)
    evs = feed(det, NOISE, 16)                      # past the speculative point
    assert [e.kind for e in evs] == ["speculate"]
    evs = feed(det, SPEECH, 10)                     # caller continues the sentence
    assert [e.kind for e in evs] == ["resumed"]
    evs = feed(det, NOISE, 30)
    assert evs[-1].kind == "end" and evs[-1].speculation_valid is True  # re-speculated on the full utterance
    assert evs[-1].audio_ms >= 40 * 20 + 16 * 20 + 10 * 20


def test_short_blips_are_discarded_not_turns():
    det = TurnDetector(adaptive=False)
    evs = feed(det, SPEECH, 5) + feed(det, NOISE, 40)  # 100 ms click
    assert [e.kind for e in evs] == ["speech_start", "discard"]


def test_dictation_waits_longer():
    det = TurnDetector(adaptive=False)
    feed(det, SPEECH, 40)
    evs = feed(det, NOISE, 40, dictating=True)      # 800 ms pause while reading out a number
    assert all(e.kind != "end" for e in evs)
    evs = feed(det, NOISE, 40, dictating=True)
    assert evs[-1].kind == "end"


def test_adaptive_threshold_tracks_line_noise():
    quiet = TurnDetector(adaptive=True)
    feed(quiet, 100, 100)
    assert quiet.threshold == 400                   # soft speakers (500 RMS) are now heard
    noisy = TurnDetector(adaptive=True)
    feed(noisy, 300, 100)
    assert 850 <= noisy.threshold <= 1000           # hiss at 600 RMS no longer opens a turn
    assert feed(noisy, 600, 20) == []


def test_speculative_transcriber_reuses_result():
    calls = []

    async def fake_stt(audio, dictating):
        calls.append(len(audio))
        await asyncio.sleep(0.01)
        return ("what is the fee", "en-IN")

    async def run():
        st = SpeculativeTranscriber(fake_stt)
        st.speculate(b"x" * 6400)
        text, _ = await st.finalize(b"x" * 11200, speculation_valid=True)
        assert text == "what is the fee"
        assert calls == [6400] and st.reused == 1
        st.speculate(b"y" * 6400)
        text, _ = await st.finalize(b"y" * 16000, speculation_valid=False)
        assert calls[-1] == 16000

    asyncio.run(run())


def test_unclear_audio_policy_never_transfers_on_two_blips():
    p = UnclearAudioPolicy()
    assert p.on_unclear(300, can_escalate=True) == "ignore"
    assert p.on_unclear(1200, can_escalate=True) == "reprompt"
    assert p.on_unclear(1200, can_escalate=True) == "reprompt_again"
    assert p.on_unclear(1200, can_escalate=True) == "escalate"
    p.on_clear()
    assert p.on_unclear(1200, can_escalate=False) == "reprompt"
    for _ in range(5):
        assert p.on_unclear(1200, can_escalate=False) == "reprompt_again"


def test_100ms_chunks_end_turn_after_600ms_not_3s():
    det = TurnDetector(adaptive=False)
    big = b"\x01\x00" * 1600                              # 100 ms chunk (Exotel)
    evs = [det.feed(big, SPEECH) for _ in range(10)]      # 1 s speech
    evs = [e for e in (det.feed(big, NOISE) for _ in range(6)) if e]
    assert [e.kind for e in evs] == ["speculate", "end"]  # ends after 6 x 100 ms = 600 ms


def test_barge_in_needs_sustained_speech_not_a_click():
    from app.services.voice_agent.turn_taking import BargeInDetector
    b = BargeInDetector(trigger_ms=80)
    assert b.feed(320, 5000, 800) is False                 # one 20 ms click
    assert b.feed(320, 100, 800) is False
    assert not any(b.feed(320, 100, 800) for _ in range(5))
    assert [b.feed(320, 3000, 800) for _ in range(4)] == [False, False, False, True]
    b2 = BargeInDetector(trigger_ms=80)
    assert b2.feed(1600, 5000, 800) is False                # single loud 100 ms chunk is not enough
    assert b2.feed(1600, 5000, 800) is True
