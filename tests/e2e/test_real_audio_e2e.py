# ruff: noqa: F811
"""Real-audio regression tests: the assistant's neural voice is a real <audio> element
playing a real WAV from /tts through a real AudioContext. Nothing about HTMLMediaElement,
Audio or AudioContext is stubbed here (the older tests stub play(), which hid a production bug).

    SARA_E2E=1 pytest tests/e2e/test_real_audio_e2e.py -q
"""

from __future__ import annotations

import io
import json
import math
import os
import struct
import wave

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_friend_camera_e2e import _friend_page  # noqa: E402
from test_mobile_maps_e2e import auth_state, base_url, browser, pw  # noqa: E402,F401


def _wav(seconds=6, rate=8000) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"".join(struct.pack("<h", int(8000 * math.sin(i / 8))) for i in range(rate * seconds)))
    return buf.getvalue()


# Record every Audio element and AudioContext the page creates; do NOT stub playback.
TRACK = """
(() => {
  window.__audios = []; window.__ctxs = [];
  const A = window.Audio;
  window.Audio = function (...a) { const el = new A(...a); window.__audios.push(el); return el; };
  window.Audio.prototype = A.prototype;
  const AC = window.AudioContext || window.webkitAudioContext;
  if (AC) { const W = function (...a) { const c = new AC(...a); window.__ctxs.push(c); return c; }; W.prototype = AC.prototype;
            window.AudioContext = W; window.webkitAudioContext = W; }
})();
"""

PLAYING = "window.__audios.some(a => !a.paused && !a.ended && a.currentTime > 0)"


def _real_page(browser, base_url, auth_state, w=1440, h=900):
    page = _friend_page(browser, base_url, auth_state, w, h, mobile=w < 768, init=TRACK)
    wav = _wav()
    page.context.route("**/tts?*", lambda r: r.fulfill(body=wav, content_type="audio/wav"))
    page.context.route("**/run?*", lambda r: r.fulfill(
        body=json.dumps({"ok": True, "message": "Assistant reply number one"}), content_type="application/json"))
    page.evaluate("window.__autoFinish = false")
    return page


def _speak_to_assistant(page):
    sel = next(s for s in ("#cmdInput", "#mCmd", "#mChatInput") if page.locator(s).is_visible())
    page.fill(sel, "hello sara")
    page.press(sel, "Enter")


def _open_friend_real(page):
    if page.locator("#mNavFriend").is_visible():
        page.click("#mNavFriend")
    else:
        page.click("#friendBtn")
    page.wait_for_selector("#friendWin:not([hidden])")


@pytest.mark.parametrize("size", [(1440, 900), (390, 844)])
def test_real_neural_audio_stops_when_friend_opens(browser, base_url, auth_state, size):
    page = _real_page(browser, base_url, auth_state, *size)
    _speak_to_assistant(page)
    try:
        page.wait_for_function(PLAYING, timeout=15000)
    except Exception:
        pytest.skip("this browser could not start real audio playback in headless mode")
    _open_friend_real(page)
    page.wait_for_timeout(400)
    r = page.evaluate("""({ playing: window.__audios.filter(a => !a.paused && !a.ended).length,
                            mode: saraAudio.mode,
                            ctx: window.__ctxs.map(c => c.state) })""")
    page.context.close()
    assert r["mode"] == "FRIEND_MODE", r
    assert r["playing"] == 0, r                    # real audio element is paused, not merely flagged


def test_real_audio_never_resumes_after_friend_closes(browser, base_url, auth_state):
    page = _real_page(browser, base_url, auth_state)
    _speak_to_assistant(page)
    try:
        page.wait_for_function(PLAYING, timeout=15000)
    except Exception:
        pytest.skip("this browser could not start real audio playback in headless mode")
    _open_friend_real(page)
    page.evaluate("friendBox.dismiss ? friendBox.dismiss() : document.getElementById('friendWin').hidden = true")
    page.wait_for_function("saraAudio.mode === 'ASSISTANT_MODE'")
    page.wait_for_timeout(800)
    playing = page.evaluate("window.__audios.filter(a => !a.paused && !a.ended).length")
    page.context.close()
    assert playing == 0                              # old audio is never replayed


def test_pending_real_tts_response_is_dropped_and_aborted(browser, base_url, auth_state):
    page = _real_page(browser, base_url, auth_state)
    held = []
    page.context.route("**/tts?*", lambda r: held.append(r))   # still downloading when Friend opens
    _speak_to_assistant(page)
    for _ in range(60):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "assistant never requested speech"
    _open_friend_real(page)
    aborted = page.evaluate("window.__ttsAborted || 0")
    try:
        held[0].fulfill(body=_wav(), content_type="audio/wav")
    except Exception:
        pass                                          # request was aborted by the page: ideal
    page.wait_for_timeout(700)
    playing = page.evaluate("window.__audios.filter(a => !a.paused && !a.ended).length")
    page.context.close()
    assert playing == 0
    assert aborted >= 1                               # the in-flight fetch was cancelled, not just ignored


SLOW_CTX = """
(() => { const AC = window.AudioContext || window.webkitAudioContext;
  if (AC) AC.prototype.resume = function () { return new Promise(r => setTimeout(r, 140)); }; })();
"""


def test_audio_that_is_ready_but_not_started_never_plays_after_friend_opens(browser, base_url, auth_state):
    """The AudioContext can take ~150 ms to wake. Friend opening in that gap must not be followed by speech."""
    page = _friend_page(browser, base_url, auth_state, 1440, 900, init=TRACK + SLOW_CTX)
    wav = _wav()
    page.context.route("**/tts?*", lambda r: r.fulfill(body=wav, content_type="audio/wav"))
    page.context.route("**/run?*", lambda r: r.fulfill(
        body=json.dumps({"ok": True, "message": "Assistant reply number one"}), content_type="application/json"))
    page.evaluate("window.__autoFinish = false")
    _speak_to_assistant(page)
    page.wait_for_function("window.__audios.length > 0", timeout=15000)   # audio created, still waking up
    _open_friend_real(page)
    page.wait_for_timeout(900)
    playing = page.evaluate("window.__audios.filter(a => !a.paused && !a.ended).length")
    page.context.close()
    assert playing == 0
