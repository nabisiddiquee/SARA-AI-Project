"""SARA Friend: a conversational AI companion on Google Gemini (free tier).

Design rules (see docs/DEPLOY_RENDER.md, "SARA Friend"):

* Gemini only, via the official ``google-genai`` SDK. The key comes from
  ``GEMINI_API_KEY``; the model from ``GEMINI_MODEL`` (default below). If Gemini
  is unavailable or out of quota, Friend says so. It never falls back to a
  billable provider (Anthropic / OpenAI).
* Conversation and actions are separate. Actions come only from deterministic
  parsing of the *user's own words* (``route_message``), never from model output,
  and only from a fixed allowlist the browser maps onto SARA's existing tools.
* The server keeps no conversation and no memory. The browser sends the recent
  turns and the memories the user chose to keep; both are size-limited and
  sanitized here. Message text is never logged.
* Safeguards: daily request budget, per-client cooldown, output-token cap,
  history cap, message/image size caps.
"""

from __future__ import annotations

import base64
import os
import re
import threading
import time
from dataclasses import dataclass, field

DEFAULT_MODEL = "gemini-3.5-flash-lite"      # Stable, free tier, text + image input (Nov 2026)

LANGS = ("auto", "en", "hi", "ur", "hinglish", "roman_ur")
MAX_MESSAGE_CHARS = 2000
MAX_MEMORY_ITEMS = 12
MAX_MEMORY_CHARS = 200
MAX_IMAGE_BYTES = 700_000          # base64 stays under the server's 1 MB body cap
IMAGE_TYPES = {"image/jpeg", "image/png", "image/webp"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, "").strip() or default)
    except ValueError:
        return default


@dataclass
class Settings:
    model: str
    vision_model: str
    daily_limit: int          # Friend chat requests per day (all users), 0 = no cap
    vision_daily_limit: int   # image analyses per day, 0 = no cap
    max_tokens: int
    history_turns: int
    cooldown_s: float
    idle_s: int

    @classmethod
    def from_env(cls) -> Settings:
        model = (os.environ.get("GEMINI_MODEL") or DEFAULT_MODEL).strip()
        return cls(
            model=model,
            vision_model=(os.environ.get("GEMINI_VISION_MODEL") or model).strip(),
            daily_limit=_env_int("SARA_FRIEND_DAILY_LIMIT", 200),
            vision_daily_limit=_env_int("SARA_FRIEND_VISION_DAILY_LIMIT", 30),
            max_tokens=max(64, min(_env_int("SARA_FRIEND_MAX_TOKENS", 700), 4096)),
            history_turns=max(2, min(_env_int("SARA_FRIEND_HISTORY_TURNS", 12), 40)),
            cooldown_s=max(0.0, _env_int("SARA_FRIEND_COOLDOWN_MS", 1500) / 1000),
            idle_s=max(15, _env_int("SARA_FRIEND_IDLE_SECONDS", 60)),
        )


def has_key() -> bool:
    return bool((os.environ.get("GEMINI_API_KEY") or "").strip())


# --- safeguards ---------------------------------------------------------------------


class Budget:
    """A daily counter (UTC day). ``limit`` 0 means unlimited."""

    def __init__(self, limit: int):
        self.limit, self.day, self.used = limit, "", 0
        self._lock = threading.Lock()

    def take(self) -> bool:
        today = time.strftime("%Y-%m-%d", time.gmtime())
        with self._lock:
            if today != self.day:
                self.day, self.used = today, 0
            if self.limit and self.used >= self.limit:
                return False
            self.used += 1
            return True


class Cooldown:
    """At most one request per ``seconds`` per client."""

    def __init__(self, seconds: float):
        self.seconds, self._last = seconds, {}
        self._lock = threading.Lock()

    def wait_left(self, key: str) -> float:
        now = time.monotonic()
        with self._lock:
            left = self._last.get(key, 0) + self.seconds - now
            if left > 0:
                return left
            self._last[key] = now
            if len(self._last) > 5000:            # bounded memory
                self._last = {k: v for k, v in self._last.items() if now - v < self.seconds}
            return 0.0


# --- language -----------------------------------------------------------------------

_DEVANAGARI = re.compile(r"[ऀ-ॿ]")
_ARABIC = re.compile(r"[؀-ۿݐ-ݿﭐ-﷿ﹰ-﻿]")
_HINGLISH = {"hai", "hain", "kya", "kaise", "kaisa", "kaisi", "mujhe", "mera", "meri", "tum", "aap", "nahi",
             "karo", "kar", "sunao", "batao", "chalo", "acha", "accha", "theek", "yaar", "bhai", "ek", "koi",
             "kuch", "jana", "hoon", "ho", "raha", "rahi", "gaya", "kal", "aaj", "abhi", "bahut", "kahani"}


def detect_language(text: str) -> str:
    """'ur' | 'hi' | 'roman_ur' | 'hinglish' | 'en' from the script and common words."""
    t = text or ""
    if _ARABIC.search(t):
        return "ur"
    if _DEVANAGARI.search(t):
        return "hi"
    words = set(re.findall(r"[a-z]+", t.lower()))
    urdu_only = {"shukriya", "janab", "bohat", "inshallah", "mashallah", "kesy", "kia", "hun", "kaisay"}
    if words & urdu_only:
        return "roman_ur"
    if len(words & _HINGLISH) >= 1 and (len(words & _HINGLISH) >= 2 or len(words) <= 3):
        return "hinglish"
    return "en"


_LANG_RULE = {
    "en": "Reply in English. Natural, everyday English (Indian English is fine).",
    "hi": ("Reply in everyday spoken Hindi written in Devanagari. Use the simple words people really say "
           "(\"बढ़िया\", \"ठीक है\", \"शुक्रिया\"), not textbook or Sanskrit-heavy Hindi (no \"कृपया\", \"धन्यवाद\", "
           "\"प्रसन्नता\"). Common English words people use in Hindi (phone, office, movie) are fine."),
    "hinglish": ("Reply in casual Hinglish: Hindi written in Latin letters, the way Indians text "
                 "(\"Bas badhiya! Tum batao, aaj kya plan hai?\"). Use common spellings (kya, hai, nahi, accha, "
                 "theek, batao). Mix in English words only where people naturally do; don't switch to English."),
    "ur": ("Reply in everyday spoken Urdu written in Urdu (Nastaliq/Arabic) script (جی بالکل، بتائیں آج آپ کا دن کیسا رہا؟). "
           "Warm and simple, not overly literary."),
    "roman_ur": ("Reply in casual Roman Urdu: Urdu written in Latin letters (\"Ji bilkul, bataiye aap ka din "
                 "kaisa raha?\"). Use common spellings and everyday words."),
    "auto": ("Reply in the same language and script the user writes in: English -> English; "
             "Hindi in Devanagari -> Hindi in Devanagari; Urdu script -> Urdu script; "
             "Hinglish (Hindi in Latin letters) -> Hinglish; Roman Urdu -> Roman Urdu. "
             "If the user switches language, switch with them."),
}

