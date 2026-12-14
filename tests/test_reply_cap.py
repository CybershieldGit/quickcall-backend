"""No spoken reply may exceed the limits, whatever the model sends: voice is billed per character."""
import asyncio
import random
from types import SimpleNamespace as NS

import pytest

from app.services.ai import llm_service as L

LONG_LIST = "Is course mein " + ", ".join(f"topic number {i}" for i in range(80))
CASES = {
    "one endless sentence": [LONG_LIST],
    "short opener then endless sentence": ["Haan bilkul, ye course sahi rahega.", LONG_LIST],
    "many sentences": ["This is a fairly normal sentence about the course."] * 40,
    "numbers written out when spoken": ["The fee is ₹1,45,000 and the number is 9876543210 and 9876543211 and ₹2,75,500 today."] * 9,
    "one word without spaces": ["a" * 3000],
}


def _run(sentences, reserve=0, spoken=True):
    async def fake(session, q):
        for s in sentences:
            yield s
    orig = L._call_llm_stream_uncapped
    L._call_llm_stream_uncapped = fake

    async def go():
        return [x async for x in L.call_llm_stream({"language": "hi-IN"}, "q", spoken=spoken, reserve_chars=reserve)]
    try:
        return asyncio.run(go())
    finally:
        L._call_llm_stream_uncapped = orig


def _ok(out, limit=L.MAX_SPOKEN_CHARS):
    assert len(out) <= L.MAX_SPOKEN_SENTENCES
    assert sum(len(x.split()) for x in out) <= L.MAX_SPOKEN_WORDS
    assert sum(L._billed_chars(x) for x in out) <= limit


@pytest.mark.parametrize("name", CASES)
def test_limits_hold(name):
    out = _run(CASES[name])
    _ok(out)
    _ok([L.cap_spoken_text(" ".join(CASES[name]))])
    if name != "one word without spaces":
        assert len(" ".join(out).split()) >= 10  # shortened, not silenced


def test_random_replies_never_exceed_the_limits():
    rnd = random.Random(7)
    words = ["course", "fees", "₹45,000", "2024", "placement,", "और", "कोर्स", "aur", "95%", "B.Com", "counselor", "3-6", "offline,"]
    for _ in range(300):
        reply = [" ".join(rnd.choices(words, k=rnd.randint(1, 90))) + rnd.choice([".", "?", "।", ""]) for _ in range(rnd.randint(1, 9))]
        _ok(_run(reply))
        _ok([L.cap_spoken_text(" ".join(reply))])
        _ok(_run(reply, reserve=100), L.MAX_SPOKEN_CHARS - 100)


def test_normal_reply_is_untouched():
    r = ["Haan bilkul, ye course 6 months ka hai.", "Aap online ya offline dono tarah se kar sakte hain.", "Kaunsa mode sahi rahega?"]
    assert _run(r) == r
    assert L.cap_spoken_text(" ".join(r)) == " ".join(r)


def test_shortened_sentence_ends_cleanly():
    out = _run([LONG_LIST])[0]
    assert out.endswith(".") and not out.endswith(",.")


def test_hindi_full_stop_splits_sentences():
    c = L._SpokenSentenceChunker()
    got = c.feed("हाँ, यह कोर्स छह महीने का है और ऑनलाइन भी है। आप कौन सा कोर्स देख रहे हैं? ")
    assert len(got) == 2


def test_text_chat_is_not_cut():
    assert len(_run(CASES["many sentences"], spoken=False)) == 40


def test_groq_is_stopped_when_the_cap_is_reached(monkeypatch):
    state = {"sent": 0, "closed": False}

    class Stream:
        async def close(self):
            state["closed"] = True

        async def __aiter__(self):
            for _ in range(200):
                state["sent"] += 1
                yield NS(choices=[NS(delta=NS(content="This is a fairly normal sentence about the course. "))])

    async def create(**kw):
        return Stream()
    monkeypatch.setattr(L, "get_async_groq_client", lambda: NS(chat=NS(completions=NS(create=create))))
    monkeypatch.setattr(L, "_build_voice_messages", lambda *a: ("", []))
    monkeypatch.setattr(L.settings, "GROQ_API_KEY", "x")

    async def go():
        return [x async for x in L.call_llm_stream({"language": "en-IN"}, "q")]
    _ok(asyncio.run(go()))
    assert state["closed"] and state["sent"] < 10
