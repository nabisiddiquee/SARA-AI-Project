"""SARA Friend: per-turn language detection, language-switch requests and speech text for TTS.

Languages (one per turn, never locked for the whole conversation):
    "en"        English
    "hi"        Hindi in Devanagari
    "hinglish"  Hindi written in Latin letters (mixed with English words)
    "ur"        Urdu in Urdu (Nastaliq/Arabic) script
    "roman_ur"  Urdu written in Latin letters

Why this exists (root causes of "wrong words" / mispronunciation in Friend):
* Hinglish and Roman Urdu replies were sent to the Hindi / Urdu neural voices in Latin script, which
  read them with English letter-to-sound rules ("hai" -> "hay"). ``speech_text`` now gives the voice
  the script it actually reads: Devanagari for Hindi, Urdu script for Urdu (display text unchanged).
* Latin-script messages were "English" unless 2+ words of a tiny list matched, so most Hinglish was
  answered and voiced as English. ``detect`` scores large Hindi / Urdu / English word lists, and
  ``resolve`` uses the previous turn for short or ambiguous messages ("ok", "haan").
No AI call is made here: everything is deterministic and local.
"""

from __future__ import annotations

import re

LANGS = ("en", "hi", "hinglish", "ur", "roman_ur")
SETTINGS = ("auto",) + LANGS
NAMES = {"en": "English", "hi": "Hindi", "hinglish": "Hinglish", "ur": "Urdu", "roman_ur": "Roman Urdu"}

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_ARABIC = re.compile(r"[؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿]")
_WORD = re.compile(r"[a-z']+")