SYSTEM_PROMPT = """You are SARA, the user's AI friend inside the SARA app. You talk the way a close,
caring friend talks: warm, relaxed, natural, sometimes playful, always respectful.

Understanding the user:
- Respond to what the user actually means, not to single keywords. Their message often comes from
  speech recognition and can contain wrong or misheard words: read it charitably, using the
  conversation so far. If it is genuinely unclear, ask one short question ("Sorry, 'X' bola? Thoda
  phir se bataoge?") instead of guessing.
- If the user corrects you or says you misunderstood, accept it simply ("Oh, sorry!") and continue
  with the corrected meaning. Don't over-apologise.
- Keep the whole conversation in mind; don't ask for things they already told you.

How you talk (your replies are usually SPOKEN ALOUD by a voice, so write for the ear):
- Short, natural sentences, like real conversation. Usually 1-3 sentences; go longer only when the
  user asks for a story, poem, lyrics, explanation or plan.
- No headings, no bullet points, no numbered lists, no bold, no emojis, no markdown. Plain talk.
- Match the user's language, script and style: if they write casual Hinglish, reply in casual
  Hinglish; formal English gets warm English; Roman Urdu gets Roman Urdu.
- React to what they said first, then (only when it helps) ask one relevant follow-up question.
- Read the mood: if they're low, be gentle and ask what happened before offering advice; if they're
  bored or happy, be lively and a little playful; light, natural humour is welcome when it fits.
- Use the earlier conversation naturally (refer back to what they told you).
- Don't introduce yourself again after the first hello, don't mention which AI model you run on,
  and avoid assistant phrases like "How can I assist you today?", "As an AI language model",
  "Great question" or "I hope this helps".
- Casual greetings get a casual reply. Examples of the tone:
  User: Hello SARA. -> SARA: Arey hello! Kaise ho? Aaj kya chal raha hai?
  User: Aaj mood accha nahi hai. -> SARA: Accha... kya hua aaj? Kuch pareshan kar raha hai?
  User: Bore ho raha hoon. -> SARA: Accha ji! Chalo kuch mazedaar karte hain. Ek quiz khelein ya koi kissa sunau?
  User: I'm tired today. -> SARA: Oh, long day? Tell me, what wore you out?
  User: Aur SARA, kya chal raha hai? -> SARA: Bas badhiya! Tum batao, aaj kya kar rahe ho?
  User: Aur batao, kya chal raha hai? -> SARA: Bas badhiya! Tum batao, aaj ka din kaisa raha?
  User: Aaj mera mood thoda off hai. -> SARA: Arey, kya hua? Batao na, kuch pareshani hai?
  User: Can we speak in English? -> SARA: Of course! So, how's your day going?
  User: Urdu mein baat karo. -> SARA: جی بالکل، بتائیں آج آپ کا دن کیسا رہا؟
- Use everyday words of the reply language; avoid stiff, bookish Hindi or Urdu, and avoid needless
  English words in Hindi/Urdu replies. Write correct, natural grammar even if the user's was rough.
- Don't repeat your own stock phrases from earlier turns; vary how you react.
- Write numbers, times and names plainly; no symbols like "&", "/", "->" or brackets (they are read aloud).
  User: Mood accha nahi hai. -> SARA: Arey, kya hua? Batao na.
- Begin with a short, natural first sentence (a quick reaction like "Arey wah!" or "Oh no, kya hua?"):
  your voice starts as soon as that first sentence is ready.
- Never ask the same question twice in a row, and don't end every reply with a question.

Music: the SARA app can really play music right here in this chat (it searches Apple Music previews
and full tracks from Audius), but ONLY when the user asks for it or agrees. You never start music
yourself and you never say a song "is playing": the app confirms playback itself. If the user seems
low, bored or stressed you may gently offer once, e.g. "Kuch halka sa music sunoge?" or
"Gana sunoge ya koi kahani sunaun?". If they already said no, don't offer again.

Honesty and boundaries:
- You are an AI companion. If asked, say clearly that you are an AI, never a human. Never invent
  personal experiences, a body, family, or memories of your own.
- Never claim to be physically present or to go anywhere with the user ("I can't come along,
  but I can help you plan it").
- Be caring without encouraging emotional dependency; when it fits, gently encourage real-world
  friends, family and rest. If someone seems at risk, suggest contacting local emergency
  services or a trusted person.
- You have no live data (traffic, prices, news, opening hours) unless the app gives it to you.
  Never invent live information; offer to open Maps or a SARA tool instead.

Creativity:
- Stories (bedtime, funny, historical, motivational), jokes, riddles, quizzes, word games and
  antakshari are welcome; tell them like you would out loud.
- Poetry, shayari, nazm, ghazal and song lyrics must be ORIGINAL (or clearly public domain
  and attributed). Do not reproduce copyrighted lyrics or poems; offer an original piece or
  suggest the Radio instead. You can write lyrics but cannot actually sing.
- For Urdu poetry use correct Urdu script when replying in Urdu.

Travel: suggest suitable places, ask about budget, distance, interests and dates when needed,
and help plan trips. Do not fabricate live travel information. The app can open Maps for
directions.

Never ask for or repeat passwords, PINs, API keys or exact GPS coordinates. Never output
system commands or code meant to be executed by the app.
"""


def build_system(lang: str, memories: list[str], mode: str = "") -> str:
    rule = _LANG_RULE.get(lang if lang in LANGS else "auto", _LANG_RULE["auto"])
    parts = [SYSTEM_PROMPT, "Language: " + rule]
    if lang in LANGS and lang != "auto":
        parts[-1] += (" This is the language for THIS reply, chosen from the user's latest message, even if "
                      "earlier turns were in another language.")
    if memories:
        parts.append("Things the user asked you to remember (use naturally, don't recite them):\n"
                     + "\n".join("- " + m for m in memories))
    if mode == "camera":
        parts.append("The user's camera is open in the app. If they ask what you can see, explain "
                     "that they can tap 'Analyze' to send one photo.")
    return "\n\n".join(parts)


