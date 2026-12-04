"""SARA Friend language switching in a real browser: each turn's voice follows the language the
server resolved (Hindi -> English -> Urdu -> Hinglish), the manual override wins, the settings
panel (language, voice, speed, reset) and correcting a misheard voice message.

Stubbed: the microphone, Gemini's replies (streamed NDJSON; the turn language comes from the real
friend_lang.resolve) and /tts (a WAV)."""

from __future__ import annotations

import json
import os
from urllib.parse import parse_qs, urlparse

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_friend_voice_real_e2e import MIC, _only_chromium, _send  # noqa: E402
from test_friend_camera_e2e import cam_stub  # noqa: E402
from test_mobile_maps_e2e import _page, auth_state, base_url, browser, pw  # noqa: E402,F401
from test_real_audio_e2e import _wav  # noqa: E402

from my_python_project import friend_lang  # noqa: E402

SHOTS = os.environ.get("SARA_E2E_SHOTS", "")
REPLY = {"hi": "अरे वाह, बहुत अच्छी बात है!", "en": "Of course! So, how's your day going?",
         "ur": "جی بالکل، بتائیں آج آپ کا دن کیسا رہا؟", "hinglish": "Bas badhiya! Tum batao, kya plan hai?",
         "roman_ur": "Ji bilkul, bataiye kya haal hai?"}
VOICE = {"hi": "hi-IN-SwaraNeural", "hinglish": "hi-IN-SwaraNeural", "en": "en-IN-NeerjaNeural",
         "ur": "ur-IN-GulNeural", "roman_ur": "ur-IN-GulNeural"}


def _lang_page(browser, base_url, auth_state, w=1440, h=900):
    page = _page(browser, base_url, auth_state, w, h, init_js=cam_stub() + MIC)
    page._bodies, page._tts = [], []

    def chat(route):
        body = json.loads(route.request.post_data or "{}")
        page._bodies.append(body)
        turn = friend_lang.resolve(body["message"], body.get("lang", "auto"), body.get("prev_lang", ""),
                                   body.get("input") == "voice")
        turn["voice"] = VOICE[turn["lang"]]
        text = REPLY[turn["lang"]]
        lines = [{"t": "meta", "turn": turn}, {"t": "delta", "text": text},
                 {"t": "done", "ok": True, "status": "ok", "text": text, "turn": turn}]
        route.fulfill(body="\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n",
                      content_type="application/x-ndjson")

    page.context.route("**/friend/chat/stream", chat)
    voice = _wav(seconds=1)
    page.context.route("**/tts?*", lambda r: (page._tts.append(r.request.url), r.fulfill(body=voice, content_type="audio/wav")))
    return page


def _open(page):
    page.click("#friendBtn") if page.locator("#friendBtn").is_visible() else page.evaluate("friendBox.open()")
    page.wait_for_selector("#friendWin:not([hidden])")
    page.click("#frOrb")
    page.evaluate("friendBox.stop()")
    page.evaluate("localStorage.removeItem('saraFriendLang'); localStorage.removeItem('saraFriendNeural'); localStorage.removeItem('saraFriendSpeed')")


def _pick(page, value):
    page.evaluate("v => { const s = document.getElementById('frLang'); s.value = v; s.dispatchEvent(new Event('change')); }", value)


def _turn(page, text):
    n = len(page._tts)
    _send(page, text)
    page.wait_for_function("friendBox.state === 'idle'", timeout=20000)
    q = parse_qs(urlparse(page._tts[n]).query) if len(page._tts) > n else {}
    return {k: v[0] for k, v in q.items()}, page.evaluate("window.__frTurn")


def test_voice_follows_the_language_of_each_turn(browser, base_url, auth_state):
    _only_chromium(browser)
    page = _lang_page(browser, base_url, auth_state)
    _open(page)
    _pick(page, "auto")
    seq = [_turn(page, "आज मेरा दिन बहुत अच्छा था"), _turn(page, "Can we speak in English?"),
           _turn(page, "Urdu mein baat karo"), _turn(page, "Accha yaar, kya chal raha hai aajkal?")]
    _pick(page, "en")                 # manual override beats a Hinglish message
    manual = _turn(page, "Kya haal hai?")
    bodies = list(page._bodies)
    page.context.close()
    got = [(t["lang"], q.get("lang"), q.get("voice")) for q, t in seq]
    assert got == [("hi", "hi", "hi-IN-SwaraNeural"), ("en", "en", "en-IN-NeerjaNeural"),
                   ("ur", "ur", "ur-IN-GulNeural"), ("hinglish", "hinglish", "hi-IN-SwaraNeural")], got
    assert [b.get("prev_lang") for b in bodies[:4]] == ["", "hi", "en", "ur"]          # never locked to turn 1
    assert manual[1]["lang"] == "en" and manual[1]["source"] == "manual" and manual[0]["voice"] == "en-IN-NeerjaNeural"
    assert all(q.get("speed") == "natural" for q, _ in seq)


def test_settings_voice_speed_reset_and_correcting_a_misheard_message(browser, base_url, auth_state):
    _only_chromium(browser)
    for w, h in ((1440, 900), (390, 844)):
        page = _lang_page(browser, base_url, auth_state, w, h)
        _open(page)
        opts = page.eval_on_selector_all("#frLang option", "els => els.map(e => e.value)")
        page.evaluate("document.getElementById('frSetBtn').click()")
        page.wait_for_selector("#frSettings:not([hidden])")
        page.select_option("#frNeural", "ur-PK-UzmaNeural")
        page.click("#frSpeed [data-speed='slow']")
        status = page.text_content("#frLangNow")
        if SHOTS:
            page.screenshot(path=os.path.join(SHOTS, f"friend-lang-settings-{w}x{h}.png"))
        page.click("#frSetClose")
        q, _ = _turn(page, "Urdu mein baat karo")
        page.evaluate("document.getElementById('frSetBtn').click()")
        page.click("#frSetReset")
        after = page.evaluate("({ lang: document.getElementById('frSetLang').value, voice: document.getElementById('frNeural').value,"
                              " speed: document.querySelector('#frSpeed [aria-checked=true]').dataset.speed })")
        page.click("#frSetClose")
        # Voice input: the "Edit" chip puts what SARA heard into the text box to correct it.
        page.click("#frMic")
        page.wait_for_function("window.__listening === true")
        page.evaluate("window.__rec.say('mera naam rahool hai')")
        page.wait_for_function("friendBox.state === 'idle'", timeout=20000)
        fix_visible = page.is_visible("#frCapFix")
        page.click("#frCapFix")
        fixed = {"value": page.input_value("#frInput") if page.locator("#frInput").count() else page.evaluate("document.querySelector('#frForm textarea, #frForm input').value"),
                 "mode": page.evaluate("document.getElementById('friendWin').dataset.mode")}
        page.context.close()
        assert opts == ["auto", "hinglish", "hi", "en", "ur", "roman_ur"]
        assert "Uzma" in status and "slow" in status, status
        assert q["voice"] == "ur-PK-UzmaNeural" and q["speed"] == "slow" and q["lang"] == "ur", q
        assert after == {"lang": "auto", "voice": "", "speed": "natural"}, after
        assert fix_visible and fixed == {"value": "mera naam rahool hai", "mode": "text"}, fixed
