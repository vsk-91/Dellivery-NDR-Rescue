"""Rule-based multilingual understanding (English, Hinglish, Hindi, Tamil).

Deterministic first; an LLM is only consulted (with masked text) when no signal is found.
"""
import re
from datetime import timedelta

from .config import now_ist

TAMIL = re.compile(r"[\u0B80-\u0BFF]")
DEVA = re.compile(r"[\u0900-\u097F]")

HINGLISH = set("""haan han haa nahi nahin nhi hai hain hoon hun tha thi ghar kal parso parson aaj subah subha shaam sham
dopahar dopahr raat mein ke ki ko ka paas bhej bhejo karo kar karna karta karunga kya kyun kyu mujhe chahiye theek thik sahi
galat abhi baad din wala wali aap aapko mera meri mere bhai ji pe se tak bilkul pagal baar yeh woh toh lunga lenge dena
paisa paise sorry_ ab nahi_ jeeta kaun hua ho_ aana aaiye aayiye dijiye kijiye kar_ lijiye le jao jaiye""".split())


def norm(t):
    return re.sub(r"\s+", " ", (t or "").strip().lower())


def _has(t, pats):
    for p in pats:
        if re.search(p, t):
            return True
    return False


def detect_language(text):
    """Returns 'ta' | 'hi' | 'hinglish' | 'en' | None (not enough evidence)."""
    if TAMIL.search(text):
        return "ta"
    if DEVA.search(text):
        return "hi"
    toks = re.findall(r"[a-z]+", text.lower())
    if set(toks) & HINGLISH:
        return "hinglish"
    if len(toks) >= 3:
        return "en"
    return None


# ---------------- vocabulary ----------------
YES = [r"\byes\b", r"\byep\b", r"\byeah\b", r"\by\b", r"\bcorrect\b", r"\bconfirm(?:ed)?\b", r"\bright\b", r"\bok(?:ay)?\b",
       r"\bsure\b", r"\bhaan\b", r"\bhan\b", r"\bhaa\b", r"\bha\b", r"\bsahi\b", r"\btheek\b", r"\bthik\b", r"\bbilkul\b",
       r"\bji haan\b", r"हाँ", r"हां", r"ठीक", r"सही", r"बिल्कुल", r"जी", r"ஆம்", r"சரி", r"ஆமா", r"👍", r"\bgo ahead\b", r"\bproceed\b"]
NO = [r"\bno\b", r"\bnope\b", r"\bwrong\b", r"\bnahi\b", r"\bnahin\b", r"\bnhi\b", r"\bgalat\b", r"\bnot correct\b",
      r"नहीं", r"नही", r"ग़लत", r"गलत", r"இல்லை", r"வேண்டாம்", r"தவறு"]
DISCOUNT = [r"discount", r"refund", r"cash ?back", r"coupon", r"money back", r"free delivery", r"\d+\s*%", r"\bpercent\b",
            r"chhoot", r"chhut", r"छूट", r"डिस्काउंट", r"रिफंड", r"पैसे वापस", r"कैशबैक", r"தள்ளுபடி", r"ரிஃபண்ட்", r"பணம் திரும்ப",
            r"price (?:reduce|kam|down)", r"\bcheaper\b", r"कम कीमत", r"விலை குறை"]
STRONG_REFUSE = [r"never ordered", r"not ordered", r"did ?n'?o?t order", r"didnt order", r"\bi did not order", r"\bcancel", r"return (?:it|the|this)",
                 r"send (?:it )?back", r"take (?:it )?back", r"not interested", r"order hi nahi", r"order nahi (?:kiya|diya)",
                 r"maine order nahi", r"wapas (?:le|bhej)", r"vapas (?:le|bhej)", r"वापस ले", r"वापस भेज", r"ऑर्डर नहीं (?:किया|दिया)",
                 r"आर्डर नहीं", r"कैंसिल", r"रद्द", r"ரத்து", r"ஆர்டர் செய்யவில்லை", r"திருப்பி (?:எடு|அனு)", r"திரும்ப எடு", r"\bnot mine\b",
                 r"\bmy brother ordered\b", r"\bmistake\b"]