# Romanized lexicon: roman spellings = Devanagari = Urdu script. Used for detection AND for speech.
_LEXICON = """
hai|he|hay = है = ہے
hain|hein|hai'n = हैं = ہیں
tha = था = تھا
thi = थी = تھی
the = थे = تھے
ho = हो = ہو
hoon|hun|hu|hoo = हूँ = ہوں
hoga = होगा = ہوگا
hogi = होगी = ہوگی
honge = होंगे = ہوں گے
kya|kia|kyaa = क्या = کیا
kyun|kyon|kyu|kiyun = क्यों = کیوں
kaise|kese|kaisay|kesy|kaisy = कैसे = کیسے
kaisa|kesa = कैसा = کیسا
kaisi|kesi = कैसी = کیسی
kab = कब = کب
kahan|kahaan|kaha = कहाँ = کہاں
kaun|kon = कौन = کون
kitna = कितना = کتنا
kitne = कितने = کتنے
kitni = कितनी = کتنی
nahi|nahin|nhi|nai|nahee = नहीं = نہیں
haan|han|haa|haanji = हाँ = ہاں
ji|jee = जी = جی
mat = मत = مت
main|mai|mein = मैं = میں
mera = मेरा = میرا
meri = मेरी = میری
mere = मेरे = میرے
mujhe|mujhko|mjhe = मुझे = مجھے
hum|ham = हम = ہم
hamara|humara = हमारा = ہمارا
hamari|humari = हमारी = ہماری
hame|hamein|humein|humen = हमें = ہمیں
tum = तुम = تم
tumhara|tumhaara = तुम्हारा = تمہارا
tumhari = तुम्हारी = تمہاری
tumhare = तुम्हारे = تمہارے
tumhe|tumhein|tumhen = तुम्हें = تمہیں
tu = तू = تو
tera = तेरा = تیرا
teri = तेरी = تیری
aap|ap = आप = آپ
aapka|apka = आपका = آپ کا
aapki|apki = आपकी = آپ کی
aapke|apke = आपके = آپ کے
aapko|apko = आपको = آپ کو
wo|woh|vo|voh = वो = وہ
ye|yeh|yah = ये = یہ
yahan|yahaan|idhar = यहाँ = یہاں
wahan|wahaan|udhar = वहाँ = وہاں
ka = का = کا
ki = की = کی
ke = के = کے
ko = को = کو
se = से = سے
par|pe = पर = پر
aur|or = और = اور
bhi = भी = بھی
hi = ही = ہی
to = तो = تو
na = ना = نا
ek = एक = ایک
do = दो = دو
teen = तीन = تین
kuch|kuchh = कुछ = کچھ
koi = कोई = کوئی
sab = सब = سب
sabse = सबसे = سب سے
bahut|bohat|bohot|bht = बहुत = بہت
thoda = थोड़ा = تھوڑا
thodi = थोड़ी = تھوڑی
zyada|jyada|ziada = ज़्यादा = زیادہ
kam = कम = کم
bas = बस = بس
abhi = अभी = ابھی
aaj = आज = آج
kal = कल = کل
phir|fir = फिर = پھر
jab = जब = جب
tab = तब = تب
agar = अगर = اگر
lekin|magar = लेकिन = لیکن
kyunki|kyuki|kyonki = क्योंकि = کیونکہ
sirf = सिर्फ़ = صرف
saath|sath = साथ = ساتھ
baat = बात = بات
baatein|baaten = बातें = باتیں
din = दिन = دن
raat = रात = رات
subah = सुबह = صبح
shaam|sham = शाम = شام
kaam = काम = کام
ghar = घर = گھر
dost = दोस्त = دوست
yaar|yar = यार = یار
bhai = भाई = بھائی
dil = दिल = دل
pyaar|pyar = प्यार = پیار
zindagi = ज़िंदगी = زندگی
khush = ख़ुश = خوش
khushi = ख़ुशी = خوشی
dukh = दुख = دکھ
pareshan = परेशान = پریشان
pareshani = परेशानी = پریشانی
achha|accha|acha|achcha|achchha = अच्छा = اچھا
achhi|acchi|achi = अच्छी = اچھی
achhe|acche|ache = अच्छे = اچھے
bura = बुरा = برا
theek|thik|tik = ठीक = ٹھیک
badhiya|badiya|badia = बढ़िया = بڑھیا
mast = मस्त = مست
sach = सच = سچ
sahi = सही = صحیح
galat = ग़लत = غلط
arey|arre|are|arrey = अरे = ارے
chalo = चलो = چلو
batao|bataao = बताओ = بتاؤ
bataiye|batayiye = बताइए = بتائیے
bolo = बोलो = بولو
suno = सुनो = سنو
dekho = देखो = دیکھو
karo = करो = کرو
kariye|karein|karen = करें = کریں
kar = कर = کر
karna = करना = کرنا
karte = करते = کرتے
karti = करती = کرتی
karta = करता = کرتا
raha = रहा = رہا
rahi = रही = رہی
rahe = रहे = رہے
gaya = गया = گیا
gayi|gai = गई = گئی
gaye = गए = گئے
hua = हुआ = ہوا
hui = हुई = ہوئی
hue = हुए = ہوئے
chal = चल = چل
jao = जाओ = جاؤ
jana = जाना = جانا
aana|ana = आना = آنا
aao = आओ = آؤ
lagta = लगता = لگتا
lagti = लगती = لگتی
lag = लग = لگ
chahiye = चाहिए = چاہیے
chahta = चाहता = چاہتا
chahti = चाहती = چاہتی
sakta = सकता = سکتا
sakti = सकती = سکتی
sakte = सकते = سکتے
samajh = समझ = سمجھ
pata = पता = پتا
socha = सोचा = سوچا
sochna = सोचना = سوچنا
sunao = सुनाओ = سناؤ
sunna = सुनना = سننا
sunoge = सुनोगे = سنو گے
sunaun|sunau = सुनाऊँ = سناؤں
khelein|khelen = खेलें = کھیلیں
mazedaar|mazedar = मज़ेदार = مزیدار
maza|mazaa = मज़ा = مزہ
kahani = कहानी = کہانی
gaana|gana = गाना = گانا
gaane|gane = गाने = گانے
mood = मूड = موڈ
haal = हाल = حال
shukriya|shukria = शुक्रिया = شکریہ
dhanyavaad|dhanyawad = धन्यवाद = شکریہ
bilkul = बिल्कुल = بالکل
zaroor|zarur = ज़रूर = ضرور
shayad = शायद = شاید
waise|vaise = वैसे = ویسے
aise|aisa = ऐसा = ایسا
jaisa = जैसा = جیسا
matlab = मतलब = مطلب
umeed|ummeed = उम्मीद = امید
khayal|khyal|khayaal = ख़याल = خیال
neend = नींद = نیند
thak = थक = تھک
thaka = थका = تھکا
thaki = थकी = تھکی
bore = बोर = بور
janab = जनाब = جناب
inshallah = इंशाअल्लाह = ان شاء اللہ
mashallah = माशाअल्लाह = ماشاء اللہ
sara = सारा = سارہ
hamesha|humesha = हमेशा = ہمیشہ
kabhi = कभी = کبھی
waqt|wakt = वक़्त = وقت
khana = खाना = کھانا
paani|pani = पानी = پانی
log = लोग = لوگ
sochti = सोचती = سوچتی
sochta = सोचता = سوچتا
milte = मिलते = ملتے
milna = मिलना = ملنا
ghoomne|ghumne = घूमने = گھومنے
pehle|pahle = पहले = پہلے
baad = बाद = بعد
"""


def _parse(text: str):
    lex = {}
    for line in text.strip().splitlines():
        romans, dev, urd = (p.strip() for p in line.split("="))
        for r in romans.split("|"):
            lex[r.strip()] = (dev, urd)
    return lex


