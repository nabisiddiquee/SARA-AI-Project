"""SARA Friend music: authorized, keyless sources only.

* **Apple iTunes Search API** (``itunes.apple.com/search``): official catalogue metadata, album artwork
  and Apple's own 30-second preview clips, with a link to the full song on Apple Music. Used for
  film / artist / mood requests (Arijit Singh, old Hindi songs, romantic, sad, motivational).
* **Audius open API** (``api.audius.co``): full-length tracks that the artists themselves upload and
  make streamable. Used for relaxing / instrumental / lo-fi / meditation music.

No API key, no paid service, no scraping and no DRM workaround: the browser plays the provider's own
public stream URL. Results say honestly whether a track is a ``preview`` or a ``full`` track, and the
UI only claims playback once the audio element reports that sound is really playing.
"""

from __future__ import annotations

import json
import random
import re
import threading
import time
import urllib.parse
import urllib.request

APP_NAME = "SARA_AI"
TIMEOUT_S = 6.0
_CACHE_TTL_S = 30 * 60
_CACHE_MAX = 200
_cache: dict[tuple, tuple[float, list[dict]]] = {}
_lock = threading.Lock()

MOODS = ("romantic", "relaxing", "old", "motivational", "sad", "instrumental", "happy", "devotional")

# Search terms per mood: iTunes (previews of the real songs) and/or Audius (full artist uploads).
_MOOD_SOURCES: dict[str, dict[str, tuple[str, ...]]] = {
    "romantic": {"itunes": ("arijit singh romantic", "atif aslam", "pritam romantic", "shreya ghoshal romantic")},
    "old": {"itunes": ("kishore kumar", "lata mangeshkar", "mohammed rafi", "mukesh", "asha bhosle")},
    "sad": {"itunes": ("jagjit singh", "arijit singh sad", "sad hindi songs")},
    "motivational": {"itunes": ("chak de india", "zinda bhaag milkha bhaag", "lakshya shankar ehsaan loy",
                                "kar har maidaan fateh")},
    "happy": {"itunes": ("badshah", "bollywood party", "pritam dance")},
    "devotional": {"itunes": ("nusrat fateh ali khan", "a r rahman sufi", "kun faya kun")},
    "relaxing": {"audius": ("relaxing piano", "calm ambient", "lofi chill"),
                 "itunes": ("prateek kuhad", "lofi hindi")},
    "instrumental": {"audius": ("piano instrumental", "indian flute", "sitar instrumental", "guitar instrumental")},
}
DEFAULT_MOOD = "romantic"


def _get_json(url: str) -> dict:
    req = urllib.request.Request(url, headers={"User-Agent": "SARA-AI/1.0 (music search)",
                                               "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=TIMEOUT_S) as r:  # noqa: S310  (fixed https hosts)
        return json.loads(r.read().decode("utf-8", "replace"))


def _hi_res(art: str) -> str:
    # iTunes artwork URLs end in "100x100bb.jpg"; the same path serves larger sizes.
    return re.sub(r"/\d+x\d+bb\.", "/300x300bb.", art or "")


def itunes(term: str, limit: int = 20, country: str = "IN") -> list[dict]:
    q = urllib.parse.urlencode({"term": term, "media": "music", "entity": "song", "limit": max(1, min(limit, 50)),
                                "country": country})
    data = _get_json("https://itunes.apple.com/search?" + q)
    out = []
    for r in data.get("results") or []:
        url = r.get("previewUrl") or ""
        if r.get("kind") != "song" or not url.startswith("https://"):
            continue
        out.append({
            "id": "it:" + str(r.get("trackId")), "title": r.get("trackName") or "", "artist": r.get("artistName") or "",
            "album": r.get("collectionName") or "", "artwork": _hi_res(r.get("artworkUrl100") or ""),
            "url": url, "duration": 30, "full_duration": round((r.get("trackTimeMillis") or 0) / 1000),
            "kind": "preview", "source": "Apple Music", "link": r.get("trackViewUrl") or "",
        })
    return out


def audius(term: str, limit: int = 20) -> list[dict]:
    q = urllib.parse.urlencode({"query": term, "app_name": APP_NAME})
    data = _get_json("https://api.audius.co/v1/tracks/search?" + q)
    out = []
    for t in data.get("data") or []:
        dur = t.get("duration") or 0
        if not t.get("is_streamable") or t.get("is_delete") or not (90 <= dur <= 1500) or not t.get("id"):
            continue
        art = t.get("artwork") or {}
        out.append({
            "id": "au:" + str(t["id"]), "title": t.get("title") or "", "artist": (t.get("user") or {}).get("name") or "",
            "album": "", "artwork": art.get("480x480") or art.get("150x150") or "",
            "url": f"https://api.audius.co/v1/tracks/{urllib.parse.quote(str(t['id']))}/stream?app_name={APP_NAME}",
            "duration": dur, "full_duration": dur, "kind": "full", "source": "Audius",
            "link": "https://audius.co" + (t.get("permalink") or ""),
        })
        if len(out) >= limit:
            break
    return out


def _cached(key: tuple, fn) -> list[dict]:
    now = time.monotonic()
    with _lock:
        hit = _cache.get(key)
        if hit and now - hit[0] < _CACHE_TTL_S:
            return hit[1]
    tracks = fn()
    with _lock:
        if len(_cache) >= _CACHE_MAX:
            _cache.clear()
        _cache[key] = (now, tracks)
    return tracks


def _dedupe(tracks: list[dict]) -> list[dict]:
    seen, out = set(), []
    for t in tracks:
        k = (re.sub(r"\W+", "", t["title"].lower().split("(")[0]), t["artist"].lower()[:20])
        if t["title"] and k not in seen:
            seen.add(k)
            out.append(t)
    return out


def search(query: str = "", mood: str = "", limit: int = 15, *, rng: random.Random | None = None) -> dict:
    """Playable tracks for a free-text query (artist / song) or a mood.

    Returns {"ok": bool, "tracks": [...], "mood": str, "query": str, "error": str}. Never raises.
    """
    rng = rng or random.Random()
    query = " ".join(str(query or "").split())[:80]
    mood = mood if mood in _MOOD_SOURCES else ""
    if not query and not mood:
        mood = DEFAULT_MOOD
    tracks: list[dict] = []
    errors = []
    try:
        if query:
            tracks = _cached(("it", query.lower()), lambda: itunes(query, 25))
            if not tracks:                      # nothing on Apple: an artist's own upload, if any
                tracks = _cached(("au", query.lower()), lambda: audius(query, 15))
        else:
            src = _MOOD_SOURCES[mood]
            for term in rng.sample(src.get("audius", ()), k=min(2, len(src.get("audius", ())))):
                try:
                    tracks += _cached(("au", term), lambda term=term: audius(term, 10))
                except Exception as e:  # noqa: BLE001
                    errors.append(type(e).__name__)
            if len(tracks) < 6:
                for term in rng.sample(src.get("itunes", ()), k=min(2, len(src.get("itunes", ())))):
                    try:
                        tracks += _cached(("it", term), lambda term=term: itunes(term, 15))
                    except Exception as e:  # noqa: BLE001
                        errors.append(type(e).__name__)
            rng.shuffle(tracks)
    except Exception as e:  # noqa: BLE001  (network / provider down)
        errors.append(type(e).__name__)
    tracks = _dedupe(tracks)[:max(1, min(limit, 30))]
    return {"ok": bool(tracks), "tracks": tracks, "mood": mood, "query": query,
            "error": "" if tracks else ("unavailable" if errors else "no_results")}