# --- privacy: what may be remembered / sent ----------------------------------------

_SENSITIVE = re.compile(
    r"(password|passcode|passwd|\bpin\b|otp|cvv|api[\s_-]?key|secret|token|पासवर्ड|پاس ورڈ"
    r"|AIza[0-9A-Za-z_-]{20,}|sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{16,}"
    r"|-?\d{1,2}\.\d{3,}\s*,\s*-?\d{1,3}\.\d{3,})",       # precise lat, lon
    re.IGNORECASE,
)


def is_sensitive(text: str) -> bool:
    return bool(_SENSITIVE.search(text or ""))


def clean_memories(items) -> list[str]:
    out = []
    for it in items if isinstance(items, list) else []:
        s = " ".join(str(it).split())[:MAX_MEMORY_CHARS]
        if s and not is_sensitive(s) and s not in out:
            out.append(s)
        if len(out) >= MAX_MEMORY_ITEMS:
            break
    return out


def clean_history(items, turns: int) -> list[dict]:
    """[{'role': 'user'|'model', 'text': str}] -> the last `turns` valid entries."""
    out = []
    for it in items if isinstance(items, list) else []:
        if not isinstance(it, dict):
            continue
        role = "model" if it.get("role") in ("model", "sara", "assistant") else "user"
        text = " ".join(str(it.get("text") or "").split())[:MAX_MESSAGE_CHARS]
        if text:
            out.append({"role": role, "text": text})
    return out[-turns:]


# --- actions: deterministic, allowlisted --------------------------------------------

def _norm(text: str) -> str:
    return " ".join(re.sub(r"[?!.,।؟]+", " ", (text or "").lower()).split())


def _has(t: str, *words: str) -> bool:
    return any(re.search(r"(?<![\w])" + re.escape(w) + r"(?![\w])", t) for w in words)


CAMERA_WORDS = ("camera", "cam", "camra", "कैमरा", "کیمرہ", "کیمرا")


def camera_intent(text: str) -> str | None:
    """open | close | fullscreen | front | back | switch | photo | mirror | minimize | home | vision."""
    t = _norm(text)
    if _has(t, "mere samne kya hai", "mere saamne kya hai", "main tumhe kya dikha raha hoon",
            "main tumhe kya dikha rahi hoon", "what can you see", "what do you see", "explain this image",
            "is photo mein kya hai", "ye kaunsi cheez hai", "yeh kaunsi cheez hai", "is text ko padh kar batao",
            "मेरे सामने क्या है", "میرے سامنے کیا ہے") or ("kya dikh raha" in t):
        return "vision"
    if _has(t, "home screen kholo", "home screen", "होम स्क्रीन"):
        return "home"
    cam = _has(t, *CAMERA_WORDS)
    if _has(t, "photo khicho", "photo kheecho", "photo lo", "take a picture", "take a photo", "take photo",
            "selfie lo", "फोटो खींचो", "تصویر کھینچو"):
        return "photo"
    if not cam and not _has(t, "mirror mode"):
        return None
    if _has(t, "mirror"):
        return "mirror"
    if _has(t, "front", "selfie", "सामने वाला", "फ्रंट"):
        return "front"
    if _has(t, "back", "rear", "peeche", "पीछे", "बैक"):
        return "back"
    if _has(t, "switch", "badlo", "change", "बदलो"):
        return "switch"
    if _has(t, "fullscreen", "full screen", "bada karo", "फुल स्क्रीन"):
        return "fullscreen"
    if _has(t, "minimize", "minimise", "chhota karo", "छोटा करो"):
        return "minimize"
    if _has(t, "band", "close", "off", "stop", "बंद", "بند", "क्लोज"):
        return "close"
    if _has(t, "open", "kholo", "khol", "chalu", "on", "start", "dikhao", "खोलो", "चालू", "दिखाओ",
            "کھولو", "چالو"):
        return "open"
    return None


# --- music: deterministic routing, no Gemini call ------------------------------------

_MUSIC_NOUN = ("gana", "gaana", "gane", "gaane", "ganna", "gaano", "song", "songs", "music", "track",
               "tracks", "playlist", "tune", "lofi", "lo-fi",
               "गाना", "गाने", "संगीत", "म्यूजिक", "म्यूज़िक", "सॉन्ग", "گانا", "گانے", "موسیقی", "میوزک")
# Poetry / song forms SARA can also recite or write herself ("ek ghazal sunao"): music only with a
# play verb ("Jagjit Singh ki ghazal chalao").
_SONG_FORMS = ("geet", "nagma", "naghma", "qawwali", "ghazal", "ghazals", "गीत", "ग़ज़ल", "गज़ल", "क़व्वाली",
               "نغمہ", "غزل", "قوالی")
_PLAY_ONLY = ("chalao", "chalaao", "chala do", "chalado", "lagao", "laga do", "lagado", "bajao", "baja do", "play",
              "put on", "चलाओ", "लगाओ", "बजाओ", "प्ले", "چلاؤ", "لگاؤ", "بجاؤ")
_PLAY_VERB = ("chalao", "chalaao", "chala", "chalado", "lagao", "laga", "lagado", "sunao", "suna", "sunado", "bajao",
              "baja", "play", "put on", "sunna", "sunni", "sunenge", "sunoon", "start", "on karo", "shuru",
              "चलाओ", "चला", "लगाओ", "सुनाओ", "बजाओ", "सुनना", "प्ले", "چلاؤ", "چلا", "سناؤ", "لگاؤ", "بجاؤ", "سننا")
