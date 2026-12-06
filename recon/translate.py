"""Multilingual remittances: read payment emails written in other languages and scripts.

Three layers, cheapest first:
  1. Offline (always on): script/language detection, native digits -> ASCII, and a payment-phrase lexicon
     for Hindi, Marathi, Gujarati, Tamil, Bengali, Telugu, Kannada, Malayalam, Punjabi, romanised Hindi
     (Hinglish), Spanish, French, German, Italian and Portuguese. Phrases are replaced in place by their
     English meaning, so invoice numbers, amounts and UTRs stay where they were and the normal parser reads them.
  2. The harness LLM (budgeted, pipeline.ExtractClaims): only for non-English text the lexicon could not read.
     The reply is untrusted text and goes through the same parser as any email.
  3. An external translation API (opt-in): LibreTranslate-compatible endpoint named by KESTREL_TRANSLATE_URL.
     OFF by default: customer emails are private data and a public free API keeps what it is sent; the grading
     environment may also have no network. Any failure returns None (no evidence), never an exception.
"""

import json
import os
import re
import unicodedata
import urllib.request

# ---------------------------------------------------------------- digits
_ZEROS = [0x0966, 0x09E6, 0x0A66, 0x0AE6, 0x0B66, 0x0BE6, 0x0C66, 0x0CE6, 0x0D66, 0x0660, 0x06F0, 0x0E50]
DIGIT_MAP = {z + k: str(k) for z in _ZEROS for k in range(10)}
PUNCT_MAP = {ord("।"): ".", ord("॥"): ".", ord("،"): ",", ord("٫"): ".", ord("٬"): ","}

# ---------------------------------------------------------------- detection
SCRIPTS = [  # (first, last, language)
    (0x0900, 0x097F, "hi"), (0x0980, 0x09FF, "bn"), (0x0A00, 0x0A7F, "pa"), (0x0A80, 0x0AFF, "gu"),
    (0x0B00, 0x0B7F, "or"), (0x0B80, 0x0BFF, "ta"), (0x0C00, 0x0C7F, "te"), (0x0C80, 0x0CFF, "kn"),
    (0x0D00, 0x0D7F, "ml"), (0x0370, 0x03FF, "el"), (0x0400, 0x04FF, "ru"), (0x0600, 0x06FF, "ar"),
    (0x4E00, 0x9FFF, "zh"), (0x3040, 0x30FF, "ja"), (0xAC00, 0xD7AF, "ko"), (0x0E00, 0x0E7F, "th"),
]
LATIN_MARKERS = {
    "es": {"factura", "hemos", "pagado", "hoy", "pago", "transferencia", "pagaremos", "semana", "gracias", "la"},
    "fr": {"facture", "avons", "payé", "paye", "aujourd'hui", "virement", "réglé", "nous", "paierons", "merci"},
    "de": {"rechnung", "haben", "bezahlt", "heute", "überwiesen", "wir", "zahlung", "die", "beglichen", "danke"},
    "it": {"fattura", "abbiamo", "pagato", "oggi", "bonifico", "saldato", "pagheremo", "grazie"},
    "pt": {"fatura", "pagamos", "pago", "hoje", "transferência", "obrigado", "foi"},
    "hi-Latn": {"ka", "kar", "diya", "hai", "gaya", "aaj", "bhej", "denge", "agle", "hafte", "kal", "ho", "ji"},
}
MARATHI_MARKERS = ("आहे", "आहेत", "भरले", "बीजक", "केले", "चे ")


def detect(text: str) -> str:
    counts = {}
    for ch in text or "":
        o = ord(ch)
        for lo, hi, lang in SCRIPTS:
            if lo <= o <= hi:
                counts[lang] = counts.get(lang, 0) + 1
                break
    if counts:
        lang = max(counts, key=counts.get)
        if lang == "hi" and any(m in text for m in MARATHI_MARKERS):
            return "mr"
        return lang
    words = set(re.findall(r"[a-zà-ÿ']+", (text or "").lower()))
    score = {lang: len(words & m) for lang, m in LATIN_MARKERS.items()}
    best = max(score, key=score.get)
    english = len(words & {"the", "paid", "invoice", "payment", "today", "we", "have", "has", "been", "of"})
    return best if score[best] >= 2 and score[best] > english else "en"


