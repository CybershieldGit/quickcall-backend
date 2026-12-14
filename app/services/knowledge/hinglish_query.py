"""
Hinglish / Hindi caller questions -> English search text.

The knowledge search models (all-MiniLM embeddings and the ms-marco reranker) are English-only. A question like
"fees kitni hai" or "course kitne mahine ka hai" then misses the right chunk: the Hindi words carry the meaning
("how much", "how many months") and the models can't read them. Callers' Hindi is mostly a small set of question
and filler words around English nouns (fees, course, placement), so a glossary is enough to make the search work,
with no extra model and no re-indexing.

Only the search query changes; the LLM still sees the caller's own words.
"""
import re

# Romanized Hindi (as callers say it) and Devanagari (as speech-to-text writes it) -> English.
# An empty value drops the word (grammar words that carry no search meaning).
_GLOSSARY = {
    # question words
    "kitna": "how much", "kitni": "how much", "kitne": "how many", "kya": "", "kyu": "why", "kyun": "why",
    "kab": "when", "kaha": "where", "kahan": "where", "kaise": "how", "kaisa": "how", "kaun": "which",
    "kaunsa": "which", "kaunse": "which", "kaunsi": "which", "konsa": "which", "konse": "which", "kon": "which",
    "कितना": "how much", "कितनी": "how much", "कितने": "how many", "क्या": "", "क्यों": "why", "कब": "when",
    "कहाँ": "where", "कहां": "where", "कैसे": "how", "कौन": "which", "कौनसा": "which", "कौन सा": "which",
    # money and time
    "paisa": "fee", "paise": "fee", "kharcha": "cost", "daam": "price", "kist": "installment", "kisht": "installment",
    "mahina": "month", "mahine": "months", "mahino": "months", "saal": "year", "hafta": "week", "hafte": "weeks",
    "din": "days", "samay": "time", "time": "time", "subah": "morning", "shaam": "evening", "raat": "night",
    "shanivar": "saturday", "ravivar": "sunday", "chutti": "holiday",
    "पैसा": "fee", "पैसे": "fee", "फीस": "fees", "खर्चा": "cost", "किस्त": "installment", "महीना": "month",
    "महीने": "months", "साल": "year", "हफ्ते": "weeks", "दिन": "days", "समय": "time", "कोर्स": "course",
    "क्लास": "class", "क्लासेस": "classes", "प्लेसमेंट": "placement", "नौकरी": "job", "डेमो": "demo",
    "रिफंड": "refund", "सर्टिफिकेट": "certificate", "ऑनलाइन": "online", "ऑफलाइन": "offline",
    "इंटर्नशिप": "internship", "बैच": "batch",
    # verbs and common words
    "milega": "get", "milegi": "get", "milenge": "get", "milta": "get", "milti": "get", "mil": "get",
    "chahiye": "want", "chahta": "want", "chahti": "want", "batao": "tell", "bataiye": "tell", "bata": "tell",
    "sikhna": "learn", "sikhaoge": "teach", "sikhate": "teach", "padhai": "study", "padhna": "study",
    "naukri": "job", "kaam": "work", "jagah": "location", "pata": "address", "address": "address",
    "wapas": "refund back", "vapas": "refund back", "chhodna": "cancel leave", "chodna": "cancel leave",
    "karu": "do", "karna": "do", "karte": "do", "karta": "do", "karti": "do", "kar": "do",
    "sakte": "can", "sakta": "can", "sakti": "can", "sakta hu": "can", "hoon": "", "hu": "", "hun": "", "hota": "is", "hoti": "is", "hote": "are",
    "agar": "if", "lekin": "but", "aur": "and more", "bhi": "also", "sirf": "only", "kuch": "some",
    "mujhe": "i", "main": "i", "mai": "i", "hum": "we", "aap": "you", "aapka": "your", "aapke": "your",
    "aapki": "your", "mera": "my", "meri": "my", "mere": "my",
    "मिलेगा": "get", "मिलेगी": "get", "मिलता": "get", "चाहिए": "want", "बताओ": "tell", "बताइए": "tell",
    "सीखना": "learn", "नौकरियां": "jobs", "वापस": "refund back", "अगर": "if", "और": "and more",
    "मुझे": "i", "आप": "you", "आपका": "your", "आपके": "your", "मेरा": "my",
    # short forms the English models read poorly on their own
    "emi": "emi installment payment", "fees": "fees fee", "pe": "on",
    # grammar words
    "hai": "", "hain": "", "ho": "", "ka": "", "ki": "", "ke": "", "ko": "", "se": "", "me": "in", "mein": "in",
    "par": "on", "na": "", "ji": "", "haan": "", "toh": "", "to": "", "bhai": "", "sir": "",
    "madam": "", "ma'am": "",
    "है": "", "हैं": "", "का": "", "की": "", "के": "", "को": "", "से": "", "में": "in", "पर": "on", "जी": "",
    "तो": "",
}

_WORD = re.compile(r"[\w'ऀ-ॿ]+", re.UNICODE)


def to_search_english(query: str) -> str:
    """The caller's question with Hindi words replaced by English ones. Unchanged if it has no Hindi words."""
    if not query:
        return query
    words = _WORD.findall(query.lower())
    if not any(w in _GLOSSARY for w in words if w not in ("time", "address", "to", "main", "me", "pata")):
        return query
    out = []
    for w in words:
        mapped = _GLOSSARY.get(w, w)
        if mapped:
            out.append(mapped)
    return " ".join(out) or query
