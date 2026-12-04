# Fixtures are imported from the maps module and requested by argument name, which
# ruff reports as F811 (redefinition); that is how shared pytest fixtures work.
# ruff: noqa: F811
"""Real-browser tests (Playwright, Chromium + WebKit) for SARA Friend and the
Smart Camera workspace.

    SARA_E2E=1 pytest tests/e2e -q

Everything external is simulated: the camera is a canvas MediaStream behind a
getUserMedia stub (two fake devices), speech recognition and speech synthesis are
stubs the test drives, and Gemini replies are canned /friend/chat responses.
Actions (camera, radio, Quran, maps, notebook) go through the real server.
"""

from __future__ import annotations

import json
import os

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_mobile_maps_e2e import (  # noqa: E402,F401
    _page,
    auth_state,
    base_url,
    browser,
    pw,
)


def cam_stub(fail=""):
    """getUserMedia -> a live canvas stream (or a DOMException named `fail`)."""
    return """
window.__gum = []; window.__tracks = [];
Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: {
  async getUserMedia(c) {
    window.__gum.push(JSON.stringify(c));
    if ('%FAIL%') throw new DOMException('simulated', '%FAIL%');
    const cv = document.createElement('canvas'); cv.width = 640; cv.height = 480;
    const g = cv.getContext('2d'); let n = 0;
    const back = JSON.stringify(c).includes('environment') || JSON.stringify(c).includes('cam-back');
    const draw = () => { g.fillStyle = back ? '#1d4ed8' : '#15803d'; g.fillRect(0, 0, 640, 480);
      g.fillStyle = '#fff'; g.font = '40px sans-serif'; g.fillText((back ? 'BACK ' : 'FRONT ') + (n++), 40, 80); };
    draw(); const iv = setInterval(draw, 100);
    const s = cv.captureStream(15);
    s.getVideoTracks().forEach(t => { window.__tracks.push(t); t.addEventListener('ended', () => clearInterval(iv)); });
    return s;
  },
  async enumerateDevices() { return [{ kind: 'videoinput', deviceId: 'cam-front', label: 'Front Camera' },
                                      { kind: 'videoinput', deviceId: 'cam-back', label: 'Back Camera' }]; },
  addEventListener() {}, removeEventListener() {} } });
window.__liveTracks = () => window.__tracks.filter(t => t.readyState === 'live').length;
""".replace("%FAIL%", fail)


SPEECH = """
window.__events = [];
class FakeRec {
  constructor() { window.__rec = this; }
  start() { window.__events.push('listen'); window.__listening = true; }
  stop() { this._end(); } abort() { this._end(); }
  _end() { if (!window.__listening) return; window.__listening = false; window.__events.push('listen-end'); this.onend && this.onend(); }
  say(text) { this.onresult && this.onresult({ resultIndex: 0, results: [Object.assign([{ transcript: text }], { isFinal: true })] }); this._end(); }
  fail(error) { this.onerror && this.onerror({ error }); this._end(); }
}
window.SpeechRecognition = FakeRec; window.webkitSpeechRecognition = FakeRec;
window.SpeechSynthesisUtterance = class { constructor(text) { this.text = text; this.voice = null; this.lang = ''; this.rate = 1; } };
window.__spoken = []; window.__cancels = 0;
const VOICES = %VOICES%;
Object.defineProperty(window, 'speechSynthesis', { configurable: true, value: {
  speak(u) { if (!u.text) return;   // Friend's silent tap-to-unlock utterance (phones), not speech
             window.__events.push('speak'); window.__spoken.push({ text: u.text, lang: u.voice ? u.voice.lang : '', rate: u.rate });
             window.__utter = u; if (window.__listening) window.__events.push('OVERLAP');
             setTimeout(() => { if (window.__utter === u && u.onstart) u.onstart({}); }, 0);   // real engines fire "start"
             if (window.__autoFinish !== false) setTimeout(() => { if (window.__utter === u) { window.__utter = null; u.onend && u.onend(); } }, 150); },
  cancel() { window.__cancels++; const u = window.__utter; window.__utter = null; if (u && u.onend) u.onend(); },
  getVoices() { return VOICES; }, addEventListener() {}, speaking: false } });
window.__finish = () => { const u = window.__utter; window.__utter = null; if (u && u.onend) u.onend(); };
"""
VOICES_ALL = json.dumps([{"name": "Hindi", "lang": "hi-IN", "voiceURI": "hi"}, {"name": "English India", "lang": "en-IN", "voiceURI": "en"},
                         {"name": "Urdu", "lang": "ur-PK", "voiceURI": "ur"}])
