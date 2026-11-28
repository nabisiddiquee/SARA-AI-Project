"""Smart Maps & Navigation: understand route / nearby / location commands in
Hindi, English and Hinglish, and build official Google Maps URLs.

    "Mujhe Noida se Patna jana hai"   -> route  Noida -> Patna (driving)
    "Noida se Patna ka rasta dikhao"  -> route  Noida -> Patna
    "Delhi airport jana hai"          -> route  (current location) -> Delhi airport
    "Nearby hospital dikhao"          -> nearby hospitals
    "Start navigation" / "Open Google Maps" / "Close map"

``parse_command`` never touches the network. Google Maps URLs follow the
public Maps URLs API (https://developers.google.com/maps/documentation/urls),
which needs no API key. They are always opened by the user's browser or phone,
never by the server.
"""

from __future__ import annotations

import re
import unicodedata
from urllib.parse import parse_qs, urlencode, urlsplit

MODES = ("driving", "walking", "bicycling", "transit")
DEFAULT_MODE = "driving"
MAX_PLACE_CHARS = 120

GOOGLE_DIR = "https://www.google.com/maps/dir/"
GOOGLE_SEARCH = "https://www.google.com/maps/search/"

# --- vocabulary -----------------------------------------------------------------

# Travel-mode words (checked as whole words). "bike" means a motorbike in
# Indian usage, so it stays "driving".
_MODE_WORDS: dict[str, tuple[str, ...]] = {
    "walking": ("walk", "walking", "on foot", "paidal", "pedal", "पैदल"),
    "bicycling": ("cycle", "cycling", "bicycle", "saikil", "cycle se", "साइकिल"),
    "transit": ("bus", "train", "metro", "transit", "public transport", "local train",
                "बस", "ट्रेन", "मेट्रो"),
    "driving": ("car", "drive", "driving", "gaadi", "gadi", "taxi", "cab", "bike", "kaar",
                "कार", "गाड़ी", "गाडी"),
}

# Nearby categories: key -> (English label, Hindi label, Google query, synonyms).
CATEGORIES: dict[str, tuple[str, str, str, tuple[str, ...]]] = {
    "hospital": ("hospitals", "अस्पताल", "hospitals",
                 ("hospital", "hospitals", "aspatal", "asptal", "clinic", "अस्पताल", "हॉस्पिटल")),
    "restaurant": ("restaurants", "रेस्टोरेंट", "restaurants",
                   ("restaurant", "restaurants", "restraunt", "dhaba", "food", "khana", "eatery",
                    "रेस्टोरेंट", "ढाबा", "खाना")),
    "petrol_pump": ("petrol pumps", "पेट्रोल पंप", "petrol pump",
                    ("petrol pump", "petrol", "fuel", "gas station", "fuel station", "diesel",
                     "पेट्रोल पंप", "पेट्रोल")),
    "atm": ("ATMs", "एटीएम", "ATM", ("atm", "atms", "एटीएम")),
    "bank": ("banks", "बैंक", "banks", ("bank", "banks", "बैंक")),
    "hotel": ("hotels", "होटल", "hotels", ("hotel", "hotels", "lodge", "होटल")),
    "railway_station": ("railway stations", "रेलवे स्टेशन", "railway station",
                        ("railway station", "railway", "train station", "station", "रेलवे स्टेशन",
                         "स्टेशन")),
    "airport": ("airports", "एयरपोर्ट", "airport",
                ("airport", "airports", "hawai adda", "एयरपोर्ट", "हवाई अड्डा")),
    "pharmacy": ("pharmacies", "मेडिकल स्टोर", "pharmacy",
                 ("pharmacy", "pharmacies", "chemist", "medical store", "medical shop", "dawai",
                  "dawa", "दवाई", "दवा", "मेडिकल")),
    "parking": ("parking", "पार्किंग", "parking", ("parking", "पार्किंग")),
    "ev_charging": ("EV charging stations", "ईवी चार्जिंग स्टेशन", "EV charging station",
                    ("ev charging", "ev charger", "ev station", "charging station", "charging point",
                     "ईवी चार्जिंग", "चार्जिंग स्टेशन")),
}

_NEARBY_WORDS = (
    "nearby", "near me", "nearest", "near by", "around me", "close by", "paas", "pass mein",
    "aas paas", "aaspaas", "aas-paas", "nazdeek", "najdeek", "nazdiki", "nazdeeki", "najdiki",
    "kareeb", "qareeb", "पास", "नज़दीक", "नजदीक", "नज़दीकी", "नजदीकी", "आसपास", "आस पास",
)

