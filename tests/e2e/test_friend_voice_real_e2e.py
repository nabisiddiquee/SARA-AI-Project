# ruff: noqa: F811
"""SARA Friend voice with the browser's REAL speech engine (no speechSynthesis stub).

The older Friend tests replace window.speechSynthesis with a fake that always
"finishes", and nothing watched the dashboard's Web Audio globe sound, so they
passed while production still had the assistant's hum/music/pings playing under
Friend. Here speechSynthesis, <audio> and AudioContext are the browser's own;
only the microphone (SpeechRecognition can't run headless), Gemini (/friend/chat)
and the neural voice (/tts, a generated WAV) are simulated.

    SARA_E2E=1 pytest tests/e2e/test_friend_voice_real_e2e.py -q
"""

from __future__ import annotations

import json
import os

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_friend_camera_e2e import cam_stub  # noqa: E402
from test_mobile_maps_e2e import _page, auth_state, base_url, browser, pw  # noqa: E402,F401
from test_real_audio_e2e import _wav  # noqa: E402

# A microphone the test drives. Speech synthesis is NOT touched.
MIC = """
window.__events = [];
class FakeRec {
  constructor() { window.__rec = this; }
  start() { window.__events.push('listen'); window.__listening = true;
            if (window.speechSynthesis.speaking || (window.__frAudio && !window.__frAudio.paused)) window.__events.push('OVERLAP'); }
  stop() { this._end(); } abort() { this._end(); }
  _end() { if (!window.__listening) return; window.__listening = false; window.__events.push('listen-end'); this.onend && this.onend(); }
  say(text) { this.onresult && this.onresult({ resultIndex: 0, results: [Object.assign([{ transcript: text }], { isFinal: true })] }); this._end(); }
}
window.SpeechRecognition = FakeRec; window.webkitSpeechRecognition = FakeRec;
// Watch (don't replace) the real engine and every audio element / oscillator.
window.__utt = [];
const S = window.speechSynthesis, sp = S.speak.bind(S);
S.speak = (u) => { const rec = { text: u.text, start: false, error: '' }; window.__utt.push(rec);
  u.addEventListener('start', () => { rec.start = true; if (window.__listening) window.__events.push('OVERLAP'); });
  u.addEventListener('error', (e) => { rec.error = e.error; }); sp(u); };
window.__audios = []; const A = window.Audio;
window.Audio = function (...a) { const el = new A(...a); window.__audios.push(el); return el; }; window.Audio.prototype = A.prototype;
window.__osc = 0; const AC = window.AudioContext || window.webkitAudioContext;
if (AC) { const co = AC.prototype.createOscillator; AC.prototype.createOscillator = function () { window.__osc++; return co.apply(this, arguments); }; }
"""
# Browser speech that never starts (no engine / dropped / blocked) -> Friend must fall back.
DEAD_SYNTH = "window.speechSynthesis.speak = function () {};"
PLAYING = "a => !a.paused && !a.ended && a.currentTime > 0"
FRIEND_SPEAKING = "(window.__frSpoke || 0) >= 1"


def _voice_page(browser, base_url, auth_state, *, init="", reply="Hello friend, how are you today?", w=1440, h=900):
    page = _page(browser, base_url, auth_state, w, h, init_js=cam_stub() + MIC + init)
    page._chat = []

    def chat(route):
        page._chat.append(route)
        if reply is not None:
            route.fulfill(body=json.dumps({"ok": True, "status": "ok", "text": reply}), content_type="application/json")

    page.context.route("**/friend/chat", chat)
    page.context.route("**/friend/chat/stream", chat)
    wav = _wav(seconds=4)
    page.context.route("**/tts?*", lambda r: r.fulfill(body=wav, content_type="audio/wav"))
    page.context.route("**/run?*", lambda r: r.fulfill(
        body=json.dumps({"ok": True, "message": "Assistant reply that keeps talking for a while."}), content_type="application/json"))
    page.on("console", lambda m: page._console.append(m.text) if m.type == "error" else None)
    page._console = []
    return page


def _assistant_talks(page):
    page.fill("#cmdInput", "hello sara")
    page.press("#cmdInput", "Enter")
    page.wait_for_function(f"window.__audios.some({PLAYING})", timeout=15000)