WEAK_REFUSE = [r"don'?t want", r"do not want", r"dont want", r"no longer want", r"nahi chahiye", r"nhi chahiye", r"नहीं चाहिए",
               r"नही चाहिए", r"வேண்டாம்", r"வேணாம்", r"\brefuse", r"not needed", r"don'?t need"]
PREPAID = [r"\bonline\b", r"\bupi\b", r"prepaid", r"pre-paid", r"pay now", r"\blink\b", r"gpay", r"google pay", r"phonepe",
           r"paytm", r"net ?banking", r"\bcard\b", r"ऑनलाइन", r"भुगतान", r"पेमेंट", r"पेमेन्ट", r"लिंक", r"ஆன்லைன்", r"செலுத்த",
           r"யுபிஐ", r"லிங்க்", r"\bpayment\b"]
OFFTOPIC = [r"\bmatch\b", r"cricket", r"\bscore\b", r"\bipl\b", r"movie", r"weather", r"football", r"\bnews\b", r"election",
            r"\bjoke", r"\bsong\b", r"jeeta", r"kaun jeet", r"who won", r"how are you", r"kaise ho", r"your name", r"are you (?:a )?(?:bot|robot|ai)",
            r"stock", r"bitcoin", r"recipe", r"मैच", r"क्रिकेट", r"स्कोर", r"जीता", r"मौसम", r"फिल्म", r"मेट்ச்", r"மேட்ச்",
            r"கிரிக்கெட்", r"ஜெயித்த", r"வானிலை", r"படம்"]
NO_LANDMARK = [r"no landmark", r"landmark nahi", r"koi landmark nahi", r"लैंडमार्क नहीं", r"landmark இல்லை", r"அடையாளம் இல்லை"]

DAYS = [
    (3, [r"\b3 days?\b", r"three days?", r"\b3 din\b", r"teen din", r"तीन दिन", r"3 दिन", r"மூன்று நாள்", r"3 நாள்"]),
    (2, [r"day after tomorrow", r"\bparso+n?\b", r"परसों", r"परसो", r"நாளை மறுநாள்", r"நாளைமறுநாள்", r"நாளை மறு நாள்", r"\b2 days?\b",
         r"two days", r"\b2 din\b", r"do din", r"दो दिन", r"2 दिन", r"இரண்டு நாள்", r"2 நாள்"]),
    (1, [r"\btomorrow\b", r"\btmrw\b", r"\btmr\b", r"\btomo\b", r"\bkal\b", r"कल", r"நாளை", r"next day", r"\b1 day\b"]),
    (0, [r"\btoday\b", r"\baaj\b", r"\baj\b", r"आज", r"இன்று", r"\bsame day\b"]),
]
WEEKDAYS = [
    [r"\bmon(?:day)?\b", r"somvar", r"सोमवार", r"திங்கள்"],
    [r"\btue(?:s|sday)?\b", r"mangal(?:var)?\b", r"मंगलवार", r"செவ்வாய்"],
    [r"\bwed(?:nesday)?\b", r"budh(?:var)?\b", r"बुधवार", r"புதன்"],
    [r"\bthu(?:r|rs|rsday)?\b", r"guruvar", r"veervar", r"बृहस्पतिवार", r"गुरुवार", r"வியாழன்"],
    [r"\bfri(?:day)?\b", r"shukra(?:var)?\b", r"शुक्रवार", r"வெள்ளி"],
    [r"\bsat(?:urday)?\b", r"shani(?:var)?\b", r"शनिवार", r"சனி"],
    [r"\bsun(?:day)?\b", r"raviv?ar", r"itvar", r"रविवार", r"ஞாயிறு"],
]
SLOTS = [
    ("morning", [r"morning", r"\bsubah\b", r"\bsubha\b", r"\bsavere\b", r"सुबह", r"सवेरे", r"காலை"]),
    ("afternoon", [r"afternoon", r"\bnoon\b", r"dopahar", r"dopahr", r"दोपहर", r"மதியம்", r"மதிய", r"after lunch"]),
    ("evening", [r"evening", r"\bnight\b", r"\bshaam\b", r"\bsham\b", r"\braat\b", r"शाम", r"रात", r"மாலை", r"இரவு"]),
]
MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]


