# ruff: noqa: F811
"""SARA Friend voice-first screen: modes, live transcript, window controls, layout.

Uses the browser's real speech engine and <audio> (see test_friend_voice_real_e2e.py);
the mic, Gemini and /tts bytes are simulated.

    SARA_E2E=1 pytest tests/e2e/test_friend_ui_e2e.py -q
"""

from __future__ import annotations

import os

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_friend_voice_real_e2e import DEAD_SYNTH, PLAYING, _open_friend, _send, _voice_page  # noqa: E402
from test_mobile_maps_e2e import auth_state, base_url, browser, pw  # noqa: E402,F401

LONG = "Ek chhota sa safar shuru hua. Raste mein pahad the, nadiyan thi, aur bahut saare naye dost mile. Aakhir mein sab ghar laut aaye."


def _chromium(browser):
    if browser.engine_name != "chromium":
        pytest.skip("Friend UI checks run in Chrome")


def _mobile_open(page):
    if page.locator("#mNavFriend").is_visible():
        page.click("#mNavFriend")
    else:
        page.click("#friendBtn")
    page.wait_for_selector("#friendWin:not([hidden])")


def test_opens_voice_first_with_transcript_collapsed(browser, base_url, auth_state):
    _chromium(browser)
    page = _voice_page(browser, base_url, auth_state)
    page.context.route("**/friend/config", lambda r: r.fulfill(body='{"enabled": true, "model": "m", "daily_limit": 5}', content_type="application/json"))
    _open_friend(page)
    page.wait_for_function("frOnlineText.textContent !== 'Online' || true")
    page.wait_for_timeout(300)
    first = page.evaluate("""({ mode: friendWin.dataset.mode, orb: frOrb.getBoundingClientRect().width,
                                msgs: getComputedStyle(frMsgs).display, state: frState.textContent,
                                online: frOnlineText.textContent, mic: frMic.getBoundingClientRect().width })""")
    _send(page, "hi")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg').length === 2")
    page.click("#frHist")
    opened = page.evaluate("""({ msgs: getComputedStyle(frMsgs).display, exp: frHist.getAttribute('aria-expanded'),
                                 bubbles: document.querySelectorAll('#frMsgs .fr-msg').length })""")
    page.context.close()
    assert first["mode"] == "voice" and first["msgs"] == "none", first          # voice mode, history collapsed
    assert first["orb"] >= 150 and first["mic"] >= 72, first                   # large orb and central mic
    assert first["state"] == "Ready" and first["online"] == "Online", first
    assert opened == {"msgs": "flex", "exp": "true", "bubbles": 2}, opened


def test_voice_plays_before_text_is_revealed_progressively(browser, base_url, auth_state):
    _chromium(browser)
    page = _voice_page(browser, base_url, auth_state, init=DEAD_SYNTH, reply=LONG)   # 4 s neural voice
    _open_friend(page)
    _send(page, "ek kahani sunao")
    page.wait_for_function("document.querySelector('#frMsgs .fr-msg.sara')")
    before = page.evaluate("""({ wait: document.querySelector('#frMsgs .fr-msg.sara').classList.contains('fr-wait'),
                                 cap: frCaption.hidden ? '' : frCapText.textContent })""")
    page.wait_for_function(f"window.__audios.some({PLAYING}) && frCapText.textContent.length > 0", timeout=15000)
    page.wait_for_timeout(900)
    mid = page.evaluate("""({ n: frCapText.textContent.length, wait: document.querySelector('#frMsgs .fr-msg.sara').classList.contains('fr-wait') })""")
    page.wait_for_function("friendBox.state === 'idle'", timeout=15000)
    end = page.evaluate("frCapText.textContent")
    page.context.close()
    assert before["wait"] is True and before["cap"] in ("", "ek kahani sunao"), before   # nothing of the reply before the voice
    assert 0 < mid["n"] < len(LONG) and mid["wait"] is False, mid                         # revealed while speaking
    assert end == LONG


def test_text_mode_stops_voice_at_once_and_keeps_history(browser, base_url, auth_state):
    _chromium(browser)
    page = _voice_page(browser, base_url, auth_state, init=DEAD_SYNTH, reply=LONG)
    _open_friend(page)
    _send(page, "kahani")
    page.wait_for_function(f"window.__audios.some({PLAYING})", timeout=15000)
    page.click("#frModeBtn")
    page.click("#frModeMenu [data-mode=text]")
    page.wait_for_timeout(150)
    r = page.evaluate(f"""({{ playing: window.__audios.filter({PLAYING}).length, state: friendBox.state, mode: friendWin.dataset.mode,
                            bubbles: document.querySelectorAll('#frMsgs .fr-msg').length, msgs: getComputedStyle(frMsgs).display,
                            dock: getComputedStyle(document.querySelector('.fr-ctrls')).display, label: frModeLabel.textContent }})""")
    spoke = page.evaluate("window.__frSpoke || 0")
    _send(page, "aur batao")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg').length === 4")
    page.wait_for_timeout(1500)
    later = page.evaluate(f"({{ spoke: window.__frSpoke || 0, playing: window.__audios.filter({PLAYING}).length }})")
    page.context.close()
    assert r == {"playing": 0, "state": "idle", "mode": "text", "bubbles": 2, "msgs": "flex", "dock": "none", "label": "Text"}, r
    assert later == {"spoke": spoke, "playing": 0}, later          # text mode replies are not spoken