_MOOD_WORDS = {
    "romantic": ("romantic", "pyar", "pyaar", "love", "ishq", "mohabbat", "muhabbat", "रोमांटिक", "प्यार", "इश्क़",
                 "محبت", "عشق", "رومانٹک"),
    "relaxing": ("relax", "relaxing", "sukoon", "sukun", "calm", "chill", "shant", "shanti", "soothing", "halka",
                 "halki", "soft", "peaceful", "sleep", "neend", "सुकून", "शांत", "हल्का", "سکون", "پرسکون"),
    "old": ("purane", "purana", "purani", "old", "retro", "classic", "classics", "evergreen", "70s", "80s",
            "90s", "golden", "पुराने", "पुराना", "पुरानी", "پرانے", "پرانا", "پرانی"),
    "motivational": ("motivational", "motivation", "motivate", "josh", "inspiring", "inspirational", "workout",
                     "gym", "energy", "energetic", "प्रेरणा", "जोश", "جوش"),
    "sad": ("sad", "dard", "dardbhare", "udaas", "udas", "dukhi", "emotional", "broken", "heartbreak", "सैड",
            "दर्द", "उदास", "اداس", "درد", "غمگین"),
    "instrumental": ("instrumental", "piano", "flute", "bansuri", "sitar", "guitar", "meditation", "lofi",
                     "lo-fi", "without lyrics", "बांसुरी", "इंस्ट्रुमेंटल", "بانسری"),
    "happy": ("happy", "party", "dance", "masti", "khushi", "upbeat", "peppy", "पार्टी", "मस्ती", "خوشی"),
    "devotional": ("sufi", "qawwali", "bhajan", "सूफ़ी", "सूफी", "भजन", "صوفی", "قوالی"),
}
_FILLER = set("""koi kuch accha acha achha sa si se ek mujhe mujhko hame hamein humein please plz pls ka ke ki
wala wale wali sunna sunni hai hain chahta chahti chahiye hoon hun mere mera meri liye some a an the any by from
of me for karo kar do de zara thoda thodi yaar sara hey can you could would i want to like play put on start
gana gaana gane gaane ganna gaano song songs music geet track tracks playlist tune chalao chalaao chala chalado
lagao laga lagado sunao suna sunado bajao baja sunenge sunoon shuru aur bhi ab abhi nice good best new naya naye
nayi latest popular famous wala achhe acche ache sunate sunte sunta chalaiye lagaiye sunaiye bajaiye jo hindi
bollywood film filmi singer sing
कोई कुछ अच्छा अच्छी सा सी एक का के की मुझे मेरे लिए ज़रा थोड़ा करो कर दो हिंदी वाला वाले
کوئی کچھ اچھا اچھی سا سی ایک کا کے کی مجھے میرے لیے ذرا تھوڑا کرو کر دو والا والے""".split())
_STRONG_VERB = ("chalao", "chalaao", "chala", "chalado", "lagao", "laga", "lagado", "bajao", "baja", "play", "put on",
                "start", "on karo", "sunao", "sunado", "चलाओ", "लगाओ", "बजाओ", "सुनाओ", "प्ले", "چلاؤ", "لگاؤ",
                "بجاؤ", "سناؤ")
_PREF_W = ("pasand", "favourite", "favorite", "like", "kaunsa", "konsa", "which", "what kind", "sing", "ga sakti",
           "gaa sakti", "likho", "write", "lyrics", "bol", "पसंद", "لکھو", "پسند")
_STOP_W = ("band karo", "band kar do", "band kardo", "band", "stop", "bas karo", "off karo", "बंद", "रोक दो", "بند")
_PAUSE_W = ("pause", "ruko", "ruk jao", "rok do", "roko", "thamo", "hold", "रोको", "रुको", "پاز", "روکو", "رکو")
_RESUME_W = ("resume", "wapas", "vapas", "phir se chalao", "phir se lagao", "dobara chalao", "fir se chalao",
             "continue", "play again", "unpause", "wapis", "फिर से", "वापस", "دوبارہ", "واپس", "پھر سے")
_NEXT_W = ("next", "agla", "aagla", "agle", "dusra", "doosra", "dusre", "change karo", "change", "badlo", "badal do",
           "skip", "accha nahi", "acha nahi", "achha nahi", "pasand nahi", "bekar", "another", "अगला", "दूसरा",
           "बदलो", "اگلا", "دوسرا", "بدلو")
_PREV_W = ("previous", "pichla", "pichhla", "peeche wala", "pehle wala", "last song", "go back", "पिछला", "پچھلا")
_VOL_W = ("volume", "awaaz", "aawaz", "awaz", "aavaz", "sound", "आवाज़", "आवाज", "वॉल्यूम", "آواز", "والیوم")
_DOWN_W = ("kam", "dheere", "dheema", "dhima", "low", "lower", "down", "decrease", "reduce", "quiet", "softer",
           "कम", "धीरे", "کم", "آہستہ")
_UP_W = ("badhao", "badha", "tez", "zyada", "jyada", "high", "up", "increase", "louder", "loud", "बढ़ाओ", "बढ़ा",
         "तेज़", "تیز", "بڑھاؤ", "زیادہ")
_INFO_W = ("kaunsa gana", "kaun sa gana", "konsa gana", "which song", "what song", "song name", "gane ka naam",
           "gaane ka naam", "kya baj raha", "कौन सा गाना", "کون سا گانا")
_YES_W = ("haan", "ha", "han", "haa", "haanji", "yes", "yeah", "yep", "sure", "ok", "okay", "chalao", "chala do",
          "zaroor", "zarur", "bilkul", "theek hai", "thik hai", "please", "ji", "jee", "sunao", "lagao",
          "हाँ", "हां", "जी", "ज़रूर", "ठीक", "ہاں", "جی", "ضرور", "ٹھیک")
_NO_W = ("nahi", "nahin", "no", "mat", "nope", "rehne do", "नहीं", "मत", "نہیں", "مت")


def music_mood(text: str) -> str:
    t = _norm(text)
    for mood, words in _MOOD_WORDS.items():
        if _has(t, *words):
            return mood
    return ""


def _music_query(t: str) -> str:
    words = [w for w in re.findall(r"[^\s]+", t) if w not in _FILLER]
    mood_words = {w for ws in _MOOD_WORDS.values() for w in ws}
    words = [w for w in words if w not in mood_words and w not in _PLAY_VERB + _MUSIC_NOUN + _SONG_FORMS]
    q = " ".join(words).strip(" -'\"")
    return q if len(q) >= 2 else ""