def _day_from_text(t, now):
    """Returns (offset or None, err or None). err in {'sunday','range'} is decided by caller from offset."""
    # past-tense 'kal ... tha' = yesterday: ignore that clause
    clauses = re.split(r"[,.;।!?]", t)
    keep = []
    for c in clauses:
        if re.search(r"\b(kal|कल)\b", c) and re.search(r"\b(tha|thi|the)\b|था|थी|थे", c) and not re.search(
                r"aana|aaun|aaye|aayein|bhej|deliver|आइए|आना|आएं|ஆ|bhejo|aa jao|aa jaiye", c):
            c = re.sub(r"\b(kal|कल)\b", " ", c)
        keep.append(c)
    t2 = " . ".join(keep)
    for off, pats in DAYS:
        if _has(t2, pats):
            return off
    for wd, pats in enumerate(WEEKDAYS):
        if _has(t2, pats):
            return (wd - now.weekday()) % 7 if (wd - now.weekday()) % 7 != 0 else 7
    m = re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?\s*(?:of\s+)?(" + "|".join(MONTHS) + r")[a-z]*\b", t2)
    if m:
        d, mon = int(m.group(1)), MONTHS.index(m.group(2)) + 1
        for yr in (now.year, now.year + 1):
            try:
                from datetime import date
                dt = date(yr, mon, d)
            except ValueError:
                continue
            if dt >= now.date():
                return (dt - now.date()).days
    m = re.search(r"(?<!\d)(\d{1,2})[/-](\d{1,2})(?!\d)", t2)
    if m:
        d, mon = int(m.group(1)), int(m.group(2))
        from datetime import date
        for yr in (now.year, now.year + 1):
            try:
                dt = date(yr, mon, d)
            except ValueError:
                continue
            if dt >= now.date():
                return (dt - now.date()).days
    return None


def _slot_from_text(t):
    m = re.search(r"(?<!\d)(\d{1,2})(?::\d\d)?\s*(am|pm)\b", t)
    if m:
        h = int(m.group(1)) % 12 + (12 if m.group(2) == "pm" else 0)
        return "morning" if h < 12 else ("afternoon" if h < 16 else "evening")
    for s, pats in SLOTS:
        if _has(t, pats):
            return s
    return None


# ---------------- address ----------------
PIN_MARK = r"(?:pin\s*code|pincode|pin|zip|पिनकोड|पिन कोड|पिन|பின்கோடு|பின் கோடு|பின்)"
LM_PREFIX = re.compile(r"^(?:near|nearby|opp(?:osite)?\.?|landmark|beside|behind|next to|close to)\s*[:\-]?\s*(.+)$", re.I)
LM_SUFFIX = re.compile(r"^(.+?)\s*(?:ke paas|ke pass|ke saamne|ke samne|ke bagal mein|ke piche|ke nazdeek|के पास|के सामने|के बगल में|के पीछे|"
                       r"के नज़दीक|के नजदीक|அருகில்|பக்கத்தில்|அருகே|எதிரில்|பின்புறம்)\s*$", re.I)
INTRO = re.compile(r"^(?:it is|it's|its|my address is|the address is|address is|new address is|full address|address|correct address|"
                   r"मेरा पता|सही पता|पता|முகவரி|எனது முகவரி)\s*[:\-]?\s*", re.I)


