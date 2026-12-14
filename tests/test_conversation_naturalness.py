"""
Regression tests for conversational behaviour that made the voice agent feel robotic or inattentive:
ordinary questions being transferred, acknowledgements hanging up the call, English callers flipped
to Hinglish, and short answers being met with "sorry, I didn't catch that".
"""
import os
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from app.services.voice_agent.intent_detector import (
    detect_escalation_intent, is_farewell_utterance, is_off_topic_or_troll_query, is_ai_identity_question,
)
from app.services.ai.tts_engine import _detect_sarvam_language
from app.services.ai.llm_service import _SpokenSentenceChunker, build_system_prompt


def test_ordinary_questions_do_not_transfer_the_call():
    for q in [
        "I want to know about admissions",
        "I need placement support",
        "Will a counselor call me back?",
        "I have an issue with Apex triggers",
        "I want to join a developer team after the course",
        "do you give interview support",
        "what does the admissions team need from me",
    ]:
        assert detect_escalation_intent(q) is None, q


def test_explicit_human_requests_still_transfer():
    for q in [
        "can you connect me to a counselor",
        "I want to talk to someone",
        "transfer me please",
        "let me speak to a real person",
        "counselor se baat karao",
        "this is a scam",
    ]:
        assert detect_escalation_intent(q) is not None, q


def test_acknowledgements_mid_call_do_not_hang_up():
    mid_call_agent_line = "The Developer track is 6 months, and it starts from the basics. Are you a fresher?"
    for u in ["thank you", "okay thanks", "no thanks", "no", "ok"]:
        assert is_farewell_utterance(u, last_agent_message=mid_call_agent_line) is False, u
    for u in ["is 6 months enough", "no need of coding?", "mera kaam hai IT mein", "I don't think so, I'm a fresher"]:
        assert is_farewell_utterance(u) is False, u


def test_soft_replies_end_the_call_after_wrap_up_question():
    wrap_up = "Happy to help! Is there anything else you'd like to know?"
    for u in ["no thanks", "no", "thank you", "nothing", "nahi bas"]:
        assert is_farewell_utterance(u, last_agent_message=wrap_up) is True, u
    assert is_farewell_utterance("bye") is True
    assert is_farewell_utterance("ok bye") is True


def test_english_callers_stay_in_english():
    for t in ["Tell me about the course", "Can you send me the details", "Is the par score important?", "Hum, okay"]:
        assert _detect_sarvam_language(t) == "en-IN", t
    for t in ["mujhe fees batao", "kya placement milta hai", "haan ji", "theek hai", "course kitne mahine ka hai"]:
        assert _detect_sarvam_language(t) == "hi-IN", t


def test_hinglish_follow_ups_are_not_treated_as_off_topic():
    for t in ["aur batao", "haan aur batao", "kya chal raha hai"]:
        assert is_off_topic_or_troll_query(t) is None, t


def test_ai_identity_question_detection():
    assert is_ai_identity_question("are you a real person or AI?")
    assert is_ai_identity_question("kya aap robot ho")
    assert not is_ai_identity_question("what is your name")


def test_sentence_chunker_merges_fragments_and_keeps_abbreviations():
    c = _SpokenSentenceChunker()
    out = []
    for d in ["Oh nice", "! A B.Com", " grad, smart move. <think>x</think>Package was 32.5 LPA", " at the top. Want details?"]:
        out += c.feed(d)
    out += c.flush()
    # Interjections ("Oh", "Hmm") are stripped on purpose: they sound awkward when synthesised
    assert out[0] == "Nice! A B.Com grad, smart move."
    assert "32.5 LPA" in out[1]
    assert all("think" not in s for s in out)


def test_prompt_has_human_style_and_no_word_cap():
    p = build_system_prompt("You are Riya.", "facts", tenant_id="cloudintellect", business_name="Cloud Intellect")
    assert "15 to 18 words" not in p.split("These speaking rules override")[0].split("HOW YOU SPEAK")[1]
    assert "HOW YOU SPEAK" in p
    assert "Never claim to be human" in p
    # Universal prompt must not leak one tenant's business into another's
    other = build_system_prompt("You are Tina.", "Dental fillings", tenant_id="tenant_dental", business_name="Smile Clinic")
    assert "Salesforce" not in other and "Nagpur" not in other


def test_syllabus_questions_are_answered_not_turned_into_brochure_offers():
    from app.services.voice_agent.intent_detector import detect_brochure_intent as d
    for q, last in [("I want to know the syllabus", ""), ("Can you tell me the curriculum?", ""),
                    ("Syllabus mein kya kya hai, bata do", ""), ("What study material do you give?", ""),
                    ("yes please", "Would you like to know about the curriculum?"), ("kya job mil jayegi", ""),
                    ("no don't send the brochure", ""), ("brochure mat bhejo", "")]:
        assert d(q, last_agent_message=last) is None, q
    for q, last in [("Send me the brochure", ""), ("Brochure bhej do WhatsApp pe", ""), ("Can you send the syllabus on WhatsApp?", ""),
                    ("details mail kar do", ""), ("Yes", "Would you like me to send the brochure on WhatsApp?"),
                    ("No, send it on email instead", "")]:
        assert d(q, last_agent_message=last) is not None, q


def test_repeat_vs_rephrase_vs_real_question():
    from app.services.voice_agent.agent import classify_repeat_request as c
    assert c("can i repeat the course if i fail") is None
    assert c("im not able to understand coding can i still join") is None
    assert c("i didnt get a job after my bcom") is None
    assert c("sorry can you repeat that") == "repeat"
    assert c("kya bola aapne") == "repeat"
    assert c("samajh nahi aaya") == "rephrase"


def test_language_switch_only_when_caller_asks_agent_to_switch():
    from app.services.voice_agent.agent import detect_language_switch_intent as d
    for q in ["I want to know if classes are in English", "Do you have Hindi speaking trainers?", "My English is weak, can I still join?"]:
        assert d(q) is None, q
    assert d("Can we talk in Hindi?")[0] == "hi-IN"
    assert d("mujhe english nahi aati")[0] == "hi-IN"
    assert d("English please")[0] == "en-IN"


def test_stt_cleanup_keeps_meaningful_short_answers():
    from app.services.ai.stt_engine import _clean_transcript as c
    assert c("ok") == "ok" and c("na") == "na" and c("haan ji") == "haan ji" and c("Yes please") == "Yes please"
    assert c("hmm") == "" and c("um, so what is the fee") == "so what is the fee"


def test_tenant_stt_corrections():
    from app.services.voice_agent.agent import apply_stt_corrections as f
    cfg = {"business_rules": {"stt_corrections": {"phase four": "Salesforce", "s f d c": "SFDC"}}}
    assert f("Is phase four good? and s f d c", cfg) == "Is Salesforce good? and SFDC"