_HOME_WORDS = {"ghar", "home", "घर", "apne ghar", "mere ghar", "my home"}

# Words that wrap a destination in Hinglish/Hindi but aren't part of it.
_LEAD = r"(?:mujhe|muje|mujhko|main|mai|mein|hume|humein|hamein|hum|i|मुझे|मैं|हमें|हम)"
_TIME = r"(?:abhi|aaj|kal|jaldi|turant|अभी|आज|कल|जल्दी)"
_JANA = r"(?:jana|jaana|jaana|janaa|jane|jaane|जाना|जाने)"
_HAI = r"(?:hai|he|h|hain|है|हैं)"
_RASTA = (r"(?:ka|ki|ke|का|की|के)\s+(?:rasta|raasta|rastaa|route|raah|direction|directions|"
          r"navigation|map|naksha|रास्ता|रूट|नक्शा|मैप|दिशा)")
# Destination-only form without map words, so "delhi ka map" keeps opening the
# existing map view (web.parse) instead of a route.
_RASTA_DEST = (r"(?:ka|ki|ke|का|की|के)\s+(?:rasta|raasta|rastaa|route|raah|direction|directions|"
               r"navigation|रास्ता|रूट|दिशा)")
_SHOW = r"(?:dikhao|dikha|dikhaiye|dikhado|batao|bata|bataiye|batado|kholo|chahiye|दिखाओ|बताओ|खोलो|चाहिए)"


# Word characters incl. Devanagari: its vowel signs (matras) are not \w in Python.
_W = r"[\w\u0900-\u097F]"


def _norm(text: str) -> str:
    t = text.lower().replace("’", "'")
    t = re.sub(r"[?!.,।;:]+", " ", t)
    return " ".join(t.split())


def _has_word(t: str, words) -> bool:
    return any(re.search(rf"(?<!{_W}){re.escape(w)}(?!{_W})", t) for w in words)


def detect_mode(text: str) -> str | None:
    """Travel mode named in the text, or None."""
    t = _norm(text)
    for mode in ("walking", "bicycling", "transit", "driving"):
        if _has_word(t, _MODE_WORDS[mode]):
            return mode
    return None


def _strip_mode_words(place: str) -> str:
    words = [w for ws in _MODE_WORDS.values() for w in ws]
    words += ["se", "by", "via", "on", "through", "से", "द्वारा"]
    out = place
    for w in sorted(words, key=len, reverse=True):
        out = re.sub(rf"(?<!{_W}){re.escape(w)}(?!{_W})", " ", out)
    return out


def clean_place(raw: str) -> str:
    """Tidy a place name taken from speech: trim filler words, keep it short."""
    p = " " + (raw or "") + " "
    p = re.sub(rf"(?<!{_W}){_LEAD}(?!{_W})", " ", p)
    p = re.sub(rf"(?<!{_W}){_TIME}(?!{_W})", " ", p)
    p = re.sub(rf"(?<!{_W})(?:tak|तक|the|to|please|plz|kripya|कृपया)(?!{_W})", " ", p)
    p = _strip_mode_words(p)
    # Keep letters (any script, incl. combining vowel signs), digits and a few
    # address characters; drop other punctuation/symbols.
    p = "".join(c if unicodedata.category(c)[0] in "LMN" or c in " -&'/()" else " " for c in p)
    p = " ".join(p.split())[:MAX_PLACE_CHARS].strip(" -'/")
    return p


def _title(place: str) -> str:
    """Display form: capitalise Latin words, leave Devanagari alone."""
    return " ".join(w[:1].upper() + w[1:] if w.isascii() else w for w in place.split())


# --- command patterns -----------------------------------------------------------

# Source + destination.
_ROUTE_PATTERNS = [
    # "mujhe noida se patna jana hai", "noida se patna paidal jana hai"
    rf"^(?:{_LEAD}\s+)?(?:{_TIME}\s+)?(?P<src>.+?)\s+(?:se|से)\s+(?P<dst>.+?)\s+(?:tak\s+|तक\s+)?{_JANA}(?:\s+{_HAI})?(?:\s+\w+)?$",
    # "noida se patna ka rasta dikhao", "noida se patna tak ka route batao"
    rf"^(?:{_LEAD}\s+)?(?P<src>.+?)\s+(?:se|से)\s+(?P<dst>.+?)\s+(?:tak\s+|तक\s+)?{_RASTA}(?:\s+{_SHOW})?(?:\s+\w+)?$",
    # "route from noida to patna", "directions from noida to patna by car"
    r"^(?:show\s+(?:me\s+)?)?(?:the\s+)?(?:route|routes|directions?|way|navigation|navigate|path)\s+from\s+(?P<src>.+?)\s+to\s+(?P<dst>.+?)$",
    # "navigate from noida to patna", "how to go from noida to patna"
    r"^(?:navigate|drive|walk|cycle|travel|go|get)\s+from\s+(?P<src>.+?)\s+to\s+(?P<dst>.+?)$",
    r"^how\s+(?:do\s+i\s+|can\s+i\s+|to\s+)?(?:go|get|reach|travel)\s+from\s+(?P<src>.+?)\s+to\s+(?P<dst>.+?)$",
    # "noida to patna route", "noida to patna directions"
    r"^(?P<src>.+?)\s+to\s+(?P<dst>.+?)\s+(?:route|directions?|navigation|map|rasta|raasta)$",
]

