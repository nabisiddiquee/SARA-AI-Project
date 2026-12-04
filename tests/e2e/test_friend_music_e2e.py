"""SARA Friend music in a real browser: deterministic voice commands (routed by the real server, no
Gemini), real <audio> playback verified by the element itself, the now-playing card, ducking under
SARA's voice, pausing for the microphone, and the mood offer -> "haan" flow.

Stubbed: the microphone, Gemini's conversational replies (streamed NDJSON), the music search results
(local WAV "tracks" instead of Apple / Audius URLs) and /tts (a WAV)."""

from __future__ import annotations

import json
import os

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_friend_voice_real_e2e import MIC, _only_chromium, _send  # noqa: E402
from test_friend_camera_e2e import cam_stub  # noqa: E402
from test_mobile_maps_e2e import _page, auth_state, base_url, browser, pw  # noqa: E402,F401
from test_real_audio_e2e import _wav  # noqa: E402

SHOTS = os.environ.get("SARA_E2E_SHOTS", "")
TRACKS = [
    {"id": f"it:{i}", "title": t, "artist": a, "album": "Test", "artwork": "", "url": f"https://music.test/{i}.wav",
     "duration": 30, "full_duration": 240, "kind": "preview", "source": "Apple Music", "link": f"https://music.apple.com/x?i={i}"}
    for i, (t, a) in enumerate([("Main Hoon Saath Tere", "Arijit Singh"), ("Tum Hi Ho", "Arijit Singh"),
                                ("Channa Mereya", "Arijit Singh, Pritam")], 1)
]
CONVO = {
    "kaise ho": ("Main badhiya hoon! ", "Tum sunao, aaj kya plan hai?", None),
    "mood off": ("Arey, kya hua? ", "Agar chaho toh kuch halka sa music sun sakte hain?", "relaxing"),
}
MUSIC_EL = "window.__frMusicEl"
MUSIC_PLAYING = f"{MUSIC_EL} && !{MUSIC_EL}.paused && {MUSIC_EL}.currentTime > 0"


def _ndjson(parts, offer):
    lines = [json.dumps({"t": "delta", "text": p}) for p in parts]
    done = {"t": "done", "ok": True, "status": "ok", "text": "".join(parts)}
    if offer:
        done["music_offer"] = offer
    return "\n".join(lines + [json.dumps(done)]) + "\n"


def _music_page(browser, base_url, auth_state, w=1440, h=900):
    page = _page(browser, base_url, auth_state, w, h, init_js=cam_stub() + MIC)
    page._bodies, page._search, page._tts = [], [], []

    def chat(route):
        body = json.loads(route.request.post_data or "{}")
        page._bodies.append(body)
        msg = body.get("message", "").lower()
        for k, (a, b, offer) in CONVO.items():
            if k in msg:
                return route.fulfill(body=_ndjson([a, b], offer), content_type="application/x-ndjson")
        route.continue_()                     # music commands: the real server's deterministic router

    page.context.route("**/friend/chat/stream", chat)

    def search(route):
        page._search.append(route.request.url)
        route.fulfill(body=json.dumps({"ok": True, "tracks": TRACKS, "mood": "", "query": "", "error": ""}),
                      content_type="application/json")

    page.context.route("**/friend/music/search*", search)
    song = _wav(seconds=12)
    page.context.route("https://music.test/**", lambda r: r.fulfill(body=song, content_type="audio/wav"))
    voice = _wav(seconds=2)
    page.context.route("**/tts?*", lambda r: (page._tts.append(r.request.url), r.fulfill(body=voice, content_type="audio/wav")))
    return page


def _open(page):
    page.click("#friendBtn") if page.locator("#friendBtn").is_visible() else page.evaluate("friendBox.open()")
    page.wait_for_selector("#friendWin:not([hidden])")
    page.click("#frOrb")                        # a tap: unlocks audio like a real user would
    page.evaluate("friendBox.stop()")


def _idle(page):
    page.wait_for_function("friendBox.state === 'idle'", timeout=20000)


def _last_sara(page):
    return page.evaluate("[...document.querySelectorAll('#frMsgs .fr-msg.sara')].pop().textContent")