VOICES_NO_UR = json.dumps([{"name": "Hindi", "lang": "hi-IN", "voiceURI": "hi"}, {"name": "English India", "lang": "en-IN", "voiceURI": "en"}])

REPLIES = {
    "urdu": "یہ ایک چھوٹی سی کہانی ہے، ایک دن ایک بچے نے ستارہ دیکھا۔",
    "hindi": "यह रही एक छोटी सी कहानी: एक दिन एक बच्चे ने तारा देखा।",
    "joke": "Ek aadmi doctor ke paas gaya... **haha!**",
}


def _friend_page(browser, base_url, auth_state, w=390, h=844, *, mobile=None, init="", replies=None, status=200,
                 config=None, voices=VOICES_ALL, theme=None):
    js = cam_stub() + SPEECH.replace("%VOICES%", voices) + init
    if theme:
        js += f"localStorage.setItem('theme', '{theme}');"
    page = _page(browser, base_url, auth_state, w, h, mobile=mobile, init_js=js)
    page._bodies = []

    def chat(route):
        body = json.loads(route.request.post_data or "{}")
        page._bodies.append(body)
        msg = body.get("message", "").lower()
        if replies is False:                                   # use the real server
            return route.continue_()
        text = next((v for k, v in (replies or REPLIES).items() if k in msg), "Hey! I'm SARA, your AI friend. How's your day?")
        payload = {"ok": status == 200, "status": "ok" if status == 200 else "quota", "text": text if status == 200 else
                   "Today's free AI quota is used up. Let's talk again tomorrow, or try a bit later."}
        route.fulfill(status=status, body=json.dumps(payload), content_type="application/json")

    page.context.route("**/friend/chat", chat)
    page.context.route("**/friend/chat/stream", chat)
    if config is not None:
        page.context.route("**/friend/config", lambda r: r.fulfill(body=json.dumps(config), content_type="application/json"))
    return page


def _open_friend(page):
    if page.locator("#mNavFriend").is_visible():
        page.click("#mNavFriend")
    elif page.locator("#friendBtn").is_visible():
        page.click("#friendBtn")
    else:
        page.evaluate("window.friendBox.open()")
    page.wait_for_selector("#friendWin:not([hidden])")
    # Friend opens voice-first with the transcript collapsed; these tests read the chat, so expand it.
    _opt(page, "#frHist")
    # SARA's own welcome greeting may have spoken on page load: measure Friend only.
    page.evaluate("window.__events = []; window.__spoken = []; window.__cancels = 0")


def _send(page, text):
    if page.locator("#frInput").is_visible():
        page.fill("#frInput", text)
        page.press("#frInput", "Enter")
    else:                                       # Voice mode has no text field: same send path as speech
        page.evaluate("t => void friendBox.send(t)", text)


def _opt(page, sel):
    """Controls that live in the Friend options menu (⋯): open it first when needed."""
    if not page.locator(sel).is_visible():
        page.click("#frMoreBtn")
    page.click(sel)


def _last_sara(page):
    page.wait_for_selector("#frMsgs .fr-msg.sara:not(.typing)")
    return page.locator("#frMsgs .fr-msg.sara:not(.typing) .fr-bubble").last


# --- Friend: layout & conversation --------------------------------------------------


def test_friend_full_screen_on_phone_and_back_restores_tab(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state)
    page.click("#mNavChat")
    _open_friend(page)
    box = page.locator("#friendWin").bounding_box()
    tab = page.evaluate("document.querySelector('.m-tab[aria-current=page]').id")
    tabs = page.eval_on_selector_all(".m-tab", "els => els.map(e => e.getBoundingClientRect().width)")
    page.click("#frBack")
    page.wait_for_selector("#friendWin", state="hidden")
    after = page.evaluate("[document.documentElement.dataset.mscreen, document.querySelector('.m-tab[aria-current=page]').id]")
    page.context.close()
    assert box["x"] <= 1 and box["y"] <= 1 and box["width"] >= 389 and box["height"] >= 843, box
    assert tab == "mNavFriend" and len(tabs) == 5 and min(tabs) >= 70, tabs     # 5 tabs, each >= 44px wide
    assert after == ["chat", "mNavChat"]


