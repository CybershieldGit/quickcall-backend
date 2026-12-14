"""Operating cost per call: Groq + Sarvam only, metered from what was really sent."""
import asyncio

import pytest
from sqlalchemy import create_engine, text

from app.services.ai import tts_engine as T
from app.services.telemetry import call_cost as C
from app.services.telemetry import call_logger
from app.services.voice_agent.turn_taking import MAX_WASTED_PER_TURN, SpeculativeTranscriber


def test_typical_minute_is_on_target():
    s = {"tts_characters": 595, "tts_billable_characters": 595}
    for _ in range(4):
        C.meter_stt(s, 4 * 16000)
        C.meter_llm(s, "openai/gpt-oss-20b", 17000, 150)
    c = C.compute(s, 60, 595, 120, 4, "sarvam")
    assert C.TARGET - C.BAND <= c["per_min"] <= C.TARGET + C.BAND
    assert c["tts"] == pytest.approx(1.785) and c["stt"] == pytest.approx(16 * 30 / 3600, abs=1e-3)
    assert c["total"] == pytest.approx(c["tts"] + c["stt"] + c["groq"], abs=1e-3)


def test_cached_lines_and_free_voice_cost_nothing():
    assert C.compute({"tts_characters": 500, "tts_billable_characters": 0}, 60, 500, 0, 1, "sarvam")["tts"] == 0
    assert C.compute({"tts_characters": 500, "tts_billable_characters": 500}, 60, 500, 0, 1, "edge")["tts"] == 0
    assert C.compute({}, 60, 500, 0, 1, "sarvam")["tts"] == pytest.approx(1.5)  # nothing metered: transcript estimate


def test_cost_is_stored_once_and_never_in_client_notes(monkeypatch):
    eng = create_engine("sqlite://")
    with eng.connect() as conn:
        conn.execute(text("CREATE TABLE call_transcripts (call_id TEXT, speaker TEXT, text TEXT)"))
        conn.execute(text("CREATE TABLE call_costs (call_id TEXT PRIMARY KEY, tenant_id TEXT, duration_seconds FLOAT, tts_cost FLOAT, "
                          "stt_cost FLOAT, groq_cost FLOAT, total_cost FLOAT, tts_billed_chars INT, stt_seconds FLOAT, llm_tokens INT, "
                          "voice_engine TEXT, created_at TIMESTAMP)"))
        conn.execute(text("INSERT INTO call_transcripts VALUES ('c1','agent','Hello there'),('c1','caller','hi')"))
        monkeypatch.setattr("app.core.session_store.get_session", lambda cid: {"tenant_id": "t"})
        for _ in range(2):
            call_logger.log_raw_operational_cost(conn, "c1", 30.0, "completed")
        assert conn.execute(text("SELECT count(*), max(tenant_id) FROM call_costs")).fetchone() == (1, "t")


def test_repeated_pauses_do_not_bill_the_same_audio_again_and_again():
    uploads = []

    async def stt(audio, dictating):
        uploads.append(len(audio))
        return "text", "en-IN"

    async def go():
        st = SpeculativeTranscriber(stt)
        for i in range(1, 9):
            st.speculate(b"\0" * 16000 * i)
            await asyncio.sleep(0)
            st.invalidate()
        first = await st.finalize(b"\0" * 160000, False)
        n = len(uploads)
        st.speculate(b"\0" * 16000)  # next turn: early transcription is back
        second = await st.finalize(b"\0" * 16000, True)
        return first, n, second
    first, n, second = asyncio.run(go())
    assert first == second == ("text", "en-IN")
    assert n == MAX_WASTED_PER_TURN + 1 and len(uploads) == n + 1


@pytest.mark.parametrize("sarvam_ok,bought_twice", [(True, False), (False, True)])
def test_fixed_lines_are_bought_once_across_restarts(monkeypatch, tmp_path, sarvam_ok, bought_twice):
    calls = []

    async def voice(*a, **k):
        calls.append(1)
        if sarvam_ok:
            T._SARVAM_SPOKE.get()["ok"] = True
        for _ in range(5):
            yield b"\x10\x20" * 320
    monkeypatch.setattr(T, "STATIC_CLIP_DIR", str(tmp_path))
    monkeypatch.setattr(T, "_stream_sarvam_ws_pcm", voice)
    monkeypatch.setattr(T, "cartesia_primary", lambda: False)
    monkeypatch.setattr(T.settings, "TTS_ENGINE", "sarvam")
    monkeypatch.setattr(T.settings, "SARVAM_API_KEY", "x")

    async def start(warm=True):
        T._AUDIO_CHUNK_CACHE.clear()
        token = T.TTS_PATIENT.set(warm)
        try:
            return b"".join([c async for c in T.stream_synthesize_pcm("A fixed greeting line for the test.")])
        finally:
            T.TTS_PATIENT.reset(token)
    one, two = asyncio.run(start()), asyncio.run(start())
    assert one == two and one
    assert (len(calls) == 2) == bought_twice
    T._AUDIO_CHUNK_CACHE.clear()


def test_live_replies_are_not_written_to_disk(monkeypatch, tmp_path):
    async def voice(*a, **k):
        yield b"\x10\x20" * 320
    monkeypatch.setattr(T, "STATIC_CLIP_DIR", str(tmp_path / "x"))
    monkeypatch.setattr(T, "_stream_sarvam_ws_pcm", voice)
    monkeypatch.setattr(T, "cartesia_primary", lambda: False)
    monkeypatch.setattr(T.settings, "TTS_ENGINE", "sarvam")
    monkeypatch.setattr(T.settings, "SARVAM_API_KEY", "x")

    async def go():
        return [c async for c in T.stream_synthesize_pcm("Thank you Rahul, I have noted that.")]
    assert asyncio.run(go()) and not (tmp_path / "x").exists()
    T._AUDIO_CHUNK_CACHE.clear()


@pytest.mark.parametrize("production", [True, False])
def test_fillers_use_the_same_voice_as_the_answers(monkeypatch, production):
    async def sarvam(*a, **k):
        yield b"\x10\x20" * 320

    async def edge(*a, **k):
        raise AssertionError("filler spoken in the stand-in voice")
    monkeypatch.setattr(T, "_stream_sarvam_ws_pcm", sarvam)
    monkeypatch.setattr(T, "_synthesize_edge_tts_pcm", edge)
    monkeypatch.setattr(T, "cartesia_primary", lambda: False)
    for k, v in (("TTS_ENGINE", "sarvam"), ("SARVAM_API_KEY", "x"), ("IS_PRODUCTION", production)):
        monkeypatch.setattr(T.settings, k, v)
    assert asyncio.run(T.synthesize_pcm("Ji bilkul!"))
