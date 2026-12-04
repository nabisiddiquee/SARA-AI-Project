# ruff: noqa: F811
"""Real-browser regression tests (Playwright, Chromium + WebKit) for the audio
session (one owner of the mic and speaker at a time), the camera taking the
foreground from SARA Friend, Gemini error messages and background polling.

    SARA_E2E=1 pytest tests/e2e/test_audio_session_e2e.py -q

Simulated, not physical: speech recognition / synthesis are stubs the test drives,
the camera is a canvas stream, neural TTS (/tts) is held or failed on purpose.
"""

from __future__ import annotations

import json
import os

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_friend_camera_e2e import _friend_page, _live_video, _open_friend, _send  # noqa: E402
from test_mobile_maps_e2e import auth_state, base_url, browser, pw  # noqa: E402,F401

ASSISTANT_REPLY = "Assistant reply number one"

# Count concurrent recognitions and every media play() call.
PROBE = """
(() => {
  const R = window.SpeechRecognition.prototype, start = R.start, end = R._end;
  window.__active = 0; window.__maxActive = 0; window.__played = [];
  R.start = function () { if (this.__on) return start.call(this); this.__on = true; window.__active++;
    window.__maxActive = Math.max(window.__maxActive, window.__active); start.call(this);
    setTimeout(() => { if (this.__on && this.onstart) this.onstart(); }, 0); };   // like a real browser
  R._end = function () { if (this.__on) { this.__on = false; window.__active--; } return end.call(this); };
  HTMLMediaElement.prototype.play = function () { window.__played.push(String(this.src).slice(0, 30)); return Promise.resolve(); };
})();
"""


def _page(browser, base_url, auth_state, w=1440, h=900, **kw):
    page = _friend_page(browser, base_url, auth_state, w, h, mobile=w < 768, init=PROBE, **kw)
    page.context.route("**/run?*", lambda r: r.fulfill(
        body=json.dumps({"ok": True, "message": ASSISTANT_REPLY}), content_type="application/json"))
    # Let SARA's own welcome greeting finish, then keep utterances "speaking" until the test ends them.
    page.wait_for_function("!window.__utter")
    page.evaluate("window.__autoFinish = false; window.__spoken = []; window.__events = []; window.__cancels = 0")
    return page


def _assistant_command(page, text="hello sara"):
    sel = next(s for s in ("#cmdInput", "#mCmd", "#mChatInput") if page.locator(s).is_visible())
    page.fill(sel, text)
    page.press(sel, "Enter")


def _spoken_texts(page):
    return page.evaluate("window.__spoken.map(s => s.text)")


def test_opening_friend_stops_assistant_speech_and_mic(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state)
    page.evaluate("localStorage.setItem('autoMic', 'on')")
    _assistant_command(page)
    page.wait_for_function(f"window.__utter && window.__utter.text.includes('{ASSISTANT_REPLY}')")   # assistant speaking
    page.click("#friendBtn")
    page.wait_for_selector("#friendWin:not([hidden])")
    r = page.evaluate("""({ utter: !!window.__utter, cancels: window.__cancels, mode: saraAudio.mode,
                           ownsA: saraAudio.owns('assistant'), listening: !!window.__listening,
                           autoMic: localStorage.getItem('autoMic'), status: document.getElementById('status').textContent })""")
    page.context.close()
    assert r["utter"] is False and r["cancels"] >= 1, r          # current + queued assistant speech cancelled
    assert r["mode"] == "FRIEND_MODE" and r["ownsA"] is False, r
    assert r["listening"] is False, r                             # assistant mic not left running
    assert r["autoMic"] == "on", r                                # user's setting kept


def test_pending_assistant_speech_never_plays_after_friend_opens(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state)
    held = []
    page.context.route("**/tts?*", lambda r: held.append(r))      # neural TTS still loading
    _assistant_command(page)
    page.wait_for_function("document.querySelectorAll('#mMsgs .m-msg, #aiResponse').length >= 0")
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "assistant never asked for speech"
    _open_friend(page)
    # The delayed audio now arrives (and a second, failed one would fall back to browser speech).
    held[0].fulfill(status=200, body=b"\x00" * 64, content_type="audio/mpeg")
    page.wait_for_timeout(700)
    r = page.evaluate("({ played: window.__played, spoken: window.__spoken.map(s => s.text), mode: saraAudio.mode })")
    page.context.close()
    assert r["played"] == [] and not any(ASSISTANT_REPLY in t for t in r["spoken"]), r
    assert r["mode"] == "FRIEND_MODE"