def test_friend_window_on_desktop_keeps_dashboard(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, 1440, 900, mobile=False)
    _open_friend(page)
    r = page.evaluate("""({ win: friendWin.getBoundingClientRect().width, dash: getComputedStyle(document.querySelector('.dashboard')).display,
      header: !!document.querySelector('#headerPanel .header-actions #friendBtn') })""")
    page.context.close()
    assert r["win"] >= 700 and r["dash"] != "none" and r["header"], r


def test_conversation_in_english_hindi_and_urdu(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state)
    _open_friend(page)
    _send(page, "Hello SARA, how are you?")
    en = _last_sara(page).evaluate("b => [b.textContent, b.dir, b.lang]")
    _send(page, "Hindi mein ek kahani sunao")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg.sara:not(.typing)').length === 2")
    hi = _last_sara(page).evaluate("b => [b.textContent, b.lang]")
    _send(page, "Urdu mein ek kahani sunao")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg.sara:not(.typing)').length === 3")
    ur = _last_sara(page).evaluate("b => [b.dir, b.lang, getComputedStyle(b).direction, getComputedStyle(b).textAlign]")
    bodies = page._bodies
    page.context.close()
    assert "AI friend" in en[0] and en[2] == "en"
    assert "कहानी" in hi[0] and hi[1] == "hi"
    assert ur[0] == "rtl" and ur[1] == "ur" and ur[2] == "rtl" and ur[3] in ("right", "start"), ur
    assert [b["lang"] for b in bodies] == ["auto"] * 3
    assert len(bodies[2]["history"]) == 4 and bodies[2]["history"][0] == {"role": "user", "text": "Hello SARA, how are you?"}


def test_language_choice_quick_options_and_markdown(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state)
    _open_friend(page)
    page.click("#frMoreBtn")
    page.select_option("#frLang", "ur")
    page.keyboard.press("Escape")
    page.click("#frQuick [data-say=joke]")
    b = _last_sara(page)
    strong = b.evaluate("b => !!b.querySelector('strong')")
    page.click("#frMoreBtn")
    page.select_option("#frLang", "en")
    page.keyboard.press("Escape")
    page.click("#frQuick [data-say=story]")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg.sara:not(.typing)').length === 2")
    bodies = page._bodies
    page.context.close()
    assert bodies[0]["lang"] == "ur" and "joke" in bodies[0]["message"] and strong
    assert bodies[1]["lang"] == "en" and bodies[1]["message"] == "Tell me a short, fun story"


def test_quota_exhausted_and_not_configured(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, status=429)
    _open_friend(page)
    _send(page, "Kuch shayari sunao")
    q = _last_sara(page).evaluate("b => [b.textContent, b.closest('.fr-msg').classList.contains('err')]")
    page.context.close()
    page = _friend_page(browser, base_url, auth_state, replies=False)      # real server, no GEMINI_API_KEY
    _open_friend(page)
    _send(page, "Kuch shayari sunao")
    n = _last_sara(page).text_content()
    sub = page.locator("#frSub").text_content()
    page.context.close()
    assert "quota" in q[0] and q[1]
    assert "GEMINI_API_KEY" in n and "setup needed" in sub


# --- Friend: tools & travel ---------------------------------------------------------


def test_tools_run_through_existing_handlers(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, 1440, 900, mobile=False, replies=False)
    _open_friend(page)
    _send(page, "Radio chalao")
    page.wait_for_selector("#radioWin:not([hidden])")
    _send(page, "Mujhe Quran ki tilawat sunao")
    page.wait_for_selector("#quranWin:not([hidden])")
    _send(page, "Ek note save kar do")
    page.wait_for_selector("#frConfirm:not([hidden])")
    page.click("#frNo")
    note_closed = page.locator("#noteWin").is_hidden()
    _send(page, "Ek note save kar do")
    page.wait_for_selector("#frConfirm:not([hidden])")
    page.click("#frYes")
    page.wait_for_selector("#noteWin:not([hidden])")
    page.context.close()
    assert note_closed


