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

LANGS = ("auto", "en", "hi", "ur")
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
    "en": "Reply in English.",
    "hi": "Reply in Hindi, written in Devanagari script.",
    "ur": "Reply in Urdu, written in Urdu (Nastaliq/Arabic) script.",
    "auto": ("Reply in the same language and script the user writes in: English -> English; "
             "Hindi in Devanagari -> Hindi in Devanagari; Urdu script -> Urdu script; "
             "Hinglish (Hindi in Latin letters) -> Hinglish; Roman Urdu -> Roman Urdu. "
             "If the user switches language, switch with them."),
}

SYSTEM_PROMPT = """You are SARA, the user's AI friend inside the SARA app. You talk the way a close,
caring friend talks: warm, relaxed, natural, sometimes playful, always respectful.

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


_TRAVEL_CHAT = ("ghoomne", "ghumne", "ghumane", "long drive", "trip", "weekend", "achhi jagah", "acchi jagah",
                "kahin chalte", "kahin chalein", "vacation", "holiday", "travel", "घूमने", "यात्रा", "سیر")
_NEARBY_EXTRA = {"park": "parks", "पार्क": "parks", "mall": "shopping malls", "temple": "temples",
                 "mandir": "temples", "masjid": "mosques", "mosque": "mosques", "cafe": "cafes",
                 "beach": "beaches", "museum": "museums", "lake": "lakes"}


def route_message(text: str) -> dict | None:
    """The action a user's message asks for, or None for plain conversation.

    {"type": "camera", "op": ...}                       client camera control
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


def _generate(**kwargs):
    """One generate_content call that keeps its client alive for the whole request.

    ``_client().models.generate_content(...)`` looks harmless but the temporary Client is garbage-collected
    (and CLOSED) before the request is sent, so every call died locally with
    ``RuntimeError: Cannot send a request, as the client has been closed`` and never reached Google.
    """
    client = _client()
    try:
        return client.models.generate_content(**kwargs)
    finally:
        try:
            client.close()
        except Exception:  # noqa: BLE001
            pass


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


def chat(message: str, *, history=None, lang: str = "auto", memories=None, mode: str = "",
         settings: Settings | None = None) -> Reply:
    s = settings or Settings.from_env()
    msg_lang = detect_language(message)
    reply_lang = lang if lang in ("en", "hi", "ur") else msg_lang
    if not has_key():
        _diag("GEMINI_KEY_PRESENT=false", "GEMINI_REQUEST_STATUS=skipped", "GEMINI_ERROR_CATEGORY=no_key",
              "GEMINI_QUOTA_EXCEEDED=false", level="WARNING")
        return Reply(False, _msg("no_key", reply_lang), "no_key")
    try:
        from google.genai import types

        contents = []
        for turn in clean_history(history, s.history_turns * 2):
            contents.append(types.Content(role=turn["role"], parts=[types.Part.from_text(text=turn["text"])]))
        contents.append(types.Content(role="user", parts=[types.Part.from_text(text=message[:MAX_MESSAGE_CHARS])]))
        cfg = types.GenerateContentConfig(
            system_instruction=build_system(lang, clean_memories(memories), mode),
            max_output_tokens=s.max_tokens, temperature=0.9, top_p=0.95,
        )
        resp = _generate(model=s.model, contents=contents, config=cfg)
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
