"""
Call languages: which languages the agent can hear and speak, and how to tell them apart.

English and Hindi/Hinglish keep their own handling elsewhere (romanized Hinglish, Hindi markers). This module adds
the other Indian languages and a few common foreign ones: a caller who speaks one of them gets replies in it, and
Cartesia (or Edge as the fallback) speaks the reply in that language.
"""
import re
from typing import Dict, Optional

# code -> name, Cartesia language, Deepgram language, Cartesia counselor voices (female, male): calm, warm voices
# picked per language; English uses the Hindi counselor so a Hinglish call never changes voice; Edge voices
# (female, male) for the fallback; Unicode script range
LANGUAGES: Dict[str, Dict] = {
    "en-IN": {"name": "English", "cartesia": "en", "deepgram": "en", "cartesia_voices": ("72656902-fb4b-4c31-af52-c3b68e2cae26", "993981f6-28bd-4325-bde7-428afd33ad7f"),  # Esha / Vihaan
              "edge": ("en-IN-NeerjaNeural", "en-IN-PrabhatNeural")},
    "hi-IN": {"name": "Hindi", "cartesia": "hi", "deepgram": "hi", "cartesia_voices": ("72656902-fb4b-4c31-af52-c3b68e2cae26", "993981f6-28bd-4325-bde7-428afd33ad7f"),  # Esha (calm guide) / Vihaan (warm, reassuring)
              "edge": ("hi-IN-SwaraNeural", "hi-IN-MadhurNeural"),
              "script": ("ऀ", "ॿ")},
    "mr-IN": {"name": "Marathi", "cartesia": "mr", "deepgram": "mr", "cartesia_voices": ("6885d235-07d5-4003-babe-b55e03eb88a3", "6fe4a129-4017-46ed-91e3-ced8088338d9"),  # Tanvi / Tanmay
              "edge": ("mr-IN-AarohiNeural", "mr-IN-ManoharNeural")},
    "bn-IN": {"name": "Bengali", "cartesia": "bn", "deepgram": "bn", "cartesia_voices": ("59ba7dee-8f9a-432f-a6c0-ffb33666b654", "314be1d2-3d14-468d-be40-08a1af7df49d"),  # Pooja / Kian
              "edge": ("bn-IN-TanishaaNeural", "bn-IN-BashkarNeural"),
              "script": ("ঀ", "৿")},
    "pa-IN": {"name": "Punjabi", "cartesia": "pa", "deepgram": "pa", "cartesia_voices": ("9bf2ddcd-bb35-4e90-81b3-21c8183b24f4", "8bacd442-a107-4ec1-b6f1-2fcb3f6f4d56"),  # Navjot / Gurpreet
              "edge": ("hi-IN-SwaraNeural", "hi-IN-MadhurNeural"),
              "script": ("਀", "੿")},
    "gu-IN": {"name": "Gujarati", "cartesia": "gu", "deepgram": "gu", "cartesia_voices": ("5ef8514d-954b-4f57-a8c8-c211c0dba93a", "8e7ab672-9953-4fb0-9d21-b974b5c3735f"),  # Niyati / Bhavesh
              "edge": ("gu-IN-DhwaniNeural", "gu-IN-NiranjanNeural"),
              "script": ("઀", "૿")},
    "ta-IN": {"name": "Tamil", "cartesia": "ta", "deepgram": "ta", "cartesia_voices": ("fb7d8d97-9730-4165-bd79-36b5ce61b5f2", "19f28c21-ae34-499f-b64a-f7b09cd9b516"),  # Janani / Karthik
              "edge": ("ta-IN-PallaviNeural", "ta-IN-ValluvarNeural"),
              "script": ("஀", "௿")},
    "te-IN": {"name": "Telugu", "cartesia": "te", "deepgram": "te", "cartesia_voices": ("4418bb06-8329-49a1-bb11-53bb64ca0547", "82c2afc8-ebbc-4802-8ccf-036dc0fa1e3b"),  # Shanti / Charan
              "edge": ("te-IN-ShrutiNeural", "te-IN-MohanNeural"),
              "script": ("ఀ", "౿")},
    "kn-IN": {"name": "Kannada", "cartesia": "kn", "deepgram": "kn", "cartesia_voices": ("414a9c07-766e-4eab-87b2-805d424516e8", "9f5d2c84-9f1a-4e95-8345-df2e245ff44c"),  # Chaitra / Naveen
              "edge": ("kn-IN-SapnaNeural", "kn-IN-GaganNeural"),
              "script": ("ಀ", "೿")},
    "ml-IN": {"name": "Malayalam", "cartesia": "ml", "deepgram": "ml", "cartesia_voices": ("1dfdbd43-1273-4b59-a6ee-73695681486a", "7c1e6402-4940-4bb7-a8e6-d20966d615b8"),  # Gopika / Akhil
              "edge": ("ml-IN-SobhanaNeural", "ml-IN-MidhunNeural"),
              "script": ("ഀ", "ൿ")},
    "ar": {"name": "Arabic", "cartesia": "ar", "deepgram": "ar", "cartesia_voices": ("9825cf5f-6aff-412a-80c5-bc58a8d55bc4", "db873303-3a70-4d9d-867a-0d70a6377195"),  # Maryam / Tariq
              "edge": ("ar-AE-FatimaNeural", "ar-AE-HamdanNeural"),
           "script": ("؀", "ۿ")},
    "es": {"name": "Spanish", "cartesia": "es", "deepgram": "es", "cartesia_voices": ("ae823354-f9be-4aef-8543-f569644136b4", "079e3a17-5545-4bc5-93e3-e11df6fe37b8"),  # Mariana / Rodrigo
              "edge": ("es-ES-ElviraNeural", "es-ES-AlvaroNeural")},
    "fr": {"name": "French", "cartesia": "fr", "deepgram": "fr", "cartesia_voices": ("3143159f-07d9-4bd9-a4e4-c5dd3d7339b9", "fbc431c6-7d79-4ef5-b1bb-aab9f579c690"),  # Rosalie / Younes
              "edge": ("fr-FR-DeniseNeural", "fr-FR-HenriNeural")},
    "de": {"name": "German", "cartesia": "de", "deepgram": "de", "cartesia_voices": ("0b66a153-548f-4f2c-b734-09a13b0bd163", "d42fc8d7-efdd-44df-bb2e-a6e093601917"),  # Lorelei / Oskar
              "edge": ("de-DE-KatjaNeural", "de-DE-ConradNeural")},
}