def test_travel_route_uses_maps_and_osrm(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, replies=False)
    _open_friend(page)
    _send(page, "Noida se Patna jana hai")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=20000)
    r = page.evaluate("({ from: mpFrom.value, to: mpTo.value, win: !mapsWin.hidden })")
    page.context.close()
    assert r == {"from": "Noida", "to": "Patna", "win": True}, r


def test_casual_travel_chat_offers_maps(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, replies={"ghoomne": "Chalo! Pahadon ya beach, kya pasand hai?"})

    def chat(route):
        route.fulfill(body=json.dumps({"ok": True, "status": "ok", "text": "Chalo! Pahadon ya beach, kya pasand hai?",
                                       "suggest": [{"type": "open", "app": "maps", "label": "Open Maps"}]}),
                      content_type="application/json")

    page.context.route("**/friend/chat", chat)
    page.context.route("**/friend/chat/stream", chat)
    _open_friend(page)
    _send(page, "Chalo kahin ghoomne chalte hain")
    page.wait_for_selector("#frMsgs .fr-actions button")
    page.click("#frMsgs .fr-actions button")
    page.wait_for_selector("#mapsWin:not([hidden])")
    page.context.close()


# --- Friend: voice ------------------------------------------------------------------


def test_voice_turn_listen_think_speak_and_hands_free(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state)
    _open_friend(page)
    _opt(page, "#frHands")                                              # hands-free on: starts listening
    page.wait_for_function("frOrb.dataset.state === 'listening' && window.__listening")
    paused = page.evaluate("window.saraAudio.mode === 'FRIEND_MODE' && !window.saraAudio.owns('assistant')")   # assistant mic held off
    page.evaluate("window.__rec.say('Ek joke sunao')")
    page.wait_for_function("window.__spoken.length === 1")
    states_seen = page.evaluate("frOrb.dataset.state")
    page.wait_for_function("frOrb.dataset.state === 'listening' && window.__listening")   # re-armed after speaking
    ev = page.evaluate("window.__events")
    spoken = page.evaluate("window.__spoken[0]")
    page.click("#frStop")
    page.wait_for_function("frOrb.dataset.state === 'idle' && !window.__listening")
    released = page.evaluate("window.saraAudio.mode === 'FRIEND_MODE'")   # Friend still open: it keeps the audio
    page.context.close()
    assert paused and released
    assert states_seen in ("speaking", "idle", "listening")
    assert "OVERLAP" not in ev and ev[:3] == ["listen", "listen-end", "speak"], ev   # never listens while speaking
    assert spoken["lang"] == "hi-IN" and "haha" in spoken["text"] and "**" not in spoken["text"]


def test_interrupt_while_speaking_and_replay(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, init="window.__autoFinish = false;")
    _open_friend(page)
    _send(page, "Ek joke sunao")
    page.wait_for_function("frOrb.dataset.state === 'speaking'")
    page.click("#frMic")                                                # interrupt
    page.wait_for_function("frOrb.dataset.state === 'listening' && window.__cancels >= 1")
    page.evaluate("window.__rec.fail('no-speech')")
    page.wait_for_function("frOrb.dataset.state === 'idle'")
    page.evaluate("window.__autoFinish = true")
    page.click("#frReplay")
    page.wait_for_function("window.__spoken.length === 2")
    page.context.close()


def test_mic_permission_denied_and_unsupported_fall_back_to_text(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state)
    _open_friend(page)
    _opt(page, "#frHands")
    page.wait_for_function("window.__listening")
    page.evaluate("window.__rec.fail('not-allowed')")
    msg = _last_sara(page).text_content()
    hands = page.get_attribute("#frHands", "aria-pressed")
    _send(page, "Hello")                                                # typing still works
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg.sara:not(.typing)').length === 2")
    page.context.close()
    assert "permission" in msg.lower() and hands == "false"
    page = _friend_page(browser, base_url, auth_state, init="delete window.SpeechRecognition; delete window.webkitSpeechRecognition;")
    _open_friend(page)
    page.click("#frMic")
    unsupported = _last_sara(page).text_content()
    page.context.close()
    assert "isn't supported" in unsupported


