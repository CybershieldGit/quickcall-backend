"""Jumbled caller speech (conference rooms, several voices) is never interpreted: the agent asks once, then suggests a
quieter place or a callback. The model signals it with UNCLEAR_AUDIO; the marker itself is never spoken or shown."""
import asyncio

from app.services.ai import llm_service as L


def _run(session, replies, spoken=True):
    async def fake(session, q):
        for r in replies:
            yield r

    async def go():
        orig = L._call_llm_stream_uncapped
        L._call_llm_stream_uncapped = fake
        try:
            return [x async for x in L.call_llm_stream(session, "jumbled words", spoken=spoken)]
        finally:
            L._call_llm_stream_uncapped = orig
    return asyncio.run(go())


def test_ask_once_then_noisy_place_message_then_reset():
    s = {"language": "hi-IN"}
    first = _run(s, ["UNCLEAR_AUDIO"])
    assert first == ["Sorry, main theek se samajh nahi paayi. Ek baar phir se bolenge?"]
    second = _run(s, ["UNCLEAR_AUDIO"])
    assert "noise" in second[0] and "call kar lenge" in second[0] and "UNCLEAR" not in second[0]
    assert s["unclear_streak"] == 2
    normal = _run(s, ["Haan, weekend batch available hai."])
    assert normal == ["Haan, weekend batch available hai."] and s["unclear_streak"] == 0


def test_english_and_chat_variants_never_show_the_marker():
    s = {"language": "en-IN", "unclear_streak": 1}
    out = _run(s, ["UNCLEAR_AUDIO"])
    assert "quieter spot" in out[0] and "call you back" in out[0]
    chat = _run({"language": "en-IN"}, ["UNCLEAR_AUDIO"], spoken=False)
    assert "UNCLEAR" not in chat[0] and "write it again" in chat[0]


def test_rule_is_in_every_turn_prompt():
    note = L._call_stage_note({"language": "hi-IN"})
    assert L.UNCLEAR_MARKER in note and "NOISY LINE CHECK" in note


def test_gender_and_placement_promises_are_corrected():
    female = {"config": {"voice_id": "bulbul:ritu"}}
    male = {"config": {"voice_id": "bulbul:rahul"}}
    assert L._fix_reply("Aanya bol raha/rahi hoon. Kaise madad kar sakta/ sakti hoon?", female) == \
        "Aanya bol rahi hoon. Kaise madad kar sakti hoon?"
    assert L._fix_reply("Main samjha deta hoon, detail mein batata hoon.", female) == \
        "Main samjha deti hoon, detail mein batati hoon."
    assert L._fix_reply("Main bata rahi hoon.", male) == "Main bata raha hoon."
    assert L._fix_reply("Kitna time lagta hai?", female) == "Kitna time lagta hai?"      # not first person
    assert "100%" not in L._fix_reply("Humari 100% placement assistance hai.", female)
    assert "guarantee" not in L._fix_reply("We offer guaranteed placement and a job guarantee.", female)
    assert "90% success rate" in L._fix_reply("90% success rate hai.", female)        # real figures untouched


def test_gender_and_promise_rules_are_in_the_turn_prompt():
    note = L._call_stage_note({"language": "hi-IN", "config": {"voice_id": "bulbul:ritu"}})
    assert "you are a woman" in note and "never say 100% placement" in note


def test_salary_rule_separates_highest_from_average():
    note = L._call_stage_note({"language": "hi-IN", "config": {"voice_id": "bulbul:ritu"}})
    assert "highest package" in note and "never as what most or all students get" in note