@pytest.mark.parametrize("w,h", [(1440, 900), (390, 844)])
def test_music_voice_commands_card_and_audio_coordination(browser, base_url, auth_state, w, h):
    _only_chromium(browser)
    page = _music_page(browser, base_url, auth_state, w, h)
    _open(page)
    ios = page.evaluate("/iPhone|iPad/.test(navigator.userAgent)")
    _send(page, "Arijit Singh ka gana chalao")
    page.wait_for_function("window.__frMusicDiag.started >= 1", timeout=15000)      # the element reported "playing"
    page.wait_for_function("friendBox.state === 'speaking'", timeout=15000)
    duck = page.evaluate(f"({{ vol: {MUSIC_EL}.volume, paused: {MUSIC_EL}.paused, started: window.__frMusicDiag.started }})")
    _idle(page)
    first = {"reply": _last_sara(page), "card": page.is_visible("#frMusic"), "title": page.text_content("#frMuTitle"),
             "src": page.text_content("#frMuSrc"), "vol": page.evaluate(f"{MUSIC_EL}.volume")}
    if SHOTS:
        page.screenshot(path=os.path.join(SHOTS, f"friend-music-{w}x{h}.png"))
        page.click("#frMuMore")
        page.screenshot(path=os.path.join(SHOTS, f"friend-music-queue-{w}x{h}.png"))
        page.click("#frMuMore")

    page.wait_for_function(MUSIC_PLAYING, timeout=5000)          # back after SARA finished
    _send(page, "Volume thoda kam karo")
    _idle(page)
    vol = page.evaluate("friendBox.music.volume")
    _send(page, "Ye gana accha nahi hai, change karo")
    page.wait_for_function("document.getElementById('frMuTitle').textContent === 'Tum Hi Ho'", timeout=15000)
    _idle(page)
    _send(page, "Pause karo")
    _idle(page)
    paused = page.evaluate(f"{MUSIC_EL}.paused && friendBox.music.userPaused")
    _send(page, "kaise ho")                    # conversation: a user's pause is never undone
    _idle(page)
    still_paused = page.evaluate(f"{MUSIC_EL}.paused")
    _send(page, "Wapas gana chalao")
    page.wait_for_function(MUSIC_PLAYING, timeout=15000)
    _idle(page)
    # Talking over the music: the mic pauses it, the reply plays, then the music continues.
    page.click("#frMic")
    page.wait_for_function("window.__listening === true")
    held = page.evaluate(f"{MUSIC_EL}.paused")
    page.evaluate("window.__rec.say('kaise ho')")
    _idle(page)
    page.wait_for_function(MUSIC_PLAYING, timeout=5000)
    _send(page, "Gana band karo")
    _idle(page)
    end = {"card": page.is_visible("#frMusic"), "paused": page.evaluate(f"{MUSIC_EL}.paused"), "reply": _last_sara(page)}
    page.context.close()

    assert "q=Arijit+Singh" in page._search[0] or "q=arijit+singh" in page._search[0].lower()
    if ios:                                    # iOS ignores element volume: the music pauses under SARA's voice
        assert duck["started"] >= 1 and duck["paused"], duck
    else:                                      # elsewhere it keeps playing, ducked under her voice
        assert duck["started"] >= 1 and not duck["paused"] and duck["vol"] < 0.3, duck
    assert "Main Hoon Saath Tere" in first["reply"] and "preview" in first["reply"].lower(), first
    assert first["card"] and first["title"] == "Main Hoon Saath Tere" and "preview" in first["src"], first
    assert first["vol"] > 0.7, first                                                         # restored after speaking
    assert abs(vol - (0.8 if ios else 0.65)) < 0.01, vol                     # iPhone: phone buttons control volume
    assert paused and still_paused and held
    assert not end["card"] and end["paused"] and "band" in end["reply"].lower(), end


def test_mood_offer_then_yes_plays_relaxing_music(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _music_page(browser, base_url, auth_state)
    _open(page)
    _send(page, "Aaj mood off hai")
    _idle(page)
    no_music = page.evaluate(f"!{MUSIC_EL}.src || {MUSIC_EL}.paused")
    _send(page, "Haan, chalao")
    page.wait_for_function(MUSIC_PLAYING, timeout=15000)
    _idle(page)
    reply = _last_sara(page)
    sent = page._bodies[-1]
    tts = list(page._tts)
    page.context.close()
    assert no_music                                                    # offering never auto-plays
    assert sent["music"]["offer"] == "relaxing" and "mood=relaxing" in page._search[-1]
    assert reply.startswith("Accha, chalo sunte hain."), reply
    # Sentence-level voice: the reply "Arey, kya hua? Agar chaho..." was spoken as its own clips,
    # the first one streamed.
    assert any("stream=1" in u for u in tts), tts


def test_unknown_artist_is_reported_honestly(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _music_page(browser, base_url, auth_state)
    page.context.route("**/friend/music/search*", lambda r: r.fulfill(
        body=json.dumps({"ok": False, "tracks": [], "error": "no_results"}), content_type="application/json"))
    _open(page)
    _send(page, "xyzzy qwerty ka gana chalao")
    _idle(page)
    reply = _last_sara(page)
    card = page.is_visible("#frMusic")
    page.context.close()
    assert "nahi mila" in reply and not card, reply