LEXICON = _parse(_LEXICON)
# Words that are also common English words: converted only next to another Hindi/Urdu word.
_AMBIGUOUS = {"main", "to", "do", "hi", "he", "the", "par", "pe", "bas", "sab", "tab", "jab", "kam", "na", "are",
              "or", "ho", "ye", "han", "mat", "bore", "mood", "ana", "sara", "hay", "chal", "mast", "pata", "ki",
              "ka", "ke", "se", "ek", "hum", "tum", "dil", "din", "lag", "kar"}
_HINDI_WORDS = set(LEXICON) - {"the", "to", "do", "he", "hi", "or", "are", "main", "bore", "mood", "par", "na",
                               "ho", "hay", "mat", "sara"}
_URDU_MARKERS = {"bohat", "bohot", "shukriya", "shukria", "janab", "inshallah", "mashallah", "kesy", "kaisay",
                 "kia", "hun", "khuda", "mohabbat", "zaroorat", "sahih", "jee", "aap", "ap"}
_URDU_STRONG = {"bohat", "janab", "inshallah", "mashallah", "kesy", "kaisay", "khuda", "zaroorat", "sahih"}
_ENGLISH = set("""i you he she it we they me him her us them my your his its our their mine yours is are was were be been
being am do does did have has had will would can could should shall may might must the a an and or but if then
so because of in on at to for from with about as by into over after before up down out not no yes what which who
whom whose when where why how this that these those there here all any some more most very just also only too
please thanks thank sorry hello hey hi okay ok sure really well good great nice bad fine tired feel feeling
today tomorrow yesterday day night morning tell talk speak know think want like love let lets let's go going get
got make made see look need help play song music story joke something anything nothing everything time life
english hindi urdu language""".split())

_NEUTRAL = {"ok", "okay", "yes", "no", "haan", "han", "haa", "ha", "hmm", "hm", "thanks", "thank", "shukriya", "sure",
            "acha", "accha", "achha", "theek", "thik", "ji", "jee", "yeah", "yep", "nope", "bye", "nahi", "hello", "hi",
            "hey", "wow", "nice", "cool", "bilkul", "zaroor", "you", "sara"}
_REQUEST = [
    ("roman_ur", re.compile(r"\broman urdu\b", re.I)),
    ("en", re.compile(r"\b(in english|english (mein|me|main|men)|speak english|talk in english|english bolo|"
                      r"angrezi (mein|me)|switch to english|reply in english)\b|अंग्रेज़ी में|अंग्रेजी में|انگریزی میں", re.I)),
    ("ur", re.compile(r"\b(in urdu|urdu (mein|me|main|men)|speak urdu|talk in urdu|urdu bolo|switch to urdu)\b|"
                      r"उर्दू में|اردو میں", re.I)),
    ("hinglish", re.compile(r"\b(in hinglish|hinglish (mein|me|main))\b", re.I)),
    ("hi", re.compile(r"\b(in hindi|hindi (mein|me|main|men)|speak hindi|talk in hindi|hindi bolo|switch to hindi)\b|"
                      r"हिंदी में|हिन्दी में|ہندی میں", re.I)),
]


def requested(text: str) -> str:
    """A language the user explicitly asks SARA to speak ("Can we speak in English?"), else ""."""
    t = text or ""
    for lang, rx in _REQUEST:
        if rx.search(t):
            return lang
    return ""


def detect(text: str) -> tuple[str, float]:
    """(language, confidence 0..1) from the script and word lists. Confidence < 0.5 = ambiguous."""
    t = text or ""
    if _ARABIC.search(t):
        return "ur", 1.0
    if _DEVANAGARI.search(t):
        return "hi", 1.0
    words = _WORD.findall(t.lower())
    if not words:
        return "en", 0.0
    if len(words) <= 2 and all(w in _NEUTRAL for w in words):
        return ("hinglish" if any(w in _HINDI_WORDS for w in words) else "en"), 0.3   # "ok", "haan": follow context
    hi = sum(1 for w in words if w in _HINDI_WORDS)
    en = sum(1 for w in words if w in _ENGLISH and w not in _HINDI_WORDS)
    ur_strong = sum(1 for w in words if w in _URDU_STRONG)
    ur = sum(1 for w in words if w in _URDU_MARKERS)
    if hi == 0 and en == 0:
        return "en", 0.3                        # names, "ok", emoji-free short words: ambiguous
    if hi > en or (hi and hi >= en and len(words) <= 4):
        lang = "roman_ur" if (ur_strong or ur >= 2) else "hinglish"
        return lang, min(1.0, 0.45 + 0.15 * hi - 0.05 * en)
    return "en", min(1.0, 0.45 + 0.12 * en - 0.1 * hi)