def test_pending_assistant_fallback_speech_is_dropped_too(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state)
    held = []
    page.context.route("**/tts?*", lambda r: held.append(r))
    _assistant_command(page)
    for _ in range(50):
        if held:
            break
        page.wait_for_timeout(100)
    _open_friend(page)
    held[0].fulfill(status=503, body="")                         # neural TTS fails -> browser-voice fallback
    page.wait_for_timeout(500)
    spoken = _spoken_texts(page)
    page.context.close()
    assert not any(ASSISTANT_REPLY in t for t in spoken), spoken


def test_friend_mic_never_hears_assistant_and_friend_speaks(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state)
    _assistant_command(page)
    page.wait_for_function("!!window.__utter")                   # assistant is talking...
    _open_friend(page)
    page.evaluate("window.__autoFinish = true")
    page.click("#frMic")
    page.wait_for_function("window.__listening")
    at_listen = page.evaluate("window.__utter ? window.__utter.text : null")   # nothing playing while Friend listens
    page.evaluate("window.__rec.say('Koi joke sunao')")
    page.wait_for_function("window.__spoken.length >= 1")
    r = page.evaluate("({ ev: window.__events, spoken: window.__spoken.map(s => s.text), max: window.__maxActive })")
    page.context.close()
    assert at_listen is None
    assert "OVERLAP" not in r["ev"], r
    assert any("doctor" in t for t in r["spoken"]) and not any(ASSISTANT_REPLY in t for t in r["spoken"]), r
    assert r["max"] <= 1, r                                       # one recognition session at a time


def test_closing_friend_restores_settings_and_dashboard_voice(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state)
    page.evaluate("localStorage.setItem('autoMic', 'on'); localStorage.setItem('voiceOut', 'on')")
    _assistant_command(page, "first command")
    page.wait_for_function("!!window.__utter")
    _open_friend(page)
    page.click("#friendWin .tw-x")
    page.wait_for_selector("#friendWin", state="hidden")
    page.wait_for_timeout(600)
    after_close = page.evaluate("({ mode: saraAudio.mode, spoken: window.__spoken.length, autoMic: localStorage.getItem('autoMic'),"
                                " sw: document.getElementById('autoMicToggle').getAttribute('aria-checked') })")
    page.evaluate("window.__autoFinish = true")
    _assistant_command(page, "second command")
    page.wait_for_function(f"window.__spoken.some(s => s.text.includes('{ASSISTANT_REPLY}'))")
    page.wait_for_function("window.__listening", timeout=5000)    # Auto Mic listens again after the answer
    page.context.close()
    assert after_close == {"mode": "ASSISTANT_MODE", "spoken": 0, "autoMic": "on", "sw": "true"}, after_close   # nothing replayed


def test_rapid_switching_keeps_one_owner(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state)
    page.evaluate("window.__autoFinish = true")
    for _ in range(6):
        page.click("#friendBtn")
        page.click("#frMic")
        page.click("#friendBtn")                                  # 💖 toggle closes Friend too
        page.click("#voiceBtn")                                   # assistant mic
        page.click("#voiceBtn")
    page.wait_for_timeout(400)
    r = page.evaluate("({ max: window.__maxActive, active: window.__active, mode: saraAudio.mode, ev: window.__events,"
                      " fstate: window.friendBox.state })")
    page.context.close()
    assert r["max"] <= 1 and r["active"] <= 1, r
    assert r["mode"] == "ASSISTANT_MODE" and r["fstate"] == "idle" and "OVERLAP" not in r["ev"], r


def test_assistant_mic_button_refused_while_friend_owns_audio(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state)
    _open_friend(page)
    page.evaluate("document.getElementById('voiceBtn').click()")
    r = page.evaluate("({ listening: !!window.__listening, status: document.getElementById('status').textContent })")
    page.context.close()
    assert r["listening"] is False and "Friend" in r["status"], r