def _open_friend(page):
    page.click("#friendBtn")
    page.wait_for_selector("#friendWin:not([hidden])")


def _send(page, text):
    if page.locator("#frInput").is_visible():
        page.fill("#frInput", text)
        page.press("#frInput", "Enter")
    else:                                       # Voice mode has no text field: same send path as speech
        page.evaluate("t => void friendBox.send(t)", text)


def _only_chromium(browser):
    if browser.engine_name != "chromium":
        pytest.skip("real speech engine checks run in Chrome")


def test_assistant_audio_and_globe_sound_stop_on_friend_click(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state)
    page.mouse.click(5, 5)                                  # a first tap: the globe sound starts, like a real visit
    page.wait_for_timeout(600)
    _assistant_talks(page)
    before = page.evaluate("saraGlobeSound.status")
    _open_friend(page)
    page.wait_for_timeout(400)
    osc0 = page.evaluate("window.__osc")
    page.wait_for_timeout(3000)                              # long enough for pad chords, bells and a ping
    r = page.evaluate(f"""({{ playing: window.__audios.filter({PLAYING}).length, mode: saraAudio.mode,
                            globe: saraGlobeSound.status, newOsc: window.__osc - {osc0} }})""")
    page.context.close()
    assert r["mode"] == "FRIEND_MODE", r
    assert r["playing"] == 0, r                              # assistant voice paused
    assert before["ctx"] == "running", before               # the globe really was sounding before
    assert r["globe"]["ctx"] != "running", r                 # ...and is silent under Friend
    assert r["globe"]["hum"] == 0 and r["globe"]["music"] == 0, r
    assert r["newOsc"] == 0, r                               # no new music notes or radar pings


def test_pending_assistant_audio_cannot_restart(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state)
    held = []
    page.context.route("**/tts?*", lambda r: held.append(r))
    page.fill("#cmdInput", "hello sara")
    page.press("#cmdInput", "Enter")
    for _ in range(60):
        if held:
            break
        page.wait_for_timeout(100)
    assert held, "assistant never requested speech"
    _open_friend(page)
    try:
        held[0].fulfill(body=_wav(), content_type="audio/wav")
    except Exception:  # noqa: BLE001  (aborted by the page: ideal)
        pass
    page.wait_for_timeout(800)
    # Even a direct play() on an old assistant voice element is stopped while Friend owns the speaker.
    late = page.evaluate("""async () => { const a = new Audio(); voiceAudios.add(a); guardVoice(a);
        a.src = URL.createObjectURL(new Blob([new Uint8Array(0)])); try { await a.play(); } catch (e) {}
        await new Promise(r => setTimeout(r, 300)); voiceAudios.delete(a); return a.paused; }""")
    r = page.evaluate(f"""({{ playing: window.__audios.filter({PLAYING}).length,
                            speaking: speechSynthesis.speaking, mode: saraAudio.mode }})""")
    page.context.close()
    assert r == {"playing": 0, "speaking": False, "mode": "FRIEND_MODE"}, r
    assert late is True


def test_friend_gemini_reply_is_spoken_by_real_engine(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state)
    _open_friend(page)
    _send(page, "hi")
    page.wait_for_function(FRIEND_SPEAKING, timeout=15000)
    r = page.evaluate("""({ shown: [...document.querySelectorAll('#frMsgs .fr-msg.sara')].pop().textContent,
                            utt: window.__utt.filter(u => u.text.includes('Hello friend')),
                            fallback: window.__frFallback || 0, state: friendBox.state, diag: {...window.__frVoiceDiag} })""")
    page.context.close()
    assert "Hello friend, how are you today?" in r["shown"]          # displayed in the chat
    # Spoken by SARA's neural voice: real bytes from /tts, a real <audio> that played.
    assert r["diag"]["engine"] == "neural" and r["diag"]["tts_status"] == 200 and r["diag"]["bytes"] > 1000, r
    assert r["fallback"] == 0 and not r["utt"], r