def test_voice_choice_by_language_and_mutes(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, voices=VOICES_NO_UR)
    _open_friend(page)
    _send(page, "Urdu mein ek kahani sunao")
    _last_sara(page)
    page.wait_for_function("frOrb.dataset.state === 'idle'")
    no_urdu = page.evaluate("[window.__spoken.length, frVoiceNote.textContent]")
    _send(page, "Hello there")
    page.wait_for_function("window.__spoken.length === 1")
    en_voice = page.evaluate("window.__spoken[0].lang")
    _opt(page, "#frSpkMute")
    _send(page, "Hello again")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg.sara:not(.typing)').length === 3")
    muted = page.evaluate("window.__spoken.length")
    _opt(page, "#frMicMute")
    page.click("#frMic")
    mic_muted = page.evaluate("[window.__events.filter(e => e === 'listen').length, frHint.textContent]")
    page.context.close()
    assert no_urdu[0] == 0 and "No Urdu voice" in no_urdu[1]        # Urdu script isn't read by a Hindi voice
    assert en_voice == "en-IN" and muted == 1
    assert mic_muted[0] == 0 and "muted" in mic_muted[1]


def test_hands_free_stops_after_silence_timeout(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, config={"enabled": True, "model": "gemini-3.5-flash-lite",
                                                              "idle_seconds": 1, "max_history_turns": 12, "max_memories": 12})
    _open_friend(page)
    _opt(page, "#frHands")
    page.wait_for_function("window.__listening")
    page.wait_for_function("frHands.getAttribute('aria-pressed') === 'false'", timeout=8000)
    msg = _last_sara(page).text_content()
    page.context.close()
    assert "quiet" in msg or "awaaz" in msg


def test_closing_friend_stops_listening(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state, 1440, 900, mobile=False)
    _open_friend(page)
    page.click("#frMic")
    page.wait_for_function("window.__listening")
    page.click("#friendWin .tw-x")
    page.wait_for_function("!window.__listening && window.saraAudio.mode === 'ASSISTANT_MODE'")   # audio handed back
    page.context.close()


# --- Friend: memory -----------------------------------------------------------------


def test_memory_add_use_edit_delete_and_privacy(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state)
    _open_friend(page)
    _send(page, "Yaad rakhna ki mujhe ghazal pasand hai")
    ok = _last_sara(page).text_content()
    _send(page, "Yaad rakhna ki mera password tiger123 hai")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg.sara:not(.typing)').length === 2")
    refused = _last_sara(page).text_content()
    _send(page, "Ek kahani sunao")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg.sara:not(.typing)').length === 3")
    sent = page._bodies[-1]["memories"]
    _opt(page, "#frSetBtn")
    items = page.eval_on_selector_all("#frMemList input", "els => els.map(e => e.value)")
    page.fill("#frMemList input", "mujhe Faiz ki ghazalein pasand hain")
    page.press("#frMemList input", "Enter")
    page.locator("#frMemList input").evaluate("e => e.dispatchEvent(new Event('change'))")
    edited = page.eval_on_selector_all("#frMemList input", "els => els.map(e => e.value)")
    page.click("#frMemList button")
    after_delete = page.locator("#frMemList li").count()
    page.context.close()
    assert "yaad" in ok.lower() or "remember" in ok.lower()
    assert "password" in refused.lower() and sent == ["mujhe ghazal pasand hai"]
    assert items == ["mujhe ghazal pasand hai"] and edited == ["mujhe Faiz ki ghazalein pasand hain"] and after_delete == 0


