"""Callback details: only real answers are stored, questions get answered, and the call is never ended by the form."""
import asyncio

import pytest

from app.services.ai import llm_service as _llm  # noqa: F401  (import order: avoids a circular import)
from app.services.voice_agent import agent as ag
from app.services.voice_agent import lead_capture as lc


@pytest.mark.parametrize("said,name", [
    ("Rahul", "Rahul"), ("Rahul?", "Rahul"), ("mera naam Rahul Sharma hai", "Rahul Sharma"), ("My name is Priya.", "Priya"),
    ("ji, main Amit bol raha hoon", "Amit"), ("haan Neha", "Neha"), ("This is Vikram Singh", "Vikram Singh"),
    ("मेरा नाम राहुल है", "राहुल"), ("I am Sana", "Sana"),
    ("Fees kitni hai?", None), ("Weekend batch hai kya", None), ("hello?", None), ("nahi", None), ("kya?", None),
    ("mujhe counselor se baat karni hai", None), ("ek minute", None), ("98765", None), ("haan ji", None), ("", None),
])
def test_names(said, name):
    assert lc.extract_name(said) == name


def _sess(**kw):
    return {"language": "hi-IN", "state": "LEAD_CAPTURE", "lead_step": "name", "caller_number": "+919876543210", **kw}


def test_question_is_answered_not_stored_as_the_name():
    s = _sess()
    t = lc.next_turn(s, "Fees kitni hai?", False)
    assert t["answer_first"] and not t["done"] and "naam" in t["say"] and not s.get("lead_name")
    assert "Rahul" in lc.next_turn(s, "Rahul", False)["say"] and s["lead_step"] == "phone"
    lc.next_turn(s, "haan isi number par", False)
    assert s["lead_phone"] == "+919876543210" and s["lead_step"] == "reason"
    t = lc.next_turn(s, "fees ke baare mein", False)
    assert t["done"] and not t["answer_first"] and s["lead_reason"] == "fees ke baare mein"


def test_stops_asking_a_caller_who_only_wants_answers():
    s = _sess()
    for _ in range(lc.MAX_DETOURS):
        assert lc.next_turn(s, "placement milta hai kya?", False)["say"]
    t = lc.next_turn(s, "course kitne mahine ka hai?", False)
    assert t == {"say": "", "answer_first": True, "done": True}


def test_other_number_and_number_in_pieces():
    s = _sess(lead_step="phone")
    assert "Kis number" in lc.next_turn(s, "nahi, dusra number", False)["say"]
    assert lc.next_turn(s, "nine eight one zero five", False)["say"].startswith("Ji")
    lc.next_turn(s, "four three two one six", False)
    assert s["lead_phone"] == "+919810543216" and s["lead_step"] == "reason"


def test_unknown_caller_number_is_asked_for_and_gibberish_moves_on():
    s = _sess(lead_step="phone", caller_number="unknown")
    assert "Kis number" in lc.ask(s, "phone", False)
    lc.next_turn(s, "hmm", False)
    lc.next_turn(s, "hmm", False)
    assert s["lead_step"] == "reason"


def test_refusing_a_name_is_accepted():
    s = _sess()
    assert "Koi baat nahi" in lc.next_turn(s, "naam nahi batana", False)["say"] and s["lead_step"] == "phone"


@pytest.fixture()
def agent(monkeypatch):
    leads, ended = [], []
    monkeypatch.setattr(ag, "log_lead", lambda **k: leads.append(k))
    monkeypatch.setattr(ag, "log_call_end", lambda cid, tag, tr: ended.append(tag))
    for n in ("log_transcript", "log_call_start"):
        monkeypatch.setattr(ag, n, lambda *a, **k: None)
    monkeypatch.setattr(ag, "save_session", lambda *a, **k: True)
    monkeypatch.setattr(ag, "detect_language_switch_intent", lambda *a, **k: None)

    async def fake_llm(session, q, spoken=True, reserve_chars=0):
        yield "Fees course par depend karti hai."
        yield "Kaunsa course dekh rahe hain?"
    monkeypatch.setattr(ag, "call_llm_stream", fake_llm)
    a = ag.VoiceAgent.__new__(ag.VoiceAgent)
    a.call_id, a.tenant_id, a.agent_id, a.config = "t1", "t", "a", {"business_name": "Test"}
    a.session = _sess(history=[], turn_index=5, config=a.config, state="ESCALATION_ATTEMPT", escalation_attempted=True)
    a.leads, a.ended = leads, ended
    return a


def _say(a, text):
    async def run():
        return [x async for x in a.stream_turn(text)]
    return asyncio.run(run())


def test_full_conversation_never_hangs_up(agent):
    _say(agent, "hello")
    out = _say(agent, "Fees kitni hai?")
    lines = [o[0] for o in out]
    assert lines[0].startswith("Fees course") and "naam" in lines[-1]
    assert not any("Kaunsa course" in l for l in lines)  # one question at a time
    assert not any(o[1] for o in out)
    _say(agent, "Rahul")
    assert agent.session["language"] == "hi-IN"
    _say(agent, "haan isi par")
    out = _say(agent, "fees")
    assert not any(o[1] for o in out) and agent.session["state"] == "MAIN_LOOP" and not agent.ended
    assert [(l["name"], l["phone"], l["reason"]) for l in agent.leads] == [("Rahul", "+919876543210", "fees")]
    agent.save_pending_lead()
    assert len(agent.leads) == 1


def test_hanging_up_halfway_still_saves_the_callback(agent):
    _say(agent, "hello")
    _say(agent, "Rahul")
    agent.save_pending_lead()
    assert agent.leads[0]["name"] == "Rahul" and agent.leads[0]["phone"] == "+919876543210"