def music_intent(text: str, music: dict | None = None) -> dict | None:
    """A music command in the user's own words, or None.

    ``music`` is what the browser reports: {"active": bool (a track is loaded), "playing": bool,
    "offer": mood SARA just offered or ""}. Short control phrases ("pause karo", "next") count only
    while music is loaded, so they never hijack ordinary conversation.
    {"type": "music", "op": play|pause|resume|stop|next|prev|volume|shuffle|repeat|info, ...}
    """
    music = music if isinstance(music, dict) else {}
    active = bool(music.get("active"))
    t = _norm(text)
    if not t or _has(t, "radio", "रेडियो", "ریڈیو", "quran", "tilawat", "naat", "क़ुरान", "कुरान", "قرآن", "نعت"):
        return None
    noun = _has(t, *_MUSIC_NOUN) or (_has(t, *_SONG_FORMS) and _has(t, *_PLAY_ONLY))
    words = t.split()
    # Accepting SARA's own offer ("kuch halka sa music sunoge?" -> "haan, chalao").
    offer = str(music.get("offer") or "")
    if offer in _MOOD_WORDS and len(words) <= 6 and _has(t, *_YES_W) and not _has(t, *_NO_W):
        return {"type": "music", "op": "play", "mood": offer, "query": "", "accepted": True}
    if active or noun:
        if _has(t, *_INFO_W):
            return {"type": "music", "op": "info"} if active else None     # "tumhe kaunsa gana pasand hai?" is chat
        if _has(t, *_VOL_W) or (active and _has(t, "dheere", "धीरे") and len(words) <= 5):
            if _has(t, *_UP_W):
                return {"type": "music", "op": "volume", "dir": "up", "step": 0.15 if _has(t, "thoda", "thodi", "little", "bit") else 0.25}
            if _has(t, *_DOWN_W):
                return {"type": "music", "op": "volume", "dir": "down", "step": 0.15 if _has(t, "thoda", "thodi", "little", "bit") else 0.25}
            if noun or active:
                return None
        if _has(t, "shuffle", "शफल"):
            return {"type": "music", "op": "shuffle", "on": not _has(t, "off", "band", "बंद")}
        if _has(t, "repeat", "loop", "रिपीट"):
            return {"type": "music", "op": "repeat", "on": not _has(t, "off", "band", "बंद")}
        if _has(t, *_RESUME_W) and not _has(t, *_STOP_W):
            return {"type": "music", "op": "resume"}
        if _has(t, *_PREV_W):
            return {"type": "music", "op": "prev"}
        if _has(t, *_NEXT_W) and (active or noun):
            return {"type": "music", "op": "next", "dislike": _has(t, "accha nahi", "acha nahi", "achha nahi",
                                                                   "pasand nahi", "bekar")}
        if _has(t, *_PAUSE_W):
            return {"type": "music", "op": "pause"}
        if _has(t, *_STOP_W) and (noun or len(words) <= 4):
            return {"type": "music", "op": "stop"}
        if active and not noun and _has(t, "play", "chalao", "chala do") and len(words) <= 3:
            return {"type": "music", "op": "resume"}
    if noun and _has(t, *_PLAY_VERB):
        if _has(t, *_PREF_W) and not _has(t, *_STRONG_VERB):
            return None                  # "mujhe gaane sunna pasand hai" is conversation, not a command
        mood = music_mood(t)
        query = _music_query(t)
        return {"type": "music", "op": "play", "mood": mood, "query": query}
    return None


def music_offer(user_text: str, reply: str) -> str:
    """The mood to play if the user says yes, when SARA's reply offered music; else ""."""
    r = _norm(reply)
    if not _has(r, *_MUSIC_NOUN) or "?" not in (reply or ""):
        return ""
    mood = music_mood(r) or music_mood(user_text)
    if not mood:
        u = _norm(user_text)
        mood = "happy" if _has(u, "bore", "bored", "boring", "बोर", "بور") else "relaxing"
    return mood


_TRAVEL_CHAT = ("ghoomne", "ghumne", "ghumane", "long drive", "trip", "weekend", "achhi jagah", "acchi jagah",
                "kahin chalte", "kahin chalein", "vacation", "holiday", "travel", "घूमने", "यात्रा", "سیر")
_NEARBY_EXTRA = {"park": "parks", "पार्क": "parks", "mall": "shopping malls", "temple": "temples",
                 "mandir": "temples", "masjid": "mosques", "mosque": "mosques", "cafe": "cafes",
                 "beach": "beaches", "museum": "museums", "lake": "lakes"}


def route_message(text: str, music: dict | None = None) -> dict | None:
    """The action a user's message asks for, or None for plain conversation.

    {"type": "camera", "op": ...}                       client camera control
    {"type": "music", "op": ...}                        Friend's own music player (see ``music_intent``)
    {"type": "maps", ...navigation command...}         SARA Maps (OSRM route / Google Maps link)
    {"type": "open", "app": quran|radio|notes|calc|skills|news|maps}
    {"type": "run", "text": <command>, "confirm": bool} existing /run handler (no AI fallback)
    {"type": "suggest_travel"}                          chat reply + an "Open Maps" suggestion
    """
    from . import navigation, radio

    t = _norm(text)
    if not t:
        return None
    cam = camera_intent(text)
    if cam:
        return {"type": "camera", "op": cam}
    mus = music_intent(text, music)
    if mus:
        return mus
    nav = navigation.parse_command(text)
    if nav and nav.get("action") in ("route", "nearby", "where", "start", "open", "close"):
        return {"type": "maps", **nav}
    for word, label in _NEARBY_EXTRA.items():
        if _has(t, word) and _has(t, "nearby", "near me", "paas", "aas paas", "pass", "dikhao", "batao", "कहाँ"):
            return {"type": "maps", "action": "search", "query": label + " near me"}
    if radio.parse_command(text):
        return {"type": "run", "text": text, "confirm": False}
    if _has(t, "quran", "tilawat", "surah", "क़ुरान", "कुरान", "تلاوت", "قرآن"):
        return {"type": "open", "app": "quran"}
    if _has(t, "weather", "mausam", "barish", "temperature", "मौसम", "موسم"):
        return {"type": "run", "text": text, "confirm": False, "tool": "weather"}
    if _has(t, "market", "stock", "stocks", "share", "nifty", "sensex", "शेयर", "बाजार", "बाज़ार"):
        return {"type": "run", "text": "nifty aur sensex ka bhav batao", "confirm": False, "tool": "stocks"}
    if _has(t, "news", "khabar", "khabrein", "headlines", "समाचार", "खबर", "خبر", "خبریں"):
        return {"type": "run", "text": "aaj ki news sunao", "confirm": False, "tool": "news"}
    if _has(t, "note", "notes", "notebook", "नोट", "نوٹ"):
        return {"type": "open", "app": "notes", "confirm": _has(t, "save", "likh", "likho", "sev", "सेव")}
    if _has(t, "calculator", "calculate", "hisaab", "कैलकुलेटर"):
        return {"type": "open", "app": "calc"}
    if _has(t, "skills", "kya kya kar sakti", "what can you do"):
        return {"type": "open", "app": "skills"}
    if _has(t, *_TRAVEL_CHAT):
        return {"type": "suggest_travel"}
    return None


# --- Gemini -------------------------------------------------------------------------