@pytest.mark.parametrize("w,h", [(1440, 900), (390, 844)])
def test_camera_command_parks_friend_and_restores_it(browser, base_url, auth_state, w, h):
    page = _page(browser, base_url, auth_state, w, h)
    page.evaluate("window.__autoFinish = true")
    _open_friend(page)
    _send(page, "Ek joke sunao")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg').length >= 2")
    # Production bug: every press inside Friend raises its z-index (toolWin's pointerdown
    # handler), so after ~20 presses it sat above the camera's fixed z-index 1080.
    page.evaluate("() => { for (let i = 0; i < 30; i++) friendWin.dispatchEvent(new PointerEvent('pointerdown', { bubbles: true })); }")
    raised = page.evaluate("+friendWin.style.zIndex")
    before = page.evaluate("document.querySelectorAll('#frMsgs .fr-msg').length")
    _send(page, "Camera open karo")
    _live_video(page)
    page.wait_for_function("document.getElementById('cwCaption').textContent.length > 0 || window.__spoken.some(s => /camera/i.test(s.text))")
    r = page.evaluate("""(() => { const v = cwStage.getBoundingClientRect(), ws = camWs.getBoundingClientRect();
        const pts = [[.5, .5], [.1, .1], [.9, .9], [.1, .9], [.9, .1]].map(([x, y]) => {
          const el = document.elementFromPoint(v.x + v.width * x, v.y + v.height * y); return el && (el.id || el.className); });
        return { pts, ws: [ws.width, ws.height], vw: innerWidth, vh: innerHeight, friendHidden: friendWin.hidden,
                 parked: friendWin.dataset.parked || '', mode: saraAudio.mode, chip: !cwFriend.hidden,
                 mic: cwMic.textContent.trim() }; })()""")
    # Compact Friend voice control on the camera screen.
    page.click("#cwMic")
    page.wait_for_function("window.__listening && cwFriend.dataset.state === 'listening'")
    page.evaluate("window.__rec.say('Ek joke sunao')")
    page.wait_for_function("document.getElementById('cwCaption').textContent.includes('doctor')")
    page.evaluate("document.getElementById('voiceBtn').click()")    # assistant stays muted in camera mode
    still = page.evaluate("({ mode: saraAudio.mode, listening: !!window.__listening })")
    page.click("#cwClose")
    page.wait_for_selector("#camWs", state="hidden")
    page.wait_for_timeout(100)
    back = page.evaluate("({ hidden: friendWin.hidden, parked: friendWin.dataset.parked || '', mode: saraAudio.mode,"
                         " msgs: document.querySelectorAll('#frMsgs .fr-msg').length, live: window.__liveTracks(),"
                         " atEnd: frMsgs.scrollHeight - frMsgs.scrollTop - frMsgs.clientHeight < 4 })")
    page.context.close()
    assert all(p in ("cwVideo", "cwCaption", "cwStage") for p in r["pts"]), r      # nothing covers the preview
    assert r["pts"][0] == "cwVideo", r
    assert r["friendHidden"] and r["parked"] == "camera" and r["mode"] == "FRIEND_CAMERA_MODE" and r["chip"], r
    assert r["mic"] == "SARA", r
    assert raised > 1080, raised                                   # the bug's precondition really happened
    if w < 768:
        assert r["ws"] == [w, h], r                                # full screen on phones
    else:
        assert r["ws"][0] >= w - 1 and r["ws"][1] >= h - 1, r     # desktop: the available screen area
    assert still == {"mode": "FRIEND_CAMERA_MODE", "listening": False}, still
    assert back["hidden"] is False and back["parked"] == "" and back["mode"] == "FRIEND_MODE", back
    assert back["msgs"] >= before + 2 and back["live"] == 0, back  # conversation kept, camera released
    assert back["atEnd"], back                                     # newest message in view


def test_home_from_friend_camera_returns_voice_to_assistant(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 390, 844)
    page.evaluate("window.__autoFinish = true")
    _open_friend(page)
    _send(page, "Camera open karo")
    _live_video(page)
    page.click("#cwMic")
    page.wait_for_function("window.__listening")
    page.evaluate("window.__rec.say('home screen kholo')")
    page.wait_for_selector("#camWs", state="hidden")
    page.wait_for_function("saraAudio.mode === 'ASSISTANT_MODE'")
    r = page.evaluate("({ friend: friendWin.hidden, parked: friendWin.dataset.parked || '', screen: document.documentElement.dataset.mscreen,"
                      " live: window.__liveTracks(), listening: !!window.__listening })")
    page.context.close()
    assert r == {"friend": True, "parked": "", "screen": "home", "live": 0, "listening": False}, r


def test_camera_permission_denied_in_friend_mode(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 390, 844)
    page.evaluate("""() => { navigator.mediaDevices.getUserMedia = async () => { throw new DOMException('denied', 'NotAllowedError'); }; }""")
    page.evaluate("window.__autoFinish = true")
    _open_friend(page)
    _send(page, "Camera open karo")
    page.wait_for_selector("#cwError:not([hidden])")
    page.wait_for_function("window.__spoken.some(s => /nahi khul|didn't open/i.test(s.text))")
    mid = page.evaluate("({ mode: saraAudio.mode, title: cwErrTitle.textContent })")
    page.click("#cwClose")
    r = page.evaluate("({ friend: !friendWin.hidden, mode: saraAudio.mode })")
    page.context.close()
    assert mid == {"mode": "FRIEND_CAMERA_MODE", "title": "Camera permission denied"}, mid
    assert r == {"friend": True, "mode": "FRIEND_MODE"}, r