def test_memory_modes_and_session_isolation(browser, base_url, auth_state):
    page = _friend_page(browser, base_url, auth_state)
    _open_friend(page)
    _send(page, "Remember that I love bedtime stories")
    _last_sara(page)
    _opt(page, "#frSetBtn")
    page.check('input[name="frMem"][value="device"]')                  # consent: save on this device
    page.click("#frSetClose")
    page.reload()
    page.wait_for_function("!!window.friendBox")
    _open_friend(page)
    _opt(page, "#frSetBtn")
    kept = page.eval_on_selector_all("#frMemList input", "els => els.map(e => e.value)")
    page.check('input[name="frMem"][value="off"]')
    page.click("#frSetClose")
    _send(page, "Hello")
    page.wait_for_function("document.querySelectorAll('#frMsgs .fr-msg.sara:not(.typing)').length >= 1")
    off_sent = page._bodies[-1]["memories"]
    stored = page.evaluate("[localStorage.getItem('saraFriendMem'), sessionStorage.getItem('saraFriendMem')]")
    page.context.close()
    other = _friend_page(browser, base_url, auth_state)                 # another session: nothing shared
    _open_friend(other)
    fresh = other.evaluate("[document.querySelectorAll('#frMsgs .fr-msg').length, localStorage.getItem('saraFriendMem')]")
    other.context.close()
    assert kept == ["I love bedtime stories"] and off_sent == [] and stored == [None, None]
    assert fresh == [0, None]


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_friend_follows_theme(browser, base_url, auth_state, theme):
    page = _friend_page(browser, base_url, auth_state, theme=theme)
    _open_friend(page)
    bg = page.evaluate("getComputedStyle(friendWin).backgroundColor + '|' + getComputedStyle(friendWin).backgroundImage")
    # The window's own background (the message field is transparent inside its pill since the redesign).
    lum = page.evaluate("(() => { const m = getComputedStyle(friendWin).backgroundColor.match(/[\\d.]+/g); return (+m[0] + +m[1] + +m[2]) / 3; })()")
    page.context.close()
    assert (lum > 200) if theme == "light" else (lum < 80), (theme, lum, bg)


# --- Camera -------------------------------------------------------------------------


def _cam_page(browser, base_url, auth_state, w=390, h=844, *, mobile=None, fail="", theme=None):
    js = cam_stub(fail) + SPEECH.replace("%VOICES%", VOICES_ALL)
    if theme:
        js += f"localStorage.setItem('theme', '{theme}');"
    page = _page(browser, base_url, auth_state, w, h, mobile=mobile, init_js=js)
    page.context.route("**/tts?*", lambda r: r.fulfill(status=503, body=""))
    return page


def _type_command(page, text):
    # Whichever command box is on screen: phone Home, phone Chat, or the desktop terminal.
    sel = next(s for s in ("#mCmd", "#mChatInput", "#cmdInput") if page.locator(s).is_visible())
    page.fill(sel, text)
    page.press(sel, "Enter")


def _live_video(page):
    page.wait_for_function("window.saraCam.isOpen && window.saraCam.isLive && cwVideo.videoWidth > 0", timeout=10000)


def test_typed_camera_command_opens_visible_full_screen_preview_on_phone(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state)
    page.click("#mNavChat")
    _type_command(page, "Camera open karo")
    _live_video(page)
    box = page.locator("#cwVideo").bounding_box()
    ws = page.locator("#camWs").bounding_box()
    top = page.evaluate("(() => { const r = cwVideo.getBoundingClientRect(); const el = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2); return el && el.id; })()")
    live = page.evaluate("[document.getElementById('cwLive').dataset.on, window.__liveTracks()]")
    reply = page.locator("#mMsgs .m-msg.sara:not(.typing) .m-bubble").last.text_content()
    page.click("#cwClose")
    page.wait_for_selector("#camWs", state="hidden")
    after = page.evaluate("[window.__liveTracks(), document.documentElement.dataset.mscreen]")
    page.context.close()
    assert ws["x"] <= 1 and ws["y"] <= 1 and ws["width"] >= 389 and ws["height"] >= 843, ws
    assert box["width"] >= 380 and box["height"] >= 300 and top == "cwVideo", (box, top)
    assert live == ["1", 1] and "khul" in reply.lower() or "open" in reply.lower()
    assert after == [0, "chat"], after                                   # tracks released, screen restored