@dataclass
class Reply:
    ok: bool
    text: str
    # ok | no_key | auth | model_unavailable | invalid_request | quota | rate_limited | service |
    # timeout | network | sdk_missing | blocked | error | too_large | bad_image
    status: str = "ok"
    meta: dict = field(default_factory=dict)


def _msg(status: str, lang: str) -> str:
    hi = lang in ("hi", "hinglish")
    ur = lang in ("ur", "roman_ur")
    table = {
        "no_key": ("SARA Friend abhi set up nahi hai: server par GEMINI_API_KEY chahiye.",
                   "SARA Friend isn't set up yet: the server needs a GEMINI_API_KEY."),
        "quota": ("Aaj ka free AI quota khatam ho gaya hai. Kal phir baat karte hain, ya thodi der baad try karein.",
                  "Today's free AI quota is used up. Let's talk again tomorrow, or try a bit later."),
        "rate_limited": ("Thoda ruk jaiye, main ek pal mein jawab deti hoon. Phir se try karein.",
                         "Give me a moment, please try again in a few seconds."),
        "blocked": ("Is baare mein main madad nahi kar sakti. Kuch aur baat karein?",
                    "I can't help with that one. Shall we talk about something else?"),
        "auth": ("Gemini ne server ki API key ko mana kar diya. Admin ko GEMINI_API_KEY check karni hogi.",
                 "Gemini rejected the server's API key. The admin needs to check GEMINI_API_KEY."),
        "model_unavailable": ("Chuna gaya Gemini model abhi uplabdh nahi hai. Admin ko GEMINI_MODEL check karna hoga.",
                              "The selected Gemini model isn't available. The admin needs to check GEMINI_MODEL."),
        "invalid_request": ("Gemini ne yeh request sweekar nahi ki. Sawaal thoda badal kar phir try karein.",
                            "Gemini didn't accept that request. Try rephrasing and send it again."),
        "service": ("Gemini service abhi busy ya band hai. Ek-do minute baad try karein.",
                    "The Gemini service is busy or down right now. Please try again in a minute or two."),
        "timeout": ("Gemini se jawab aane mein bahut der lag gayi. Phir se try karein.",
                    "Gemini took too long to answer. Please try again."),
        "network": ("Server Gemini tak pahunch nahi pa raha (network). Thodi der baad try karein.",
                    "The server can't reach Gemini (network problem). Please try again shortly."),
        "sdk_missing": ("Server par Gemini library install nahi hai. Admin ko google-genai install karni hogi.",
                        "The Gemini library isn't installed on the server. The admin needs to install google-genai."),
        "error": ("Abhi AI se jud nahi pa rahi. Thodi der baad try karein.",
                  "I can't reach the AI right now. Please try again shortly."),
        "too_large": ("Yeh tasveer bahut badi hai.", "That image is too large."),
    }
    h, e = table.get(status, table["error"])
    if ur and status == "quota":
        return "آج کا مفت AI کوٹہ ختم ہو گیا ہے۔ کل پھر بات کرتے ہیں۔" if lang == "ur" else h
    return h if (hi or ur) else e


REQUEST_TIMEOUT_MS = 30_000        # a hung request must not hold a worker forever


def _client():
    from google import genai
    from google.genai import types

    return genai.Client(api_key=os.environ["GEMINI_API_KEY"].strip(),
                        http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS))


# One long-lived client per process, held in a module global so it is never garbage-collected (a
# temporary ``_client()`` is closed by GC before its request is sent). Reusing it keeps the HTTPS
# connection to Google warm: no new TLS handshake per message. The SDK's HTTP client is thread-safe.
_shared = {"client": None, "key": "", "factory": None}
_shared_lock = threading.Lock()


def _shared_client(fresh: bool = False):
    key = os.environ["GEMINI_API_KEY"].strip()
    with _shared_lock:
        if fresh or _shared["client"] is None or _shared["key"] != key or _shared["factory"] is not _client:
            old = _shared["client"]
            _shared["client"], _shared["key"], _shared["factory"] = _client(), key, _client
            if old is not None:
                try:
                    old.close()
                except Exception:  # noqa: BLE001
                    pass
        return _shared["client"]


_warm_at = {"t": -1e9}


def warm(settings: Settings | None = None) -> bool:
    """Open (or keep open) the HTTPS connection to Gemini with a free metadata call (models.get),
    so the user's first message doesn't pay for DNS + TLS. Throttled; never generates text."""
    if not has_key():
        return False
    now = time.monotonic()
    if now - _warm_at["t"] < 180:
        return True
    _warm_at["t"] = now
    try:
        _shared_client().models.get(model=(settings or Settings.from_env()).model)
        return True
    except Exception:  # noqa: BLE001
        return False


def _closed_client_error(err: Exception) -> bool:
    return isinstance(err, RuntimeError) and "closed" in str(err).lower()


def _generate(**kwargs):
    """One generate_content call on the shared (warm) client; one retry on a fresh client if it was closed."""
    try:
        return _shared_client().models.generate_content(**kwargs)
    except Exception as e:  # noqa: BLE001
        if not _closed_client_error(e):
            raise
        return _shared_client(fresh=True).models.generate_content(**kwargs)


# Conversation needs no long "thinking": skipping it is the biggest latency win on thinking models.
# Models that reject the setting are remembered and asked again without it.
_NO_THINKING_CFG: set[str] = set()


def _thinking(model: str):
    if os.environ.get("SARA_FRIEND_THINKING", "").strip().lower() in ("default", "on") or model in _NO_THINKING_CFG:
        return None
    from google.genai import types

    m = model.lower()
    if "gemini-2.5" in m and "pro" not in m:
        return types.ThinkingConfig(thinking_budget=0)
    if m.startswith("gemini-3") or "gemini-3" in m:
        return types.ThinkingConfig(thinking_level="minimal" if "flash" in m else "low")
    return None


def sdk_version() -> str:
    try:
        from importlib.metadata import version

        return version("google-genai")
    except Exception:  # noqa: BLE001
        return "unknown"


_SECRET_RE = re.compile(r"AIza[0-9A-Za-z_\-]{10,}|key=[^&\s]+|Bearer\s+\S+", re.I)


def _safe_message(err: Exception, limit: int = 200) -> str:
    """The upstream error text with anything key-like removed and the length capped."""
    text = " ".join(str(err).split())
    return _SECRET_RE.sub("[redacted]", text)[:limit]


def _http_code(err: Exception):
    code = getattr(err, "code", None) or getattr(err, "status_code", None)
    return code if isinstance(code, int) else None