# Destination only (start = current location).
_DEST_PATTERNS = [
    # "delhi airport jana hai", "mujhe abhi patna jaana hai"
    rf"^(?:{_LEAD}\s+)?(?:{_TIME}\s+)?(?P<dst>.+?)\s+{_JANA}(?:\s+{_HAI})?$",
    # "patna kaise jaun", "patna kaise pahunchu"
    r"^(?P<dst>.+?)\s+(?:kaise|kese|kaise\s+mai|कैसे)\s+(?:jaun|jau|jaaun|jaye|jayen|jaa(?:un)?|pahunchu|pahuchu|jaenge|jayenge|जाऊं|जाऊँ|पहुंचूं|पहुँचूँ)$",
    # "patna ka rasta dikhao"
    rf"^(?P<dst>.+?)\s+{_RASTA_DEST}(?:\s+{_SHOW})?$",
    # "navigate to patna", "directions to delhi airport", "take me to cp"
    r"^(?:navigate|navigation|directions?|route|way|drive|walk|cycle)\s+to\s+(?P<dst>.+?)$",
    r"^(?:take|get)\s+me\s+to\s+(?P<dst>.+?)$",
    r"^how\s+(?:do\s+i\s+|can\s+i\s+|to\s+)?(?:go|get|reach)\s+to\s+(?P<dst>.+?)$",
    r"^(?:i\s+(?:want|need)\s+to\s+go|i\s+have\s+to\s+go)\s+to\s+(?P<dst>.+?)$",
]

_START_PHRASES = (
    "start navigation", "start the navigation", "begin navigation", "navigation start",
    "navigation start karo", "navigation shuru karo", "navigation chalu karo", "navigation shuru",
    "start navigating", "lets go", "let's go", "chalo chalte hain", "navigate now",
    "नेविगेशन शुरू करो", "नेविगेशन शुरू", "नेविगेशन चालू करो", "नेविगेशन स्टार्ट करो",
)
_OPEN_PHRASES = (
    "open google maps", "open google map", "google maps kholo", "google map kholo",
    "google maps open karo", "google map open karo", "open maps", "open map", "maps kholo",
    "map kholo", "naksha kholo", "open navigation", "show map", "show maps", "map dikhao",
    "गूगल मैप खोलो", "गूगल मैप्स खोलो", "मैप खोलो", "नक्शा खोलो", "मैप दिखाओ",
)
_CLOSE_PHRASES = (
    "close map", "close maps", "close the map", "close google maps", "close navigation",
    "map band karo", "maps band karo", "map hatao", "map band kar do", "naksha band karo",
    "navigation band karo", "stop navigation", "exit map",
    "मैप बंद करो", "नक्शा बंद करो", "नेविगेशन बंद करो",
)


def _match_phrase(t: str, phrases) -> bool:
    return t in phrases or any(t == p or t == p + " please" or t == "please " + p for p in phrases)


def _nearby_category(t: str) -> str | None:
    if not _has_word(t, _NEARBY_WORDS) and not _has_word(t, ("find", "search")):
        return None
    best: tuple[int, str] | None = None
    for key, (_, _, _, syns) in CATEGORIES.items():
        for s in syns:
            if _has_word(t, (s,)) and (best is None or len(s) > best[0]):
                best = (len(s), key)
    return best[1] if best else None