def test_apps_camera_card_opens_visible_workspace(browser, base_url, auth_state):
    # The old Apps card started the stream inside the hidden #mSheetCamera (the hidden-camera bug).
    page = _cam_page(browser, base_url, auth_state, 360, 800)
    page.click("#mNavApps")
    page.click("#mScreenApps [data-app=camera]")
    _live_video(page)
    ws = page.locator("#camWs").bounding_box()
    # One capture only, shown in the visible workspace; the old sheet stays closed.
    during = page.evaluate("[window.__liveTracks(), document.getElementById('mSheetCamera').hidden || getComputedStyle(document.getElementById('mSheetCamera')).display === 'none']")
    page.click("#cwClose")
    page.wait_for_selector("#camWs", state="hidden")
    after = page.evaluate("[window.__liveTracks(), document.documentElement.dataset.mscreen]")
    page.context.close()
    assert ws["width"] >= 359 and ws["height"] >= 799, ws
    assert during == [1, True], during
    assert after == [0, "apps"], after


def test_spoken_camera_command_via_friend_and_vision_consent(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state)
    vision = []
    page.context.route("**/friend/vision", lambda r: (vision.append(json.loads(r.request.post_data)), r.fulfill(
        body=json.dumps({"ok": True, "status": "ok", "text": "Aapke saamne ek hara screen hai jis par FRONT likha hai."}),
        content_type="application/json"))[1])
    _open_friend(page)
    page.click("#frMic")
    page.wait_for_function("window.__listening")
    page.evaluate("window.__rec.say('Camera open karo')")
    _live_video(page)
    page.evaluate("() => { window.friendBox.send('Mere samne kya hai?'); }")   # don't await: it waits for consent
    page.wait_for_selector("#cwConsent:not([hidden])")
    page.click("#cwConsentNo")                                           # no consent: nothing sent
    page.wait_for_selector("#cwConsent", state="hidden")
    none_sent = len(vision)
    page.click("#cwVision")
    page.wait_for_selector("#cwConsent:not([hidden])")
    page.click("#cwConsentYes")
    page.wait_for_function("!cwCaption.hidden && cwCaption.textContent.includes('FRONT')")
    page.context.close()
    assert none_sent == 0 and len(vision) == 1
    v = vision[0]
    assert v["consent"] is True and v["mime"] == "image/jpeg" and len(v["image"]) > 1000 and not v["image"].startswith("data:")


def test_vision_quota_message(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state, 1440, 900, mobile=False)
    page.context.route("**/friend/vision", lambda r: r.fulfill(status=429, body=json.dumps(
        {"ok": False, "status": "quota", "text": "Today's free AI quota is used up."}), content_type="application/json"))
    _type_command(page, "Open camera")
    _live_video(page)
    page.click("#cwVision")
    page.click("#cwConsentYes")
    page.wait_for_function("cwCaption.textContent.includes('quota')")
    page.context.close()


def test_desktop_workspace_maximize_and_dashboard_kept(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state, 1440, 900, mobile=False)
    _type_command(page, "Camera chalu karo")
    _live_video(page)
    ws = page.locator("#camWs").bounding_box()
    backdrop = page.locator("#camBackdrop").is_visible()
    _type_command(page, "Fullscreen camera")
    page.wait_for_function("camWs.classList.contains('max')")
    full = page.locator("#camWs").bounding_box()
    page.click("#cwClose")
    page.wait_for_selector("#camWs", state="hidden")
    r = page.evaluate("[window.__liveTracks(), getComputedStyle(document.querySelector('.dashboard')).display, document.querySelector('#headerPanel').getBoundingClientRect().width]")
    page.context.close()
    assert ws["width"] >= 1000 and ws["height"] >= 600 and backdrop, ws
    assert full["width"] >= 1439 and full["height"] >= 899, full
    assert r[0] == 0 and r[1] != "none" and r[2] == 1408, r


def test_switching_front_and_back_releases_old_stream(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state)
    _type_command(page, "Front camera kholo")
    _live_video(page)
    _type_command(page, "Back camera kholo")
    page.wait_for_function("window.__gum.length === 2 && window.saraCam.isLive")
    gum = page.evaluate("window.__gum")
    mirror_back = page.evaluate("cwVideo.classList.contains('mirror')")
    page.click("#cwSwitch")
    page.wait_for_function("window.__gum.length === 3 && window.saraCam.isLive")
    r = page.evaluate("[window.__tracks.length, window.__liveTracks(), window.__gum[2]]")
    page.context.close()
    assert '"user"' in gum[0] and '"environment"' in gum[1] and not mirror_back
    assert r[0] == 3 and r[1] == 1 and "cam-" in r[2], r                  # only the newest track is live


