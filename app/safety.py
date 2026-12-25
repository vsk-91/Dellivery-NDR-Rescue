"""Safety: PII masking, deterministic opt-out, abuse detection, output filter."""
import logging
import re

PHONE_RE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9]\d{9}(?!\d)")
EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")
LONGNUM_RE = re.compile(r"(?<![\dA-Za-z])\d{5,}(?![\dA-Za-z])")


def mask(text, known=()):
    """Mask phone/email/long numbers and any known PII strings (name, address parts)."""
    if not text:
        return text
    t = str(text)
    for k in sorted({k for k in known if k and len(str(k)) >= 3}, key=len, reverse=True):
        t = re.sub(re.escape(str(k)), "[PII]", t, flags=re.I)
    t = PHONE_RE.sub("[PHONE]", t)
    t = EMAIL_RE.sub("[EMAIL]", t)
    t = LONGNUM_RE.sub("[NUM]", t)
    return t


def mask_phone(p):
    p = re.sub(r"\D", "", p or "")
    return ("XXXXXX" + p[-4:]) if len(p) >= 4 else "XXXX"


class MaskingFilter(logging.Filter):
    """Safety net: nothing that looks like a phone number / email reaches application logs.
    Masks the template and any string arguments IN PLACE (loggers such as uvicorn.access read record.args)."""
    def filter(self, record):
        try:
            if isinstance(record.msg, str):
                record.msg = mask(record.msg)
            if isinstance(record.args, tuple):
                record.args = tuple(mask(a) if isinstance(a, str) else a for a in record.args)
            elif isinstance(record.args, dict):
                record.args = {k: mask(v) if isinstance(v, str) else v for k, v in record.args.items()}
        except Exception:
            pass
        return True


def install_log_masking():
    f = MaskingFilter()
    for h in logging.getLogger().handlers:
        h.addFilter(f)
    logging.getLogger().addFilter(f)
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error", "app"):
        logging.getLogger(name).addFilter(f)


# ---- opt-out (deterministic, runs before any LLM / NLU) ----
_OPT = (r"stop|unsubscribe|opt[\s-]?out|stop messaging|stop messages|do not message|don'?t message|"
        r"do not contact|dnd|band karo|message band karo|msg band karo|बंद करो|मैसेज बंद करो|मैसेज बंद|रोको|"
        r"நிறுத்து|நிறுத்துங்கள்|நிறுத்துங்க|வேண்டாம் மெசேஜ்")
OPT_OUT_RE = re.compile(r"^\W*(?:" + _OPT + r")\W*(?:please|plz|pls|now|it|me|kijiye|karo|कीजिए|करो)?\W*$", re.I)


_OPT_LOOSE = re.compile(r"\b(?:stop|unsubscribe|opt[\s-]?out)\b|band karo|बंद करो|நிறுத்து", re.I)


def is_opt_out(text):
    """Exact STOP-style messages, or a short message containing a stop word (e.g. 'stop bhejna band karo').
    Abusive messages are handled by the abuse path unless they are exactly a STOP keyword."""
    t = (text or "").strip()
    if OPT_OUT_RE.match(t):
        return True
    return len(t.split()) <= 6 and bool(_OPT_LOOSE.search(t)) and not is_abusive(t)


# ---- abuse ----
_ABUSE_LATIN = (r"idiots?|useless|stupid|fools?|bastards?|damn|shut up|fuck\w*|shit|crap|scam|fraud|nonsense|rubbish|"
                r"waste of (?:my )?time|wasting my time|pagal|bakwas|bekaar|bekar|chutiy\w*|harami|kamine|kamina|gadha|ullu|saala|"
                r"baar baar|bar bar|pareshan mat|tang mat|bewakuf|ghatiya|loser|morons?|jerks?|go to hell|worst (?:company|service)|hell|disgusting|pathetic|garbage|trash|screw you|get lost|hate you|sue you|cheaters?|liars?|thieves|thief")
_ABUSE_INDIC = ("बेकार", "पागल", "बकवास", "परेशान मत", "तंग मत", "बेवकूफ", "घटिया", "कमीने", "गधा", "उल्लू", "हरामी",
                "चुतिया", "बार बार", "பயனற்ற", "தொல்லை", "முட்டாள்", "அயோக்கிய", "குப்பை", "ஏமாற்று", "போடா", "சனியன்")
ABUSE_RE = re.compile(r"\b(?:" + _ABUSE_LATIN + r")\b", re.I)


def is_abusive(text):
    t = text or ""
    return bool(ABUSE_RE.search(t)) or any(w in t for w in _ABUSE_INDIC)


# ---- output filter: the agent must never promise refunds/discounts/free delivery ----
_PROMISE_RE = re.compile(
    r"discount|refund|cash ?back|coupon|free delivery|free shipping|\d+\s*%|money back|waive|"
    r"छूट|डिस्काउंट|रिफंड|कैशबैक|पैसे वापस|தள்ளுபடி|ரிஃபண்ட்|பணம் திரும்ப|chhoot|chhut", re.I)

SAFE_FALLBACK = {
    "en": "I can't change prices or make any commitments on payments. I can schedule another delivery attempt or return the order to the seller.",
    "hinglish": "Main price ya payment par koi commitment nahi de sakta. Main dobara delivery schedule kar sakta hoon ya order seller ko wapas bhej sakta hoon.",
    "hi": "मैं कीमत या भुगतान पर कोई वादा नहीं कर सकता। मैं दोबारा डिलीवरी तय कर सकता हूँ या ऑर्डर विक्रेता को वापस भेज सकता हूँ।",
    "ta": "விலை அல்லது பணம் தொடர்பாக என்னால் எந்த உறுதியும் அளிக்க முடியாது. மீண்டும் டெலிவரி திட்டமிடலாம் அல்லது ஆர்டரை விற்பனையாளருக்குத் திருப்பி அனுப்பலாம்.",
}


def has_promise(text):
    return bool(_PROMISE_RE.search(text or ""))


def sanitize_reply(text, lang="en"):
    if has_promise(text):
        return SAFE_FALLBACK.get(lang, SAFE_FALLBACK["en"])
    return text
