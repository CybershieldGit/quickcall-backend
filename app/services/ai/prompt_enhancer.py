"""
Prompt Enhancer service: turns a short rough description or draft prompt into a
structured, natural-sounding voice agent persona and welcome greeting.
"""
import json
from typing import Dict, Optional
from app.config import settings


def _fallback_enhance(
    prompt: str,
    business_name: str,
    agent_name: str,
    role_title: str,
    language: str,
) -> Dict[str, str]:
    base = (prompt or "").strip()
    b_name = business_name or "our company"
    a_name = agent_name or "Aanya"
    role = role_title or "Customer Advisor"
    topic_line = f"Focus specifically on: {base}\n" if base else ""
    enhanced = (
        f"You are {a_name}, a warm, concise, and knowledgeable {role} at {b_name}.\n"
        f"{topic_line}"
        "Guidelines:\n"
        "- Speak naturally in short, conversational sentences (1-2 sentences per turn) suitable for phone calls.\n"
        "- Answer strictly from verified company knowledge; never invent prices, dates, or policies.\n"
        "- Ask one clear follow-up question at a time to understand the caller's needs.\n"
        "- If the caller asks for a human or needs specialized help, politely offer to connect them."
    )
    if (language or "").startswith("hi"):
        greeting = f"Namaste! Main {a_name} bol rahi hoon {b_name} se. Aaj main aapki kya sahayata kar sakti hoon?"
    else:
        greeting = f"Hello! This is {a_name} from {b_name}. How can I help you today?"
    return {"enhanced_prompt": enhanced, "suggested_greeting": greeting}


def enhance_agent_prompt(
    prompt: str,
    business_name: str = "",
    agent_name: str = "Aanya",
    role_title: str = "Customer Advisor",
    language: str = "en-IN",
) -> Dict[str, str]:
    """Uses Groq LLM (with deterministic fallback) to enhance a voice agent prompt and greeting."""
    raw = (prompt or "").strip()
    if not settings.GROQ_API_KEY:
        return _fallback_enhance(raw, business_name, agent_name, role_title, language)

    try:
        from groq import Groq
        client = Groq(api_key=settings.GROQ_API_KEY, timeout=8.0)
        sys_msg = (
            "You are an expert AI voice agent prompt engineer. "
            "Given a business name, agent name, role, language, and a draft prompt or short description, "
            "rewrite it into a clear, production-ready voice AI system prompt (concise, phone-friendly, grounded, "
            "1-2 sentence turns, no hallucination) AND a natural 1-sentence welcome greeting. "
            "Respond strictly as JSON with keys: \"enhanced_prompt\" and \"suggested_greeting\"."
        )
        user_msg = json.dumps({
            "business_name": business_name or "the business",
            "agent_name": agent_name or "Aanya",
            "role_title": role_title or "Customer Advisor",
            "language": language or "en-IN",
            "draft_prompt": raw or f"Help callers with inquiries for {business_name or 'the business'}.",
        })
        resp = client.chat.completions.create(
            model="llama-3.3-70b-versatile",
            messages=[
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": user_msg},
            ],
            temperature=0.4,
            max_tokens=450,
            response_format={"type": "json_object"},
        )
        content = resp.choices[0].message.content or "{}"
        parsed = json.loads(content)
        ep = (parsed.get("enhanced_prompt") or "").strip()
        sg = (parsed.get("suggested_greeting") or "").strip()
        if ep:
            return {
                "enhanced_prompt": ep,
                "suggested_greeting": sg or _fallback_enhance(raw, business_name, agent_name, role_title, language)["suggested_greeting"],
            }
    except Exception as e:
        print(f"[PromptEnhancer] LLM fallback used: {e}")

    return _fallback_enhance(raw, business_name, agent_name, role_title, language)