def test_logout_from_friend_camera_releases_everything(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 1440, 900)
    page.evaluate("window.__autoFinish = true")
    _open_friend(page)
    _send(page, "Camera open karo")
    _live_video(page)
    page.click("#cwMic")
    page.wait_for_function("window.__listening")
    page.evaluate("""() => { document.addEventListener('click', e => e.preventDefault());   // stay on the page to inspect
                             document.querySelector('a[href="/logout"]').click(); }""")
    page.wait_for_timeout(300)
    r = page.evaluate("({ mode: saraAudio.mode, live: window.__liveTracks(), listening: !!window.__listening,"
                      " cam: camWs.hidden, friend: friendWin.hidden, parked: friendWin.dataset.parked || '' })")
    page.context.close()
    assert r == {"mode": "IDLE", "live": 0, "listening": False, "cam": True, "friend": True, "parked": ""}, r


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_friend_camera_chip_in_both_themes(browser, base_url, auth_state, theme):
    page = _page(browser, base_url, auth_state, 390, 844, theme=theme)
    _open_friend(page)
    _send(page, "Camera open karo")
    _live_video(page)
    r = page.evaluate("""(() => { const c = getComputedStyle(cwFriend), b = cwFriend.getBoundingClientRect();
        return { color: c.color, bg: getComputedStyle(document.querySelector('.cw-head')).backgroundColor,
                 h: b.height, right: b.right, vw: innerWidth, theme: document.documentElement.dataset.theme || 'dark' }; })()""")
    page.context.close()
    assert r["h"] >= 36 and r["right"] <= r["vw"], r
    assert r["color"] != r["bg"], r


def test_gemini_errors_show_specific_messages(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 390, 844)
    msg = "Gemini rejected the server's API key. The admin needs to check GEMINI_API_KEY."
    for path in ("**/friend/chat", "**/friend/chat/stream"):
        page.context.route(path, lambda r: r.fulfill(status=502, content_type="application/json",
                                                     body=json.dumps({"ok": False, "status": "auth", "text": msg})))
    _open_friend(page)
    _send(page, "hello")
    page.wait_for_selector("#frMsgs .fr-msg.sara.err")
    shown = page.locator("#frMsgs .fr-msg.sara.err").last.text_content()
    page.context.close()
    assert "API key" in shown and "Abhi AI se jud nahi" not in shown


FETCH_PROBE = """
(() => {
  const f = window.fetch; window.__req = {}; window.__inflight = {}; window.__maxInflight = {};
  window.fetch = function (u, o) {
    const k = String(u).split('?')[0]; window.__req[k] = (window.__req[k] || 0) + 1;
    window.__inflight[k] = (window.__inflight[k] || 0) + 1;
    window.__maxInflight[k] = Math.max(window.__maxInflight[k] || 0, window.__inflight[k]);
    const slow = k === '/events' ? new Promise(r => setTimeout(r, 2500)) : Promise.resolve();   // a slow server
    return slow.then(() => f.call(this, u, o)).finally(() => { window.__inflight[k]--; });
  };
  window.__hidden = false;
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => window.__hidden });
})();
"""


def test_polling_never_overlaps_and_pauses_when_hidden(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, 1440, 900, mobile=False, init=FETCH_PROBE)
    page.wait_for_timeout(6000)
    visible = page.evaluate("({ max: window.__maxInflight, req: { ...window.__req } })")
    page.evaluate("window.__hidden = true; document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_timeout(2600)                                   # let in-flight requests finish
    base = page.evaluate("({ ...window.__req })")
    page.wait_for_timeout(5000)
    hidden = page.evaluate("({ ...window.__req })")
    page.evaluate("window.__hidden = false; document.dispatchEvent(new Event('visibilitychange'))")
    page.wait_for_function("(window.__req['/events'] || 0) > " + str(hidden.get("/events", 0)), timeout=4000)
    page.context.close()
    assert visible["max"].get("/events", 0) == 1, visible           # never two /events requests at once
    assert visible["req"].get("/events", 0) <= 4, visible           # 1 per second at most, waits for the slow reply
    for k in ("/events", "/logs/backend", "/health"):
        assert hidden.get(k, 0) == base.get(k, 0), (k, base, hidden)   # nothing while the tab is hidden


# The Bluetooth status chip polls every 15 s; run that timer 50x faster to watch it.
FAST_BT = """
(() => { const si = window.setInterval; window.setInterval = (fn, ms, ...a) => si(fn, ms === 15000 ? 300 : ms, ...a); })();
"""


def test_cloud_page_stops_polling_bluetooth(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, 1440, 900, mobile=False, init=FAST_BT)
    seen = []
    page.on("request", lambda r: seen.append(r.url) if "/bluetooth/state" in r.url else None)
    page.wait_for_timeout(3000)                                   # ~10 ticks of the sped-up timer
    chip = page.locator("#giBtText").text_content()
    page.context.close()
    assert len(seen) <= 1, seen                                    # desktop-only feature: asked once, then stopped
    assert chip == "Not available"