# The two languages the rest of the pipeline was built around; everything else is "other".
CORE = ("en-IN", "hi-IN")

# Spoken names of each language, as callers say them in English, Hinglish or the language itself
_NAMES = {
    "ta-IN": ["tamil", "தமிழ்"], "te-IN": ["telugu", "తెలుగు"], "bn-IN": ["bengali", "bangla", "বাংলা"],
    "mr-IN": ["marathi", "मराठी"], "gu-IN": ["gujarati", "ગુજરાતી"], "kn-IN": ["kannada", "ಕನ್ನಡ"],
    "ml-IN": ["malayalam", "മലയാളം"], "pa-IN": ["punjabi", "ਪੰਜਾਬੀ"],
    "ar": ["arabic"], "es": ["spanish", "espanol", "español"], "fr": ["french", "francais", "français"], "de": ["german", "deutsch"],
}

CONFIRMATIONS = {
    "ta-IN": "சரி, தமிழில் பேசலாம். சொல்லுங்கள், உங்களுக்கு என்ன தெரிய வேண்டும்?",
    "te-IN": "సరే, తెలుగులో మాట్లాడుదాం. చెప్పండి, మీకు ఏమి తెలుసుకోవాలి?",
    "bn-IN": "অবশ্যই, বাংলায় কথা বলি। বলুন, কী জানতে চান?",
    "mr-IN": "नक्की, मराठीत बोलूया. सांगा, तुम्हाला काय जाणून घ्यायचं आहे?",
    "gu-IN": "ચોક્કસ, ગુજરાતીમાં વાત કરીએ. કહો, તમારે શું જાણવું છે?",
    "kn-IN": "ಖಂಡಿತ, ಕನ್ನಡದಲ್ಲಿ ಮಾತಾಡೋಣ. ಹೇಳಿ, ನಿಮಗೆ ಏನು ತಿಳಿಯಬೇಕು?",
    "ml-IN": "തീർച്ചയായും, മലയാളത്തിൽ സംസാരിക്കാം. പറയൂ, എന്താണ് അറിയേണ്ടത്?",
    "pa-IN": "ਜ਼ਰੂਰ, ਪੰਜਾਬੀ ਵਿੱਚ ਗੱਲ ਕਰਦੇ ਹਾਂ। ਦੱਸੋ, ਤੁਸੀਂ ਕੀ ਜਾਣਨਾ ਚਾਹੁੰਦੇ ਹੋ?",
    "ar": "بالتأكيد، لنتحدث بالعربية. كيف يمكنني مساعدتك؟",
    "es": "Claro, hablemos en español. ¿En qué puedo ayudarle?",
    "fr": "Bien sûr, parlons en français. Comment puis-je vous aider ?",
    "de": "Gerne, sprechen wir Deutsch. Wie kann ich Ihnen helfen?",
}

_DEEPGRAM_TO_CODE = {v["deepgram"]: k for k, v in LANGUAGES.items()}


def normalize(code: Optional[str]) -> Optional[str]:
    """A language code from any source (STT, session, request) as one of LANGUAGES, or None."""
    if not code:
        return None
    c = code.strip()
    if c in LANGUAGES:
        return c
    base = c.split("-")[0].lower()
    return _DEEPGRAM_TO_CODE.get(base)


def name_of(code: Optional[str]) -> str:
    return LANGUAGES.get(normalize(code) or "en-IN", LANGUAGES["en-IN"])["name"]