def test_friend_neural_voice_is_not_blocked_by_assistant_guards(browser, base_url, auth_state):
    """Friend's reply plays through the free neural /tts (Friend pace, Hindi voice for Hindi), and
    the assistant's ownership guards (which only watch the assistant's own elements) leave it alone."""
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state, reply="यह रही एक छोटी सी कहानी।")
    tts = []
    page.on("request", lambda req: tts.append(req.url) if "/tts?" in req.url else None)
    _open_friend(page)
    _send(page, "hindi kahani")
    page.wait_for_function(f"friendBox.state === 'speaking' && window.__audios.some({PLAYING})", timeout=15000)
    page.evaluate("stopSpeaking()")                          # the assistant's own stop must not touch Friend
    page.wait_for_timeout(300)
    r = page.evaluate(f"""({{ playing: window.__audios.filter({PLAYING}).length, mode: saraAudio.mode, state: friendBox.state }})""")
    page.context.close()
    assert r["playing"] == 1 and r["mode"] == "FRIEND_MODE" and r["state"] == "speaking", r
    assert any("lang=hi" in u and "style=friend" in u for u in tts), tts   # Hindi reply -> Hindi voice, Friend pace


def test_browser_voice_takes_over_when_neural_voice_is_down(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state)
    page.context.route("**/tts?*", lambda r: r.fulfill(status=503, body=""))
    _open_friend(page)
    _send(page, "hi")
    page.wait_for_function("window.__frFallback >= 1", timeout=15000)
    page.wait_for_function("friendBox.state === 'idle'", timeout=20000)
    r = page.evaluate("({ utt: window.__utt.map(u => [u.start, u.error]), diag: {...window.__frVoiceDiag} })")
    page.context.close()
    if not any(s for s, _ in r["utt"]):
        pytest.skip("no browser voice engine on this machine")
    assert r["diag"]["engine"] == "browser" and r["diag"]["tts_status"] == 503, r


def test_never_shows_speaking_when_no_audio_plays(browser, base_url, auth_state):
    """Neural voice down AND browser speech silent: no fake "Speaking", a sanitized error, Replay."""
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state, init=DEAD_SYNTH)
    page.context.route("**/tts?*", lambda r: r.fulfill(status=503, body=""))
    page.evaluate("window.__states = []; new MutationObserver(() => __states.push(frOrb.dataset.state)).observe(frOrb, { attributes: true, attributeFilter: ['data-state'] })")
    _open_friend(page)
    _send(page, "hi")
    page.wait_for_function("(window.__frVoiceFailed || 0) >= 1", timeout=20000)
    r = page.evaluate("""({ states: [...new Set(__states)], err: [...document.querySelectorAll('#frMsgs .fr-msg.err')].map(m => m.textContent).join(' '),
                            hint: frHint.textContent, replay: !frReplay.disabled && !frReplay.hidden, diag: {...window.__frVoiceDiag} })""")
    page.context.close()
    assert "speaking" not in r["states"], r
    assert "online voice" in r["err"] and "503" in r["err"] and "Replay" in r["err"], r
    assert r["replay"] is True and r["diag"]["error"] == "tts:503", r


def test_blocked_playback_shows_a_clear_error(browser, base_url, auth_state):
    _only_chromium(browser)
    block = DEAD_SYNTH + """
const P = HTMLMediaElement.prototype.play;
HTMLMediaElement.prototype.play = function () { if (String(this.src).startsWith('blob:') || String(this.src).includes('/tts?')) return Promise.reject(new DOMException('blocked', 'NotAllowedError')); return P.call(this); };"""
    page = _voice_page(browser, base_url, auth_state, init=block)
    _open_friend(page)
    _send(page, "hi")
    page.wait_for_function("(window.__frVoiceBlocked || 0) >= 1", timeout=15000)
    r = page.evaluate("""({ err: [...document.querySelectorAll('#frMsgs .fr-msg.err')].map(m => m.textContent).join(' '),
                            state: friendBox.state })""")
    page.context.close()
    assert "browser blocked sound" in r["err"] and "Replay" in r["err"], r
    assert r["state"] == "idle", r