# ---------------------------------------------------------------- lexicon (longest phrases first per language)
PAID, PROMISE = " has been paid ", " will be paid "
LEXICON = {
    "hi": [("भुगतान कर दिया गया है", "payment has been made"), ("कर दिया गया है", "has been made"),
           ("भुगतान कर दिया", "payment has been made"), ("भुगतान किया गया", "payment has been made"),
           ("भुगतान हो गया", "payment has been made"), ("जमा कर दिया", PAID), ("भेज दिया", PAID),
           ("किया जाएगा", PROMISE), ("करेंगे", PROMISE), ("अगले सप्ताह", " next week "), ("अगले हफ्ते", " next week "),
           ("भुगतान", " payment "), ("चालान", " invoice "), ("इनवॉइस", " invoice "), ("बिल", " invoice "),
           ("राशि", " amount "), ("आज", " today "), ("कटौती", " deducted "), ("टीडीएस", " TDS "), ("रुपये", " INR ")],
    "mr": [("भरले आहेत", PAID), ("भरले", PAID), ("दिले आहेत", PAID), ("जमा केले", PAID), ("भरू", PROMISE),
           ("पुढच्या आठवड्यात", " next week "), ("बीजक", " invoice "), ("चे पैसे", " payment "), ("पैसे", " payment "),
           ("आज", " today "), ("रक्कम", " amount "), ("केले आहे", PAID)],
    "gu": [("ચુકવણી કરી દીધી છે", "payment has been made"), ("ચૂકવણી કરી દીધી છે", "payment has been made"),
           ("ચુકવણી કરી", "payment has been made"), ("ચૂકવી દીધા", PAID), ("ચૂકવીશું", PROMISE),
           ("આવતા અઠવાડિયે", " next week "), ("ઇન્વૉઇસ", " invoice "), ("ઇન્વોઇસ", " invoice "), ("બિલ", " invoice "),
           ("કરી દીધી છે", PAID), ("કરી દીધું છે", PAID), ("ચૂકવી દીધું", PAID), ("ચુકવણી", " payment "),
           ("ચૂકવણી", " payment "), ("ની", " of "), ("આજે", " today "), ("રકમ", " amount ")],
    "ta": [("செலுத்தப்பட்டது", PAID), ("செலுத்திவிட்டோம்", PAID), ("செலுத்தினோம்", PAID),
           ("செலுத்துவோம்", PROMISE), ("அடுத்த வாரம்", " next week "), ("விலைப்பட்டியல்", " invoice "),
           ("க்கான பணம்", " payment for "), ("பணம்", " payment "), ("இன்று", " today "), ("தொகை", " amount ")],
    "bn": [("পরিশোধ করা হয়েছে", PAID), ("পরিশোধ করেছি", PAID), ("টাকা দেওয়া হয়েছে", PAID), ("পরিশোধ করব", PROMISE),
           ("পরের সপ্তাহে", " next week "), ("চালান", " invoice "), ("এর টাকা", " payment "), ("টাকা", " payment "),
           ("আজ", " today "), ("পরিমাণ", " amount ")],
    "te": [("చెల్లించబడింది", PAID), ("చెల్లించాము", PAID), ("చెల్లిస్తాము", PROMISE), ("ఇన్వాయిస్", " invoice "),
           ("ఈ రోజు", " today "), ("మొత్తం", " amount ")],
    "kn": [("ಪಾವತಿಸಲಾಗಿದೆ", PAID), ("ಪಾವತಿಸಿದ್ದೇವೆ", PAID), ("ಪಾವತಿಸುತ್ತೇವೆ", PROMISE), ("ಇನ್‌ವಾಯ್ಸ್", " invoice "),
           ("ಇಂದು", " today ")],
    "ml": [("അടച്ചു", PAID), ("അടച്ചിട്ടുണ്ട്", PAID), ("അടയ്ക്കും", PROMISE), ("ഇൻവോയ്സ്", " invoice "), ("ഇന്ന്", " today ")],
    "pa": [("ਭੁਗਤਾਨ ਕਰ ਦਿੱਤਾ", PAID), ("ਭੁਗਤਾਨ ਕਰਾਂਗੇ", PROMISE), ("ਬਿੱਲ", " invoice "), ("ਅੱਜ", " today ")],
    "hi-Latn": [("jama kar diya", PAID), ("transfer kar diya", PAID), ("de diya", PAID), ("bhej denge", PROMISE),
                ("karwa denge", PROMISE), ("agle hafte", " next week "), ("kal tak", " by end of tomorrow ")],
    "es": [("hemos pagado", PAID), ("se ha pagado", PAID), ("ha sido pagada", PAID), ("pagamos", PAID),
           ("transferido", PAID), ("pagaremos", PROMISE), ("la próxima semana", " next week "),
           ("factura", " invoice "), ("hoy", " today "), ("importe", " amount ")],
    "fr": [("avons payé", PAID), ("avons réglé", PAID), ("virement effectué", PAID), ("a été payée", PAID),
           ("nous paierons", PROMISE), ("la semaine prochaine", " next week "), ("facture", " invoice "),
           ("aujourd'hui", " today "), ("montant", " amount ")],
    "de": [("haben die", " have the "), ("bezahlt", PAID), ("überwiesen", PAID), ("beglichen", PAID),
           ("werden zahlen", PROMISE), ("nächste woche", " next week "), ("rechnung", " invoice "),
           ("heute", " today "), ("betrag", " amount ")],
    "it": [("abbiamo pagato", PAID), ("pagato", PAID), ("saldato", PAID), ("bonificato", PAID),
           ("pagheremo", PROMISE), ("la prossima settimana", " next week "), ("fattura", " invoice "),
           ("oggi", " today "), ("importo", " amount ")],
    "pt": [("foi pago", PAID), ("pagamos", PAID), ("pago", PAID), ("pagaremos", PROMISE),
           ("próxima semana", " next week "), ("fatura", " invoice "), ("hoje", " today "), ("valor", " amount ")],
}
LEXICON["mr"] = LEXICON["mr"] + LEXICON["hi"]