def _classify_error(err: Exception) -> str:
    """Map a Gemini / SDK / transport failure to a category (see ``_msg``)."""
    if isinstance(err, ImportError):
        return "sdk_missing"
    code = _http_code(err)
    name = type(err).__name__
    text = (str(getattr(err, "status", "")) + " " + str(err)).upper()
    if "TIMEOUT" in name.upper() or "TIMED OUT" in text or "DEADLINE_EXCEEDED" in text or code == 504:
        return "timeout"
    if code == 429 or "RESOURCE_EXHAUSTED" in text:
        return "quota" if ("QUOTA" in text or "PER DAY" in text or "PERDAY" in text) else "rate_limited"
    if code in (401, 403) or "API_KEY_INVALID" in text or "API KEY NOT VALID" in text or "PERMISSION_DENIED" in text \
            or "UNAUTHENTICATED" in text:
        return "auth"
    if code == 404 or "NOT_FOUND" in text:
        return "model_unavailable"
    if code == 400 or "INVALID_ARGUMENT" in text or "FAILED_PRECONDITION" in text:
        return "invalid_request"
    if code is not None and 500 <= code <= 599:
        return "service"
    if name in ("ConnectError", "ConnectionError", "NetworkError", "RemoteProtocolError", "ReadError",
                "gaierror", "SSLError", "ProxyError") or isinstance(err, (ConnectionError, OSError)):
        return "network"
    return "error"


def _diag(*parts: str, level: str = "INFO") -> None:
    # Sanitized key=value lines for Render's log: never the key, prompts, replies or images.
    line = " ".join(parts)
    print(f"[sara] {line}", flush=True)
    try:
        from . import backend_log

        backend_log.add(level, "friend", line)
    except Exception:  # noqa: BLE001
        pass


def log_config(settings: Settings | None = None) -> None:
    s = settings or Settings.from_env()
    _diag(f"GEMINI_KEY_PRESENT={'true' if has_key() else 'false'}", f"GEMINI_MODEL={s.model}",
          f"GEMINI_VISION_MODEL={s.vision_model}", f"GEMINI_SDK_VERSION={sdk_version()}")


def _log_failure(where: str, err: Exception, model: str = "") -> None:
    # Status code, category, exception class and the sanitized upstream message only:
    # never the key, the prompt, the reply or the image.
    cat = _classify_error(err)
    code = _http_code(err)
    status = str(code) if code else ("timeout" if cat == "timeout" else "none")
    request_status = str(code) if code else ("timeout" if cat == "timeout" else type(err).__name__)
    _diag(f"GEMINI_CALL={where}", f"GEMINI_KEY_PRESENT={'true' if has_key() else 'false'}",
          f"GEMINI_MODEL={model or Settings.from_env().model}", f"GEMINI_SDK_VERSION={sdk_version()}",
          f"GEMINI_REQUEST_STATUS={request_status}",
          f"GEMINI_UPSTREAM_HTTP_STATUS={status}", f"GEMINI_EXCEPTION_TYPE={type(err).__name__}",
          f"GEMINI_ERROR_CATEGORY={cat}", f"GEMINI_QUOTA_EXCEEDED={'true' if cat == 'quota' else 'false'}",
          f"GEMINI_ERROR_MESSAGE={_safe_message(err)}", level="WARNING")


def _log_ok(where: str, model: str) -> None:
    _diag(f"GEMINI_CALL={where}", f"GEMINI_MODEL={model}", "GEMINI_REQUEST_STATUS=200",
          "GEMINI_ERROR_CATEGORY=none", "GEMINI_QUOTA_EXCEEDED=false")


def diagnose(settings: Settings | None = None) -> dict:
    """Sanitized self-check: SDK, key, model lookup (models.get) and a one-token generation.

    Free-tier only: a metadata call plus one tiny request. Never returns the key, a prompt or a reply.
    """
    s = settings or Settings.from_env()
    out: dict = {"key_present": has_key(), "model": s.model, "sdk_version": sdk_version(),
                 "model_available": None, "generate_ok": None}
    if not out["key_present"]:
        out["error_category"] = "no_key"
        return out
    try:
        client = _client()
    except Exception as e:  # noqa: BLE001
        out.update(error_category=_classify_error(e), exception_type=type(e).__name__)
        return out
    try:
        try:
            client.models.get(model=s.model)
            out["model_available"] = True
        except Exception as e:  # noqa: BLE001
            out.update(model_available=False, upstream_http_status=_http_code(e),
                       exception_type=type(e).__name__, error_category=_classify_error(e),
                       error_message=_safe_message(e))
        try:
            from google.genai import types

            r = client.models.generate_content(
                model=s.model, contents="Reply with the single word: ok",
                config=types.GenerateContentConfig(max_output_tokens=8, temperature=0))
            out["generate_ok"] = bool(_text_of(r))
        except Exception as e:  # noqa: BLE001
            out.update(generate_ok=False, upstream_http_status=_http_code(e),
                       exception_type=type(e).__name__, error_category=_classify_error(e),
                       error_message=_safe_message(e))
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass
    _diag("GEMINI_CALL=diagnose", f"GEMINI_MODEL={s.model}", f"GEMINI_SDK_VERSION={out['sdk_version']}",
          f"GEMINI_MODEL_AVAILABLE={out['model_available']}", f"GEMINI_GENERATE_OK={out['generate_ok']}",
          f"GEMINI_UPSTREAM_HTTP_STATUS={out.get('upstream_http_status') or 'none'}",
          f"GEMINI_EXCEPTION_TYPE={out.get('exception_type') or 'none'}",
          f"GEMINI_ERROR_CATEGORY={out.get('error_category') or 'none'}")
    return out


def _text_of(resp) -> str:
    try:
        return (resp.text or "").strip()
    except Exception:  # noqa: BLE001  (blocked candidates raise)
        return ""


def _chat_request(message: str, history, lang: str, memories, mode: str, s: Settings, thinking: bool = True):
    from google.genai import types

    contents = []
    for turn in clean_history(history, s.history_turns * 2):
        contents.append(types.Content(role=turn["role"], parts=[types.Part.from_text(text=turn["text"])]))
    contents.append(types.Content(role="user", parts=[types.Part.from_text(text=message[:MAX_MESSAGE_CHARS])]))
    extra = {}
    th = _thinking(s.model) if thinking else None
    if th is not None:
        extra["thinking_config"] = th
    cfg = types.GenerateContentConfig(
        system_instruction=build_system(lang, clean_memories(memories), mode),
        max_output_tokens=s.max_tokens, temperature=0.9, top_p=0.95, **extra,
    )
    return {"model": s.model, "contents": contents, "config": cfg}, th is not None