def is_other(code: Optional[str]) -> bool:
    """True for a supported language that isn't English or Hindi/Hinglish."""
    c = normalize(code)
    return bool(c) and c not in CORE


def script_language(text: str) -> Optional[str]:
    """The language whose script most of the letters in `text` are written in, or None for Latin/unknown text.
    Devanagari counts as Hindi (Marathi shares the script; a Marathi session keeps Marathi, see language_of_text)."""
    if not text:
        return None
    counts: Dict[str, int] = {}
    for ch in text:
        if ch < "؀":
            continue
        for code, info in LANGUAGES.items():
            rng = info.get("script")
            if rng and rng[0] <= ch <= rng[1]:
                counts[code] = counts.get(code, 0) + 1
                break
    if not counts:
        return None
    return max(counts, key=counts.get)


def language_of_text(text: str, session_language: Optional[str] = None) -> Optional[str]:
    """Script-based language of a sentence; Devanagari in a Marathi session stays Marathi."""
    lang = script_language(text)
    if lang == "hi-IN" and normalize(session_language) == "mr-IN":
        return "mr-IN"
    return lang


_VERBS = r"(?:speak|talk|switch|continue|converse|reply|answer|explain|tell)\w*|baat|bol\w*|samjha\w*|bata\w*"

# "English" / "Hindi" as callers say them in other scripts, so a caller can switch back mid-call
NATIVE_CORE_NAMES = {
    "en-IN": ["இங்கிலீஷ்", "ஆங்கிலம்", "ఇంగ్లీష్", "ఇంగ్లిష్", "ইংরেজি", "ইংলিশ", "इंग्लिश", "इंग्रजी", "ಇಂಗ್ಲೀಷ್",
              "ಇಂಗ್ಲಿಷ್", "ഇംഗ്ലീഷ്", "ઇંગ્લિશ", "અંગ્રેજી", "ਇੰਗਲਿਸ਼", "ਅੰਗਰੇਜ਼ੀ"],
    "hi-IN": ["இந்தி", "ஹிந்தி", "హిందీ", "হিন্দি", "ಹಿಂದಿ", "ഹിന്ദി", "હિન્દી", "ਹਿੰਦੀ"],
}


def requested_language(text: str) -> Optional[str]:
    """A language other than English/Hindi the caller asks the agent to use ("Tamil please", "can you speak Telugu",
    "Marathi mein bolo"). A mere mention ("is there a Tamil Nadu branch?") does not count."""
    clean = (text or "").lower().strip()
    if not clean:
        return None
    words = re.findall(r"[\w']+", clean)
    for code, names in _NAMES.items():
        for n in names:
            if n not in clean or (n == "tamil" and "tamil nadu" in clean):
                continue
            e = re.escape(n)
            if (len(words) <= 3
                    or re.search(rf"\b(?:{_VERBS})\b(?:\s+\S+){{0,3}}?\s+(?:in\s+)?{e}", clean)
                    or re.search(rf"{e}\s+(?:me|mein|mai|main|la|lo|il|il\u200d)\s+(?:hi\s+)?(?:{_VERBS})", clean)
                    or re.search(rf"\b(?:in\s+)?{e}\s+(?:please|plz)\s*[.!?]*$", clean)):
                return code
    return None


def native_core_request(text: str) -> Optional[str]:
    """English or Hindi asked for in another script (a Tamil caller saying "இங்கிலீஷ்"), in a short reply."""
    clean = (text or "").strip()
    if not clean or len(clean.split()) > 4:
        return None
    for code, names in NATIVE_CORE_NAMES.items():
        if any(n in clean for n in names):
            return code
    return None


def caller_language(detected: Optional[str], session_language: Optional[str]) -> Optional[str]:
    """The call language after a detection: Hindi-script text in a Marathi call stays Marathi."""
    d = normalize(detected)
    if d == "hi-IN" and normalize(session_language) == "mr-IN":
        return "mr-IN"
    return d


def reply_rule(code: str) -> str:
    """System-prompt rule for replying in a language other than English/Hindi."""
    info = LANGUAGES.get(normalize(code) or "en-IN", LANGUAGES["en-IN"])
    name = info["name"]
    script = "its own script" if info.get("script") or code == "mr-IN" else "the Latin alphabet"
    return (
        f"ACTIVE CALL LANGUAGE: {name.upper()}.\n"
        f"- The caller is speaking {name}. Reply ONLY in natural, everyday spoken {name}, written in {script}.\n"
        "- Keep business, product and technical words that people normally say in English in English "
        "(fees, course, online, WhatsApp, email, brochure, batch, placement).\n"
        "- Write numbers, prices and times as digits. Keep the same warm, short, phone-friendly style."
    )


def reply_hint(code: str) -> str:
    """Per-turn reminder appended to the caller's message."""
    name = name_of(code)
    return f"[Caller is speaking {name}. Reply only in {name}.]"