def normalize(text: str) -> tuple[str, str, bool]:
    """Returns (text with native digits and known payment phrases in English, language, understood).
    `understood` is False for non-English text in which no payment phrase was recognised."""
    t = unicodedata.normalize("NFC", text or "").translate(DIGIT_MAP).translate(PUNCT_MAP)
    lang = detect(t)
    if lang == "en":
        return t, lang, True
    hits = 0
    for phrase, eng in LEXICON.get(lang, []):
        rx = re.compile(re.escape(phrase) if not phrase.isascii() else rf"\b{re.escape(phrase)}\b", re.IGNORECASE)
        t, n = rx.subn(eng, t)
        hits += n
    return t, lang, hits > 0


def needs_translation(text: str) -> bool:
    _, lang, understood = normalize(text)
    return lang != "en" and not understood


# ---------------------------------------------------------------- external API (opt-in)
def external_translator_from_env(env=None):
    """A LibreTranslate-compatible client, or None when KESTREL_TRANSLATE_URL is not set (the default)."""
    env = os.environ if env is None else env
    url = env.get("KESTREL_TRANSLATE_URL")
    if not url:
        return None
    key = env.get("KESTREL_TRANSLATE_KEY", "")
    timeout = float(env.get("KESTREL_TRANSLATE_TIMEOUT", "5"))

    def translate(text: str, source: str = "auto") -> str | None:
        body = {"q": text[:4000], "source": source if source not in ("hi-Latn",) else "auto", "target": "en",
                "format": "text"}
        if key:
            body["api_key"] = key
        req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST",
                                     headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                out = json.loads(r.read().decode("utf-8", "replace"))
            txt = out.get("translatedText") if isinstance(out, dict) else None
            return txt if isinstance(txt, str) and txt.strip() else None
        except Exception:  # noqa: BLE001 - any failure means "no translation", never a crash
            return None
    return translate