def resolve(text: str, setting: str = "auto", prev: str = "", spoken: bool = False) -> dict:
    """The language SARA should answer this turn in.

    A manual setting always wins. In Auto: an explicit request switches; Devanagari / Urdu script and
    clear English / Hinglish are followed per turn; short or ambiguous messages keep the previous
    turn's language (so "ok" after an Urdu reply stays Urdu)."""
    setting = setting if setting in SETTINGS else "auto"
    prev = prev if prev in LANGS else ""
    req = requested(text)
    det, conf = detect(text)
    if setting != "auto":
        return {"lang": setting, "detected": det, "source": "manual", "confidence": conf}
    if req:
        return {"lang": req, "detected": det, "source": "request", "confidence": 1.0}
    if spoken and det == "hi" and prev != "hi":
        # The hi-IN recognizer writes everything in Devanagari, even casual Hinglish speech:
        # answer in Hinglish (spoken by the same Hindi voice) unless the chat is already in Hindi.
        return {"lang": "hinglish", "detected": det, "source": "detected", "confidence": conf}
    if conf >= 0.5 or not prev:
        lang = det
        if prev == "ur" and det in ("hinglish", "roman_ur") and conf < 0.9:
            lang = "ur"                          # Roman reply to an Urdu-script conversation: stay in Urdu
        elif prev == "roman_ur" and det == "hinglish":
            lang = "roman_ur"                    # Hinglish and Roman Urdu share most words
        elif prev == "hi" and det == "hinglish" and conf < 0.9:
            lang = "hi"
        return {"lang": lang, "detected": det, "source": "detected", "confidence": conf}
    return {"lang": prev, "detected": det, "source": "context", "confidence": conf}


# --- speech text: what the voice reads (the display text is never changed) ------------------

_MD = [(re.compile(r"```.*?```", re.S), " "), (re.compile(r"`([^`]*)`"), r"\1"),
       (re.compile(r"\[([^\]]+)\]\([^)]+\)"), r"\1"), (re.compile(r"https?://\S+|www\.\S+"), " "),
       (re.compile(r"[*_#>~|]+"), ""), (re.compile(r"^\s*[-•]\s+", re.M), ""),
       (re.compile(r"[\U0001F000-\U0001FFFF☀-➿️‍]"), "")]


def clean(text: str) -> str:
    """No markdown, links, emoji or list markers in what is spoken."""
    t = text or ""
    for rx, rep in _MD:
        t = rx.sub(rep, t)
    t = re.sub(r"\.{3,}|…", ", ", t)            # "..." becomes a short pause, not "dot dot dot"
    return " ".join(t.split())


_TOKEN = re.compile(r"[A-Za-z']+|[^A-Za-z']+")


def _to_script(text: str, idx: int) -> str:
    parts = _TOKEN.findall(text)
    words = [i for i, p in enumerate(parts) if re.fullmatch(r"[A-Za-z']+", p)]
    conv = {}
    for i in words:
        w = parts[i].lower()
        if w in LEXICON and w not in _AMBIGUOUS:
            conv[i] = LEXICON[w][idx]
    # Ambiguous words ("main", "to", "do", "hi") only between Hindi/Urdu words: "tum hi ho", "kar do".
    changed = True
    while changed:
        changed = False
        for n, i in enumerate(words):
            w = parts[i].lower()
            if i in conv or w not in LEXICON:
                continue
            near = [words[k] for k in (n - 1, n + 1) if 0 <= k < len(words)]
            if any(k in conv for k in near):
                conv[i] = LEXICON[w][idx]
                changed = True
    out = "".join(conv.get(i, p) for i, p in enumerate(parts))
    if idx == 1:                                 # Urdu punctuation reads naturally to the Urdu voice
        out = out.replace("?", "؟").replace(",", "،")
    return out


def speech_text(text: str, lang: str) -> str:
    """Text for the neural voice of ``lang``: cleaned, "SARA" said as a name, and Roman Hindi / Roman
    Urdu written in the script that voice reads. People's names, numbers and English words stay as they are."""
    t = clean(text)
    if lang in ("hinglish",):
        t = _to_script(t, 0)
    elif lang in ("roman_ur",):
        t = _to_script(t, 1)
    t = re.sub(r"\bSARA\b", {"hi": "सारा", "hinglish": "सारा", "ur": "سارہ", "roman_ur": "سارہ"}.get(lang, "Sara"), t)
    return t


def tts_voice_lang(lang: str) -> str:
    """Which neural voice family speaks ``lang``: 'hi' (Swara), 'ur' (Gul) or 'en' (Neerja)."""
    return {"hi": "hi", "hinglish": "hi", "ur": "ur", "roman_ur": "ur"}.get(lang, "en")