def test_friend_mic_and_voice_never_overlap_and_handsfree_resumes(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state, init=DEAD_SYNTH)   # neural voice: a 4 s real <audio>
    _open_friend(page)
    page.click("#frMoreBtn")                                 # Hands-free lives in the options menu
    page.click("#frHands")                                   # Hands-free on: SARA starts listening
    page.keyboard.press("Escape")
    page.wait_for_function("window.__listening === true")
    page.evaluate("window.__rec.say('kaise ho')")
    page.wait_for_function(f"window.__audios.some({PLAYING})", timeout=15000)
    page.evaluate(f"window.__frAudio = window.__audios.find({PLAYING})")
    during = page.evaluate("window.__listening === true")
    page.wait_for_function("window.__listening === true", timeout=15000)   # back to listening after speech
    r = page.evaluate("({ ev: window.__events, paused: window.__frAudio.paused || window.__frAudio.ended })")
    page.context.close()
    assert during is False                                   # never listening while SARA speaks
    assert "OVERLAP" not in r["ev"], r
    assert r["paused"] is True, r                            # resumed only after the voice ended


def test_closing_friend_restores_assistant_and_never_replays(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state, reply=None)       # Gemini reply held back
    settings = page.evaluate("({ autoMic: localStorage.getItem('autoMic'), voice: localStorage.getItem('voiceOut') })")
    page.mouse.click(5, 5)
    page.wait_for_timeout(600)
    _open_friend(page)
    _send(page, "hi")
    page.wait_for_function("document.querySelector('#frMsgs .typing')")
    page.click("#friendBtn")                                 # close while the reply is on its way
    page.wait_for_selector("#friendWin", state="hidden")
    page._chat[0].fulfill(body=json.dumps({"ok": True, "status": "ok", "text": "Late stale reply"}), content_type="application/json")
    page.wait_for_timeout(1500)
    r = page.evaluate(f"""({{ mode: saraAudio.mode, spoke: window.__frSpoke || 0,
                            stale: window.__utt.some(u => u.text.includes('Late stale')),
                            playing: window.__audios.filter({PLAYING}).length, synth: speechSynthesis.speaking,
                            listening: !!window.__listening, globe: saraGlobeSound.status,
                            autoMic: localStorage.getItem('autoMic'), voice: localStorage.getItem('voiceOut') }})""")
    page.context.close()
    assert r["mode"] == "ASSISTANT_MODE", r
    assert r["spoke"] == 0 and not r["stale"] and r["playing"] == 0 and not r["synth"], r
    assert not r["listening"], r                             # Friend's mic is off
    assert r["globe"]["ctx"] == "running", r                 # assistant soundscape is back
    assert {"autoMic": r["autoMic"], "voice": r["voice"]} == settings   # settings untouched


def test_camera_mode_keeps_friend_voice_and_assistant_silent(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _voice_page(browser, base_url, auth_state, init=DEAD_SYNTH, reply="Yes, I can see you!")
    page.mouse.click(5, 5)
    page.wait_for_timeout(600)
    _open_friend(page)
    _send(page, "camera kholo")
    page.wait_for_selector("#camWs:not([hidden])", timeout=15000)
    page.wait_for_function("saraAudio.mode === 'FRIEND_CAMERA_MODE'")
    n0 = page.evaluate("window.__frSpoke || 0")
    page.click("#cwMic")                                     # compact Friend voice control on the camera screen
    page.wait_for_function("window.__listening === true")
    page.evaluate("window.__rec.say('kaise ho')")
    page.wait_for_function(f"(window.__frSpoke || 0) > {n0}", timeout=15000)
    osc0 = page.evaluate("window.__osc")
    page.wait_for_timeout(1500)
    r = page.evaluate(f"""({{ mode: saraAudio.mode, newOsc: window.__osc - {osc0}, globe: saraGlobeSound.status,
                            friendHidden: document.getElementById('friendWin').hidden }})""")
    page.evaluate("saraCam.close()")
    page.wait_for_selector("#friendWin:not([hidden])")
    after = page.evaluate("({ mode: saraAudio.mode, live: window.__liveTracks() })")
    page.context.close()
    assert r["mode"] == "FRIEND_CAMERA_MODE" and r["friendHidden"] is True, r   # chat minimised, camera in front
    assert r["newOsc"] == 0 and r["globe"]["ctx"] != "running", r
    assert after == {"mode": "FRIEND_MODE", "live": 0}, after                   # Friend back, stream released
