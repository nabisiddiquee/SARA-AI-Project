"""Neural text-to-speech via Microsoft Edge's online voices (``edge-tts``).

This gives Sara a far more natural voice than the local ``pyttsx3``/browser
voices, for free and without an API key. It needs an internet connection.

Voices are chosen by language (English/Hindi) and the gender Sara should speak
in. The web UI passes the *opposite* of the user's gender so a male user hears a
female voice and vice-versa (see ``server.py``). Install with::

    python -m pip install -e ".[neural]"
"""

from __future__ import annotations

# Edge neural voices for each (language, gender) pair. India-accented English
# and native Hindi voices keep Sara's bilingual replies natural.
_VOICES = {
    ("en", "female"): "en-IN-NeerjaNeural",
    ("en", "male"): "en-IN-PrabhatNeural",
    ("hi", "female"): "hi-IN-SwaraNeural",
    ("hi", "male"): "hi-IN-MadhurNeural",
    # Arabic (e.g. "Bismillah" before a Quran recitation).
    ("ar", "female"): "ar-SA-ZariyahNeural",
    ("ar", "male"): "ar-SA-HamedNeural",
    # Urdu script (SARA Friend). ur-PK-UzmaNeural returns no audio when a volume boost is set,
    # so the Indian-Urdu voices are used: they work with every setting.
    ("ur", "female"): "ur-IN-GulNeural",
    ("ur", "male"): "ur-IN-SalmanNeural",
}

_DEFAULT = _VOICES[("en", "female")]

# SARA Friend's selectable neural voices (all free Edge voices, all feminine): voice -> (family, label).
# A chosen voice is used only for its own language family, so a Hindi sentence never goes to an
# English reader (and vice versa).
FRIEND_VOICES = {
    "hi-IN-SwaraNeural": ("hi", "Swara (Hindi)"),
    "en-IN-NeerjaNeural": ("en", "Neerja (English)"),
    "en-IN-NeerjaExpressiveNeural": ("en", "Neerja Expressive (English)"),
    "ur-IN-GulNeural": ("ur", "Gul (Urdu)"),
    "ur-PK-UzmaNeural": ("ur", "Uzma (Urdu, Pakistan)"),
}
# Friend speaking speed: Natural is Edge's own pace (the voices sound rushed when sped up).
FRIEND_SPEEDS = {"slow": "-12%", "natural": "+0%", "fast": "+12%"}


def speech_settings() -> tuple[str, str]:
    """Speaking rate and volume for edge-tts, e.g. ("+25%", "+50%").

    Defaults: 1.25x speed and louder than Edge's quiet default. Override in
    .env with SARA_TTS_RATE (e.g. +10%, +50%) and SARA_TTS_VOLUME (-50%..+100%).
    """
    import os
    import re

    def pct(name: str, default: str) -> str:
        v = os.environ.get(name, default).strip().replace(" ", "")
        return v if re.fullmatch(r"[+-]\d{1,3}%", v) else default

    return pct("SARA_TTS_RATE", "+25%"), pct("SARA_TTS_VOLUME", "+50%")


def pick_voice(lang: str, gender: str) -> str:
    """Return the Edge voice name for a language ('en'/'hi'/'ar'/'ur') and gender."""
    low = str(lang).lower()
    lang = ("hi" if low.startswith("hi") else "ar" if low.startswith("ar")
            else "ur" if low.startswith("ur") else "en")
    gender = "male" if str(gender).lower() == "male" else "female"
    return _VOICES.get((lang, gender), _DEFAULT)


async def synthesize(text: str, *, lang: str = "en", gender: str = "female", style: str = "", voice: str = "", speed: str = "") -> bytes:
    """Render ``text`` to MP3 audio bytes with an Edge neural voice.

    Raises ``RuntimeError`` if ``edge-tts`` is not installed; other exceptions
    (e.g. no network) propagate so the caller can fall back to browser TTS.
    """
    try:
        import edge_tts  # type: ignore
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(
            "Neural TTS not installed. Enable it with: "
            'python -m pip install -e ".[neural]"'
        ) from e

    voice = voice if voice in FRIEND_VOICES or voice in _VOICES.values() else pick_voice(lang, gender)
    rate, volume = speech_settings()
    if str(lang).lower().startswith("ar"):
        rate = "-10%"          # Arabic (Bismillah / duas): calm and clear, not rushed
    elif style == "friend":
        rate = FRIEND_SPEEDS.get(speed, "+0%")           # SARA Friend: an unhurried, conversational pace
    async def render(vol: str) -> bytes:
        chunks: list[bytes] = []
        async for chunk in edge_tts.Communicate(text, voice, rate=rate, volume=vol).stream():
            if chunk["type"] == "audio":
                chunks.append(chunk["data"])
        return b"".join(chunks)

    try:
        audio = await render(volume)
    except Exception:  # noqa: BLE001  (some voices reject a volume boost: try once at normal volume)
        if volume == "+0%":
            raise
        audio = b""
    if not audio and volume != "+0%":
        audio = await render("+0%")
    return audio


async def synthesize_stream(text: str, *, lang: str = "en", gender: str = "female", style: str = "", voice: str = "", speed: str = ""):
    """Like ``synthesize`` but yields MP3 chunks as Edge produces them, so playback can begin
    after the first chunk (~0.8 s) instead of after the whole clip. Falls back to normal volume
    if the boosted render fails before any audio arrives."""
    import edge_tts  # type: ignore

    voice = voice if voice in FRIEND_VOICES or voice in _VOICES.values() else pick_voice(lang, gender)
    rate, volume = speech_settings()
    if str(lang).lower().startswith("ar"):
        rate = "-10%"
    elif style == "friend":
        rate = FRIEND_SPEEDS.get(speed, "+0%")
    for vol in ((volume, "+0%") if volume != "+0%" else ("+0%",)):
        got = False
        try:
            async for chunk in edge_tts.Communicate(text, voice, rate=rate, volume=vol).stream():
                if chunk["type"] == "audio" and chunk["data"]:
                    got = True
                    yield chunk["data"]
        except Exception:  # noqa: BLE001
            if got:
                raise
        if got:
            return
    raise RuntimeError("no audio")