@pytest.mark.parametrize("fail,title", [("NotAllowedError", "permission denied"), ("NotFoundError", "No camera found"),
                                        ("NotReadableError", "busy")])
def test_camera_errors_are_explained(browser, base_url, auth_state, fail, title):
    page = _cam_page(browser, base_url, auth_state, fail=fail)
    _type_command(page, "Camera open karo")
    page.wait_for_selector("#cwError:not([hidden])")
    r = page.evaluate("[cwErrTitle.textContent, document.getElementById('cwLive').dataset.on, cwShutter.disabled]")
    page.context.close()
    assert title.lower() in r[0].lower() and r[1] == "0" and r[2] is True, r


def test_unsupported_browser_camera(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state)
    page.evaluate("Object.defineProperty(navigator, 'mediaDevices', { configurable: true, value: undefined })")
    _type_command(page, "Open camera")
    page.wait_for_selector("#cwError:not([hidden])")
    t = page.locator("#cwErrTitle").text_content()
    page.context.close()
    assert "not supported" in t


def test_photo_capture_mirror_and_minimize(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state)
    uploads = []
    page.on("request", lambda r: uploads.append(r.url) if r.method == "POST" and "/friend/" in r.url else None)
    _type_command(page, "Camera open karo")
    _live_video(page)
    _type_command(page, "Photo khicho")
    page.wait_for_selector("#cwShot:not([hidden])")
    href = page.get_attribute("#cwSave", "href")
    _type_command(page, "Mirror mode on")
    page.wait_for_function("!cwVideo.classList.contains('mirror')")       # toggled off from the default
    page.click("#cwDiscard")
    _type_command(page, "Camera minimize karo")                            # default: stops the camera
    page.wait_for_function("camWs.hidden && cwPip.hidden && window.__liveTracks() === 0")
    _type_command(page, "Camera open karo")
    _live_video(page)
    page.check("#cwKeep")
    page.click("#cwMin")                                                   # opted in: small live preview
    page.wait_for_function("camWs.hidden && !cwPip.hidden && window.__liveTracks() === 1")
    page.click("#cwPipClose")
    page.wait_for_function("cwPip.hidden && window.__liveTracks() === 0")
    page.context.close()
    assert href.startswith("data:image/jpeg") and uploads == []


def test_logout_and_home_release_the_camera(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state)
    _type_command(page, "Camera open karo")
    _live_video(page)
    _type_command(page, "Home screen kholo")
    page.wait_for_function("camWs.hidden && window.__liveTracks() === 0 && document.documentElement.dataset.mscreen === 'home'")
    # A preview kept running while minimized must still be released on logout.
    _type_command(page, "Camera open karo")
    _live_video(page)
    page.check("#cwKeep")
    page.click("#cwMin")
    page.wait_for_function("!cwPip.hidden && window.__liveTracks() === 1")
    # Keep the page from navigating (Chromium can't run checks during a navigation);
    # SARA's own logout handler runs first, in the capture phase.
    page.evaluate("window.addEventListener('click', e => { if (e.target.closest('a[href$=logout]')) e.preventDefault(); })")
    page.click("#mTopSettings")
    page.click('#mSheetSettings a[href="/logout"]')
    page.wait_for_function("window.__liveTracks() === 0 && cwPip.hidden && camWs.hidden")
    page.context.close()


def test_no_hidden_camera_after_reload_on_phone(browser, base_url, auth_state):
    page = _cam_page(browser, base_url, auth_state)
    page.evaluate("localStorage.setItem('saraCameraOn', '1')")
    page.reload()
    page.wait_for_function("!!window.saraCam")
    calls = page.evaluate("window.__gum.length")
    page.context.close()
    assert calls == 0


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_camera_controls_follow_theme(browser, base_url, auth_state, theme):
    page = _cam_page(browser, base_url, auth_state, theme=theme)
    _type_command(page, "Camera open karo")
    _live_video(page)
    lum = page.evaluate("(() => { const m = getComputedStyle(document.querySelector('.cw-controls')).backgroundColor.match(/[\\d.]+/g); return (+m[0] + +m[1] + +m[2]) / 3; })()")
    page.context.close()
    assert (lum > 200) if theme == "light" else (lum < 60), lum
