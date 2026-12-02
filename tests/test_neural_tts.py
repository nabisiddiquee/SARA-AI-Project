"""Neural TTS voice choice and robustness (edge-tts is faked: no network)."""

from __future__ import annotations

import asyncio
import sys
import types

import pytest

from my_python_project import neural_tts


def test_voices_per_language():
    assert neural_tts.pick_voice("en", "female") == "en-IN-NeerjaNeural"
    assert neural_tts.pick_voice("hi", "female") == "hi-IN-SwaraNeural"
    # ur-PK-UzmaNeural returns no audio when a volume boost is set; the Indian-Urdu voice works.
    assert neural_tts.pick_voice("ur", "female") == "ur-IN-GulNeural"
    assert neural_tts.pick_voice("ur-PK", "male") == "ur-IN-SalmanNeural"


def _fake_edge(monkeypatch, behaviour):
    calls = []

    class Communicate:
        def __init__(self, text, voice, rate="+0%", volume="+0%"):
            calls.append({"voice": voice, "rate": rate, "volume": volume})
            self.volume = volume

        async def stream(self):
            out = behaviour(self.volume)
            if isinstance(out, Exception):
                raise out
            for chunk in out:
                yield {"type": "audio", "data": chunk}

    monkeypatch.setitem(sys.modules, "edge_tts", types.SimpleNamespace(Communicate=Communicate))
    return calls


def test_friend_style_speaks_at_a_natural_pace(monkeypatch):
    monkeypatch.delenv("SARA_TTS_RATE", raising=False)
    calls = _fake_edge(monkeypatch, lambda vol: [b"mp3"])
    asyncio.run(neural_tts.synthesize("Arey hello!", lang="hi", style="friend"))
    asyncio.run(neural_tts.synthesize("Hello sir", lang="en"))
    assert calls[0]["rate"] == "+0%"          # SARA Friend: unhurried
    assert calls[1]["rate"] == "+25%"         # assistant keeps its brisk default


@pytest.mark.parametrize("failure", ["empty", "error"])
def test_voice_that_rejects_volume_boost_is_retried_at_normal_volume(monkeypatch, failure):
    def behaviour(vol):
        if vol == "+0%":
            return [b"audio"]
        return [] if failure == "empty" else RuntimeError("No audio was received")

    calls = _fake_edge(monkeypatch, behaviour)
    audio = asyncio.run(neural_tts.synthesize("آپ کیسے ہیں؟", lang="ur"))
    assert audio == b"audio"
    assert [c["volume"] for c in calls] == ["+50%", "+0%"]