def test_muted_state_and_mode_menu_keyboard(browser, base_url, auth_state):
    _chromium(browser)
    page = _voice_page(browser, base_url, auth_state)
    _open_friend(page)
    page.click("#frSpkMute")
    muted = page.evaluate("[frState.textContent, frOrb.dataset.muted]")
    page.click("#frModeBtn")
    page.wait_for_selector("#frModeMenu:not([hidden])")
    page.keyboard.press("Escape")                                   # closes the menu, not Friend
    r = page.evaluate("({ menu: frModeMenu.hidden, open: !friendWin.hidden })")
    page.context.set_offline(True)
    page.evaluate("window.dispatchEvent(new Event('offline'))")
    off = page.evaluate("frOnlineText.textContent")
    page.context.set_offline(False)
    page.context.close()
    assert muted == ["Muted", "1"], muted
    assert r == {"menu": True, "open": True}, r
    assert off == "Offline"


def test_minimize_keeps_friend_audio_and_maximize_fills_screen(browser, base_url, auth_state):
    _chromium(browser)
    page = _voice_page(browser, base_url, auth_state)
    _open_friend(page)
    page.click("#frMax")
    box = page.locator("#friendWin").bounding_box()
    page.click("#frMax")
    page.click("#frMin")
    mini = page.evaluate("""({ mode: saraAudio.mode, bar: !frMiniBar.hidden, h: friendWin.getBoundingClientRect().height,
                              stage: getComputedStyle(document.querySelector('.fr-body')).display })""")
    page.click("#frMiniBar")
    back = page.evaluate("({ min: friendWin.classList.contains('fr-minimized'), mode: saraAudio.mode })")
    page.click("#friendWin [data-close]")
    page.wait_for_selector("#friendWin", state="hidden")
    closed = page.evaluate("({ mode: saraAudio.mode, max: friendWin.classList.contains('fr-max') })")
    page.context.close()
    assert box["width"] >= 1440 - 30 and box["height"] >= 900 - 30, box
    assert mini["mode"] == "FRIEND_MODE" and mini["bar"] and mini["h"] < 90 and mini["stage"] == "none", mini
    assert back == {"min": False, "mode": "FRIEND_MODE"}, back
    assert closed == {"mode": "ASSISTANT_MODE", "max": False}, closed


def test_camera_button_parks_friend_and_restores(browser, base_url, auth_state):
    _chromium(browser)
    page = _voice_page(browser, base_url, auth_state, reply="Camera ready")
    _open_friend(page)
    page.click("#frCam")
    page.wait_for_selector("#camWs:not([hidden])", timeout=15000)
    page.wait_for_function("saraAudio.mode === 'FRIEND_CAMERA_MODE'")
    hidden = page.evaluate("friendWin.hidden")
    page.click("#cwClose")
    page.wait_for_selector("#friendWin:not([hidden])")
    r = page.evaluate("({ mode: saraAudio.mode, live: window.__liveTracks(), fmode: friendWin.dataset.mode })")
    page.context.close()
    assert hidden is True
    assert r == {"mode": "FRIEND_MODE", "live": 0, "fmode": "voice"}, r


@pytest.mark.parametrize("size", [(320, 640), (390, 844), (430, 932)])
def test_mobile_fullscreen_touch_controls_no_overflow(browser, base_url, auth_state, size):
    _chromium(browser)
    w, h = size
    page = _voice_page(browser, base_url, auth_state, w=w, h=h)
    _mobile_open(page)
    r = page.evaluate("""() => {
      const W = innerWidth, H = innerHeight, win = friendWin.getBoundingClientRect();
      const ids = ['frBack', 'frModeBtn', 'frLang', 'frSetBtn', 'frHands', 'frMicMute', 'frMic', 'frSpkMute', 'frCam', 'frSend'];
      const boxes = ids.map(id => [id, document.getElementById(id).getBoundingClientRect()]);
      const bad = boxes.filter(([, b]) => b.left < 0 || b.right > W + 0.5 || b.bottom > H + 0.5 || b.width < 40 || b.height < 40).map(([id]) => id);
      const dock = ['frHands', 'frMicMute', 'frMic', 'frSpkMute', 'frCam'].map(id => document.getElementById(id).getBoundingClientRect());
      const overlap = dock.some((b, i) => i && b.left < dock[i - 1].right - 0.5);
      return { full: Math.round(win.width) === W && Math.round(win.height) === H, scroll: document.documentElement.scrollWidth <= W,
               bad, overlap, winBtns: getComputedStyle(document.querySelector('.fr-winbtns')).display };
    }""")
    page.context.close()
    assert r == {"full": True, "scroll": True, "bad": [], "overlap": False, "winBtns": "none"}, r
