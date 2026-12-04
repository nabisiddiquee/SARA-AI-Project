"""SARA Friend: low-latency streaming replies, deterministic music routing and the music search.

Gemini, Apple's iTunes Search API, Audius and Edge TTS are all faked: no network, no key, no cost."""

from __future__ import annotations

import json
import random

import pytest
from fastapi.testclient import TestClient

from my_python_project import friend, friend_music, server


class ApiErr(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


class StreamModels:
    def __init__(self, pieces=("Bas badhiya! ", "Tum batao, ", "aaj kya kar rahe ho?"), exc=None, reject_thinking=False):
        self.pieces, self.exc, self.reject_thinking, self.calls = pieces, exc, reject_thinking, []

    def generate_content_stream(self, *, model, contents, config):
        self.calls.append(config)
        if self.reject_thinking and getattr(config, "thinking_config", None) is not None:
            raise ApiErr(400, "INVALID_ARGUMENT thinking_level is not supported")
        if self.exc:
            raise self.exc
        for p in self.pieces:
            yield type("Chunk", (), {"text": p})()

    def generate_content(self, *, model, contents, config):
        self.calls.append(config)
        return type("R", (), {"text": "".join(self.pieces)})()


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    models = StreamModels()
    made = []

    def factory():
        made.append(1)
        return type("C", (), {"models": models, "close": lambda self: None})()

    monkeypatch.setattr(friend, "_client", factory)
    friend._NO_THINKING_CFG.clear()
    models.made = made
    return models


@pytest.fixture
def client(monkeypatch):
    for k in ("SARA_PIN", "SARA_MODE", "SARA_CLOUD"):
        monkeypatch.delenv(k, raising=False)
    return TestClient(server.create_app())


# --- deterministic music routing (no Gemini call) ------------------------------------------

PLAY = [
    ("Koi accha sa gana chalao", "", ""),
    ("Arijit Singh ka gana chalao", "arijit singh", ""),
    ("Romantic songs play karo", "", "romantic"),
    ("Koi relaxing music chalao", "", "relaxing"),
    ("Purane Hindi gane sunao", "", "old"),
    ("Play some instrumental music", "", "instrumental"),
    ("Play a motivational song", "", "motivational"),
    ("Sad songs sunao", "", "sad"),
    ("Jagjit Singh ki ghazal chalao", "jagjit singh", ""),
    ("पुराने गाने सुनाओ", "", "old"),
    ("کوئی اچھا سا گانا چلاؤ", "", ""),
    ("play tum hi ho song", "tum hi ho", ""),
]


@pytest.mark.parametrize("text,query,mood", PLAY)
def test_play_requests_route_to_the_player(text, query, mood):
    a = friend.route_message(text)
    assert a == {"type": "music", "op": "play", "query": query, "mood": mood}


ACTIVE = {"active": True, "playing": True}
CONTROLS = [
    ("Next song chalao", "next"), ("Ye gana accha nahi hai, change karo", "next"), ("agla gaana", "next"),
    ("Volume thoda kam karo", "volume"), ("volume badhao", "volume"), ("Gana band karo", "stop"),
    ("Stop the music", "stop"), ("Pause karo", "pause"), ("Wapas gana chalao", "resume"),
    ("pichla gana chalao", "prev"), ("shuffle on karo", "shuffle"), ("repeat karo", "repeat"),
    ("ye kaunsa gana hai", "info"), ("گانا بند کرو", "stop"), ("गाना रोको", "pause"),
]


@pytest.mark.parametrize("text,op", CONTROLS)
def test_controls_while_music_is_loaded(text, op):
    assert friend.route_message(text, ACTIVE)["op"] == op


def test_volume_steps_and_dislike():
    assert friend.music_intent("Volume thoda kam karo", ACTIVE) == {"type": "music", "op": "volume", "dir": "down", "step": 0.15}
    assert friend.music_intent("Ye gana accha nahi hai, change karo", ACTIVE)["dislike"] is True


@pytest.mark.parametrize("text", ["Pause karo", "volume kam karo", "next", "band karo", "stop"])
def test_bare_controls_without_music_stay_conversation(text):
    assert friend.music_intent(text, {"active": False}) is None


@pytest.mark.parametrize("text", ["Ek ghazal sunao", "Kuch shayari sunao", "mujhe gaane sunna pasand hai",
                                  "Mere liye ek original geet ke bol likho", "Tumhe kaunsa gana pasand hai?",
                                  "Aaj mood off hai", "radio mirchi chalao", "Surah Rahman sunao", "Aur SARA, kya chal raha hai?"])
def test_conversation_is_not_music(text):
    a = friend.route_message(text)
    assert not a or a.get("type") != "music"


def test_accepting_and_declining_saras_music_offer():
    offer = {"active": False, "offer": "relaxing"}
    assert friend.music_intent("Haan, chalao", offer) == {"type": "music", "op": "play", "mood": "relaxing", "query": "",
                                                         "accepted": True}
    assert friend.music_intent("haan chalao na", offer)["op"] == "play"
    assert friend.music_intent("ہاں", offer)["op"] == "play"
    assert friend.music_intent("nahi, rehne do", offer) is None
    assert friend.music_intent("haan", {"offer": ""}) is None          # no offer: "haan" is just conversation


def test_music_offer_detection():
    assert friend.music_offer("Aaj mood off hai", "Kya hua? Agar chaho toh kuch halka sa music sun sakte hain?") == "relaxing"
    assert friend.music_offer("Bahut bore ho raha hoon", "Chalo! Gana sunoge ya koi kahani sunaun?") == "happy"
    assert friend.music_offer("I'm sad", "Oh no, what happened?") == ""                  # no music offered
    assert friend.music_offer("hi", "I love music.") == ""                               # not a question/offer


def test_system_prompt_never_lets_gemini_claim_playback():
    p = friend.SYSTEM_PROMPT
    assert "never say a song \"is playing\"" in p and "ONLY when the user asks" in p
    assert "Bas badhiya! Tum batao, aaj kya kar rahe ho?" in p


# --- streaming Gemini reply on a warm, shared client -------------------------------------

def test_chat_stream_yields_deltas_then_the_full_reply(gemini):
    events = list(friend.chat_stream("Aur SARA, kya chal raha hai?", history=[{"role": "user", "text": "hi"}]))
    assert [k for k, _ in events] == ["delta", "delta", "delta", "done"]
    done = events[-1][1]
    assert done.ok and done.text == "Bas badhiya! Tum batao, aaj kya kar rahe ho?"
    assert "first_token_ms" in done.meta and "gemini_ms" in done.meta


def test_one_shared_client_serves_every_message(gemini):
    for _ in range(3):
        list(friend.chat_stream("hello"))
    friend.chat("hello")
    assert len(gemini.made) == 1                        # no new client / TLS handshake per message


def test_minimal_thinking_requested_and_dropped_if_rejected(gemini, monkeypatch):
    s = friend.Settings.from_env()
    s.model = "gemini-3.5-flash-lite"
    list(friend.chat_stream("hi", settings=s))
    assert gemini.calls[-1].thinking_config.thinking_level is not None
    gemini.reject_thinking = True
    gemini.calls.clear()
    events = list(friend.chat_stream("hi", settings=s))
    assert events[-1][1].ok                              # retried without the setting
    assert gemini.calls[-1].thinking_config is None and s.model in friend._NO_THINKING_CFG


def test_thinking_can_be_left_to_the_model(monkeypatch):
    monkeypatch.setenv("SARA_FRIEND_THINKING", "default")
    assert friend._thinking("gemini-2.5-flash") is None
    monkeypatch.delenv("SARA_FRIEND_THINKING")
    assert friend._thinking("gemini-2.5-flash").thinking_budget == 0


def test_chat_stream_errors_are_friendly(gemini):
    gemini.exc = ApiErr(429, "RESOURCE_EXHAUSTED quota per day")
    events = list(friend.chat_stream("hello"))
    assert events == [("done", events[0][1])] and events[0][1].status == "quota"


def test_chat_stream_without_key(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    (kind, reply), = list(friend.chat_stream("hello"))
    assert kind == "done" and reply.status == "no_key"


def test_stream_endpoint_sends_ndjson_and_a_music_offer(client, gemini):
    gemini.pieces = ("Arey, kya hua? ", "Kuch halka sa music sunoge?")
    r = client.post("/friend/chat/stream", json={"message": "Aaj mood off hai", "lang": "auto"})
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/x-ndjson")
    lines = [json.loads(x) for x in r.text.strip().split("\n")]
    assert [x["t"] for x in lines] == ["meta", "delta", "delta", "done"]
    assert lines[-1]["ok"] and lines[-1]["text"] == "Arey, kya hua? Kuch halka sa music sunoge?"
    assert lines[-1]["music_offer"] == "relaxing"


def test_stream_endpoint_answers_music_commands_without_gemini(client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    monkeypatch.setattr(friend, "_client", lambda: pytest.fail("a music command must not call Gemini"))
    r = client.post("/friend/chat/stream", json={"message": "Arijit Singh ka gana chalao"})
    assert r.json()["status"] == "action" and r.json()["action"]["query"] == "arijit singh"
    r = client.post("/friend/chat/stream", json={"message": "haan chalao", "music": {"offer": "relaxing"}})
    assert r.json()["action"] == {"type": "music", "op": "play", "mood": "relaxing", "query": "", "accepted": True}
    r = client.post("/friend/chat/stream", json={"message": "pause karo", "music": {"active": True}})
    assert r.json()["action"]["op"] == "pause"


def test_warm_endpoint_never_generates(client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    seen = []

    class M:
        def get(self, model):
            seen.append(model)

        def generate_content(self, **k):
            pytest.fail("warm-up must not generate")

    monkeypatch.setattr(friend, "_client", lambda: type("C", (), {"models": M(), "close": lambda self: None})())
    friend._warm_at["t"] = -1e9
    assert friend.warm() is True and seen
    assert client.post("/friend/warm").json() == {"ok": True}


# --- authorized music sources ------------------------------------------------------------

ITUNES = {"results": [
    {"kind": "song", "trackId": 1, "trackName": "Main Hoon Saath Tere", "artistName": "Arijit Singh",
     "collectionName": "Shaadi Mein Zaroor Aana", "artworkUrl100": "https://is1-ssl.mzstatic.com/a/100x100bb.jpg",
     "previewUrl": "https://audio-ssl.itunes.apple.com/p1.m4a", "trackTimeMillis": 260000,
     "trackViewUrl": "https://music.apple.com/in/album/x?i=1"},
    {"kind": "song", "trackId": 2, "trackName": "Main Hoon Saath Tere (Reprise)", "artistName": "Arijit Singh",
     "artworkUrl100": "", "previewUrl": "https://audio-ssl.itunes.apple.com/p2.m4a", "trackViewUrl": ""},
    {"kind": "music-video", "trackId": 3, "trackName": "Video", "previewUrl": "https://x/v.m4v"},
    {"kind": "song", "trackId": 4, "trackName": "No preview", "artistName": "A"},
]}
AUDIUS = {"data": [
    {"id": "Ab1", "title": "Calm Piano", "duration": 200, "is_streamable": True, "user": {"name": "Pianist"},
     "artwork": {"480x480": "https://audius/art.jpg"}, "permalink": "/pianist/calm-piano"},
    {"id": "Ab2", "title": "Locked", "duration": 200, "is_streamable": False, "user": {"name": "X"}},
    {"id": "Ab3", "title": "Ten-hour mix", "duration": 36000, "is_streamable": True, "user": {"name": "Y"}},
]}


@pytest.fixture
def providers(monkeypatch):
    urls = []

    def fake(url):
        urls.append(url)
        if "itunes.apple.com" in url:
            return ITUNES
        if "api.audius.co" in url:
            return AUDIUS
        raise AssertionError(url)

    monkeypatch.setattr(friend_music, "_get_json", fake)
    friend_music._cache.clear()
    return urls


def test_itunes_gives_official_previews_with_links(providers):
    res = friend_music.search("arijit singh")
    assert res["ok"] and [t["title"] for t in res["tracks"]] == ["Main Hoon Saath Tere"]   # deduped, previews only
    t = res["tracks"][0]
    assert t["kind"] == "preview" and t["source"] == "Apple Music" and t["url"].startswith("https://audio-ssl.itunes")
    assert t["artwork"].endswith("/300x300bb.jpg") and t["link"].startswith("https://music.apple.com")
    assert "itunes.apple.com/search" in providers[0] and "key" not in providers[0].lower()


def test_audius_gives_full_streamable_tracks(providers):
    res = friend_music.search(mood="instrumental", rng=random.Random(1))
    assert res["ok"] and res["tracks"][0]["title"] == "Calm Piano"
    t = res["tracks"][0]
    assert t["kind"] == "full" and t["source"] == "Audius"
    assert t["url"] == "https://api.audius.co/v1/tracks/Ab1/stream?app_name=SARA_AI"
    assert all(x["title"] not in ("Locked", "Ten-hour mix") for x in res["tracks"])


def test_default_mood_and_results_are_cached(providers):
    a = friend_music.search()
    assert a["mood"] == friend_music.DEFAULT_MOOD and a["ok"]
    n = len(providers)
    friend_music.search()
    assert len(providers) <= n + 2                      # repeated terms come from the cache


def test_provider_failure_never_raises(monkeypatch):
    friend_music._cache.clear()
    monkeypatch.setattr(friend_music, "_get_json", lambda url: (_ for _ in ()).throw(OSError("down")))
    res = friend_music.search("anything")
    assert res == {"ok": False, "tracks": [], "mood": "", "query": "anything", "error": "unavailable"}


def test_music_search_endpoint(client, providers):
    r = client.get("/friend/music/search", params={"q": "arijit singh"})
    assert r.status_code == 200 and r.json()["tracks"][0]["kind"] == "preview"


# --- streaming TTS ----------------------------------------------------------------------

def test_tts_stream_starts_with_the_first_chunk_and_fails_cleanly(client, monkeypatch):
    from my_python_project import neural_tts

    async def ok(text, **k):
        yield b"ID3" + b"a" * 300
        yield b"b" * 300

    monkeypatch.setattr(neural_tts, "synthesize_stream", ok)
    r = client.get("/tts", params={"text": "Bas badhiya!", "lang": "hi", "style": "friend", "stream": 1})
    assert r.status_code == 200 and r.headers["content-type"] == "audio/mpeg" and len(r.content) == 603

    async def bad(text, **k):
        raise RuntimeError("no audio")
        yield b""  # pragma: no cover

    monkeypatch.setattr(neural_tts, "synthesize_stream", bad)
    r = client.get("/tts", params={"text": "Something new", "lang": "en", "stream": 1})
    assert r.status_code == 503                          # the browser falls back to its own voice