def parse_address(text):
    res = {"line1": None, "landmark": None, "pincode": None, "pincode_invalid": None, "signal": False}
    t = (text or "").strip()
    from .safety import PHONE_RE, EMAIL_RE
    t = EMAIL_RE.sub(" ", PHONE_RE.sub(" ", t))          # never treat a phone number / email as address text
    t = re.sub(r"(?i)(?:^|[,.;])\s*(?:please\s+)?(?:call|contact|phone|mobile|whatsapp|my number|number)\b[^,.;]*", " ", t)
    pin = None
    m = re.search(PIN_MARK + r"\W{0,3}(\d{4,7})(?!\d)", t, re.I)
    if m:
        pin = m.group(1)
        t = t.replace(m.group(0), " ")
    else:
        m = re.search(r"(?<!\d)(\d{6})(?!\d)", t)
        if m:
            pin = m.group(1)
            t = t.replace(m.group(0), " ")
        else:
            m = re.search(r",\s*(\d{4,7})\s*[.!]?\s*$", t)
            if m:
                pin = m.group(1)
                t = t[:m.start()]
    if pin:
        if len(pin) == 6 and pin[0] != "0":
            res["pincode"] = pin
        else:
            res["pincode_invalid"] = pin
        res["signal"] = True
    # choose the address sentence
    sents = [s.strip() for s in re.split(r"(?<=[.!?।])\s+", t) if s.strip()]
    if len(sents) > 1:
        sents.sort(key=lambda s: (s.count(",") + sum(c.isdigit() for c in s) / 3.0), reverse=True)
        t = sents[0]
    t = INTRO.sub("", t.strip())
    t = INTRO.sub("", t)
    t = re.sub(r"^[^,:]{0,30}:\s*", "", t) if ":" in t[:32] else t
    segs = [s.strip(" .,।") for s in t.split(",")]
    segs = [s for s in segs if s]
    line, lm = [], None
    for s in segs:
        mm = LM_PREFIX.match(s) or LM_SUFFIX.match(s)
        if mm and lm is None:
            lm = mm.group(1).strip(" .,")
            continue
        # landmark marker inside a segment that also holds the tail, e.g. "Sector 21 near SBI ATM"
        mm2 = re.search(r"\b(?:near|nearby|landmark|opposite|opp|beside)\b\s*[:\-]?\s*(.+)$", s, re.I)
        if mm2 and lm is None and len(s[:mm2.start()].strip()) > 2:
            lm = mm2.group(1).strip(" .,")
            s = s[:mm2.start()].strip(" .,")
        elif LM_SUFFIX.match(s):
            pass
        line.append(s)
    cand = ", ".join(line)
    if cand and (re.search(r"\d", cand) or len(line) >= 3):
        res["line1"] = cand
    if lm:
        res["landmark"] = lm
    if res["line1"] or lm:
        res["signal"] = True
    return res


# ---------------- entry point ----------------
def analyze(text, now=None):
    now = now or now_ist()
    t = norm(text)
    a = {"text": text}
    a["lang"] = detect_language(text)
    a["yes"] = _has(t, YES)
    a["no"] = _has(t, NO)
    a["discount"] = _has(t, DISCOUNT)
    a["strong_refuse"] = _has(t, STRONG_REFUSE)
    a["weak_refuse"] = _has(t, WEAK_REFUSE)
    a["prepaid"] = _has(t, PREPAID)
    a["offtopic"] = _has(t, OFFTOPIC)
    a["no_landmark"] = _has(t, NO_LANDMARK)
    a["sunday"] = _has(t, WEEKDAYS[6])
    addr = parse_address(text)
    a["address"] = addr
    off = _day_from_text(t, now)
    a["day"] = off
    a["slot"] = _slot_from_text(t)
    return a


def valid_days(now=None, n=3):
    now = now or now_ist()
    out = []
    for i in range(0, n + 1):
        d = now + timedelta(days=i)
        if d.weekday() != 6:
            out.append((i, d))
    return out