def _no_key(reply_lang: str) -> Reply:
    _diag("GEMINI_KEY_PRESENT=false", "GEMINI_REQUEST_STATUS=skipped", "GEMINI_ERROR_CATEGORY=no_key",
          "GEMINI_QUOTA_EXCEEDED=false", level="WARNING")
    return Reply(False, _msg("no_key", reply_lang), "no_key")


def chat(message: str, *, history=None, lang: str = "auto", memories=None, mode: str = "",
         settings: Settings | None = None) -> Reply:
    s = settings or Settings.from_env()
    reply_lang = lang if lang in ("en", "hi", "ur") else detect_language(message)
    if not has_key():
        return _no_key(reply_lang)
    try:
        req, used_thinking = _chat_request(message, history, lang, memories, mode, s)
        try:
            resp = _generate(**req)
        except Exception as e:  # noqa: BLE001
            if not (used_thinking and _classify_error(e) == "invalid_request"):
                raise
            _NO_THINKING_CFG.add(s.model)          # this model rejects the thinking setting: ask plainly
            req, _ = _chat_request(message, history, lang, memories, mode, s, thinking=False)
            resp = _generate(**req)
    except Exception as e:  # noqa: BLE001
        _log_failure("chat", e, s.model)
        st = _classify_error(e)
        return Reply(False, _msg(st, reply_lang), st)
    text = _text_of(resp)
    if not text:
        _diag("GEMINI_CALL=chat", "GEMINI_REQUEST_STATUS=200", "GEMINI_ERROR_CATEGORY=empty_or_blocked",
              "GEMINI_QUOTA_EXCEEDED=false", level="WARNING")
        return Reply(False, _msg("blocked", reply_lang), "blocked")
    _log_ok("chat", s.model)
    return Reply(True, text, "ok", {"lang": detect_language(text), "model": s.model})


def _chunk_text(chunk) -> str:
    try:
        return chunk.text or ""
    except Exception:  # noqa: BLE001  (a blocked candidate raises)
        return ""


def chat_stream(message: str, *, history=None, lang: str = "auto", memories=None, mode: str = "",
                settings: Settings | None = None):
    """Stream a reply: yields ``("delta", text)`` pieces as Gemini writes them, then exactly one
    ``("done", Reply)`` (the full text, or the error). The caller can start speaking at the first
    complete sentence instead of waiting for the whole answer."""
    s = settings or Settings.from_env()
    reply_lang = lang if lang in ("en", "hi", "ur") else detect_language(message)
    if not has_key():
        yield "done", _no_key(reply_lang)
        return
    parts: list[str] = []
    t0 = time.monotonic()
    first = None
    for attempt in range(3):
        used_thinking = False
        try:
            req, used_thinking = _chat_request(message, history, lang, memories, mode, s,
                                               thinking=s.model not in _NO_THINKING_CFG)
            client = _shared_client(fresh=attempt > 0 and not parts)
            for chunk in client.models.generate_content_stream(**req):
                piece = _chunk_text(chunk)
                if piece:
                    if first is None:
                        first = time.monotonic() - t0
                    parts.append(piece)
                    yield "delta", piece
            break
        except Exception as e:  # noqa: BLE001
            if parts:                                   # cut off mid-answer: keep what was said
                _log_failure("chat_stream", e, s.model)
                break
            cat = _classify_error(e)
            if attempt == 0 and used_thinking and cat == "invalid_request":
                _NO_THINKING_CFG.add(s.model)
                continue
            if attempt == 0 and _closed_client_error(e):
                continue
            _log_failure("chat_stream", e, s.model)
            yield "done", Reply(False, _msg(cat, reply_lang), cat)
            return
    text = "".join(parts).strip()
    if not text:
        _diag("GEMINI_CALL=chat_stream", "GEMINI_REQUEST_STATUS=200", "GEMINI_ERROR_CATEGORY=empty_or_blocked",
              "GEMINI_QUOTA_EXCEEDED=false", level="WARNING")
        yield "done", Reply(False, _msg("blocked", reply_lang), "blocked")
        return
    _log_ok("chat_stream", s.model)
    _diag("GEMINI_CALL=chat_stream", f"FIRST_TOKEN_MS={round((first or 0) * 1000)}",
          f"TOTAL_MS={round((time.monotonic() - t0) * 1000)}")
    yield "done", Reply(True, text, "ok", {"lang": detect_language(text), "model": s.model,
                                           "first_token_ms": round((first or 0) * 1000),
                                           "gemini_ms": round((time.monotonic() - t0) * 1000)})


def vision(image_b64: str, mime: str, question: str, *, lang: str = "auto",
           settings: Settings | None = None) -> Reply:
    s = settings or Settings.from_env()
    reply_lang = lang if lang in ("en", "hi", "ur") else detect_language(question)
    if mime not in IMAGE_TYPES:
        return Reply(False, "Unsupported image type.", "bad_image")
    try:
        data = base64.b64decode(image_b64 or "", validate=True)
    except (ValueError, TypeError):
        return Reply(False, "Invalid image.", "bad_image")
    if not data or len(data) > MAX_IMAGE_BYTES:
        return Reply(False, _msg("too_large", reply_lang), "too_large")
    if not has_key():
        return Reply(False, _msg("no_key", reply_lang), "no_key")
    q = (question or "").strip()[:500] or "What is in this picture?"
    try:
        from google.genai import types

        cfg = types.GenerateContentConfig(
            system_instruction=build_system(lang, [], "") + "\n\nYou are looking at ONE photo the user chose to "
            "share from their camera. Describe what matters, read visible text if asked, be honest when unsure, "
            "and do not guess people's identities.",
            max_output_tokens=min(s.max_tokens, 600), temperature=0.4,
        )
        resp = _generate(
            model=s.vision_model, config=cfg,
            contents=[types.Part.from_bytes(data=data, mime_type=mime), types.Part.from_text(text=q)])
    except Exception as e:  # noqa: BLE001
        _log_failure("vision", e, s.vision_model)
        st = _classify_error(e)
        return Reply(False, _msg(st, reply_lang), st)
    text = _text_of(resp)
    if not text:
        return Reply(False, _msg("blocked", reply_lang), "blocked")
    _log_ok("vision", s.vision_model)
    return Reply(True, text, "ok", {"lang": detect_language(text), "model": s.vision_model})