def parse_command(text: str) -> dict | None:
    """Recognise a maps/navigation command. Returns a dict with ``action`` in
    route | nearby | start | open | close, or None when the text isn't one.
    (``where am I`` stays with geo.is_location_question.)"""
    if not text or len(text) > 300:
        return None
    t = _norm(text)
    if not t:
        return None

    if _match_phrase(t, _CLOSE_PHRASES):
        return {"action": "close"}
    if _match_phrase(t, _START_PHRASES):
        return {"action": "start"}
    if _match_phrase(t, _OPEN_PHRASES):
        return {"action": "open", "google": "google" in t or "गूगल" in t}

    cat = _nearby_category(t)
    if cat:
        return {"action": "nearby", "category": cat}

    mode = detect_mode(t) or DEFAULT_MODE
    for pat in _ROUTE_PATTERNS:
        m = re.match(pat, t)
        if m:
            src, dst = clean_place(m.group("src")), clean_place(m.group("dst"))
            if src and dst and src != dst:
                return {"action": "route", "source": _title(src), "destination": _title(dst),
                        "mode": mode}
    for pat in _DEST_PATTERNS:
        m = re.match(pat, t)
        if m:
            dst = clean_place(m.group("dst"))
            if dst and len(dst) >= 2:
                if dst in _HOME_WORDS:
                    return {"action": "route", "source": "", "destination": "", "mode": mode,
                            "home": True}
                return {"action": "route", "source": "", "destination": _title(dst), "mode": mode}
    return None


# --- Google Maps URLs (official Maps URLs API, no key) ----------------------------


def normalize_mode(mode: str | None) -> str:
    m = (mode or "").strip().lower()
    aliases = {"drive": "driving", "car": "driving", "walk": "walking", "foot": "walking",
               "cycle": "bicycling", "cycling": "bicycling", "bike": "bicycling",
               "bicycle": "bicycling", "bus": "transit", "public": "transit", "train": "transit"}
    m = aliases.get(m, m)
    return m if m in MODES else DEFAULT_MODE


def _safe_place(place: str | None) -> str:
    p = re.sub(r"[\x00-\x1f\x7f]", " ", place or "")
    return " ".join(p.split())[:MAX_PLACE_CHARS]


def directions_url(destination: str, origin: str = "", mode: str = DEFAULT_MODE,
                   *, navigate: bool = False) -> str:
    """https://www.google.com/maps/dir/?api=1&origin=...&destination=...&travelmode=...

    An empty origin lets Google use the device's current location. With
    ``navigate`` (and a known origin-less trip on a phone) Google Maps starts
    turn-by-turn guidance where supported."""
    params = {"api": "1"}
    origin, destination = _safe_place(origin), _safe_place(destination)
    if origin:
        params["origin"] = origin
    if destination:
        params["destination"] = destination
    params["travelmode"] = normalize_mode(mode)
    if navigate and destination:
        params["dir_action"] = "navigate"
    return GOOGLE_DIR + "?" + urlencode(params)


def search_url(query: str) -> str:
    """https://www.google.com/maps/search/?api=1&query=..."""
    return GOOGLE_SEARCH + "?" + urlencode({"api": "1", "query": _safe_place(query) or "maps"})


def nearby_url(category: str) -> str:
    """Google Maps search for a nearby category. "near me" makes Google use the
    user's own device location, so the server never needs it."""
    info = CATEGORIES.get(category)
    query = (info[2] if info else _safe_place(category)) + " near me"
    return search_url(query)


def is_valid_maps_url(url: str) -> bool:
    """True only for well-formed Google Maps URLs API links we generate."""
    if not isinstance(url, str) or len(url) > 2048:
        return False
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https" or parts.netloc != "www.google.com" or parts.fragment:
        return False
    if parts.username or parts.password or parts.port:
        return False
    q = parse_qs(parts.query, keep_blank_values=True)
    if q.get("api") != ["1"]:
        return False
    allowed = {"api", "origin", "destination", "travelmode", "dir_action", "query"}
    if any(k not in allowed for k in q) or any(len(v) != 1 for v in q.values()):
        return False
    if any(re.search(r"[\x00-\x1f\x7f]", v[0]) for v in q.values()):
        return False
    if parts.path == "/maps/dir/":
        return ("destination" in q or "origin" in q) and q.get("travelmode", [DEFAULT_MODE])[0] in MODES \
            and q.get("dir_action", ["navigate"])[0] == "navigate" and "query" not in q
    if parts.path == "/maps/search/":
        return "query" in q and set(q) <= {"api", "query"}
    return False


def category_label(category: str, *, hi: bool) -> str:
    info = CATEGORIES.get(category)
    if not info:
        return category
    return info[1] if hi else info[0]


MODE_LABELS = {
    "driving": ("ड्राइविंग", "driving"),
    "walking": ("पैदल", "walking"),
    "bicycling": ("साइकिल", "cycling"),
    "transit": ("पब्लिक ट्रांसपोर्ट", "public transport"),
}


def mode_label(mode: str, *, hi: bool) -> str:
    hi_label, en_label = MODE_LABELS.get(mode, (mode, mode))
    return hi_label if hi else en_label
