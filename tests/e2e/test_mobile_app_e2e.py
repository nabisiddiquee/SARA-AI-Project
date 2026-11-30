# Fixtures are imported from the maps module and requested by argument name, which
# ruff reports as F811 (redefinition); that is how shared pytest fixtures work.
# ruff: noqa: F811
"""Real-browser tests (Playwright, Chromium + WebKit) for the phone app shell:
Home / Chat / Maps / Apps, settings, sheets, voice controls, keyboard handling,
orientation changes, login, and that tablet/desktop never see the shell.

Opt-in like the other browser tests:

    SARA_E2E=1 pytest tests/e2e -q

Server, login and network stubs come from test_mobile_maps_e2e (same fixtures).
"""

from __future__ import annotations

import json
import os

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_mobile_maps_e2e import (  # noqa: E402,F401  (fixtures are used by name)
    PIN,
    _page,
    auth_state,
    base_url,
    browser,
    pw,
)

PHONES = [(320, 640), (360, 800), (375, 667), (390, 844), (414, 896), (430, 932)]
LANDSCAPE = [(844, 390), (932, 430)]
LARGE = [(768, 1024), (1024, 768), (1440, 900)]

MD_REPLY = ("**Patna** ka mausam: 24°C\n\n- Humidity: 40%\n- Wind: 8 km/h\n\n"
            "Use `code()` and:\n```\nprint('hi')\n```\n<script>window.__xss=1</script>")

# A speech engine stub: records starts and exposes the instance for results.
VOICE_STUB = """
localStorage.setItem('autoMic', 'off');   // manual mic: one tap = one listen
window.__recStarts = 0;
class R { constructor() { window.__rec = this; }
  start() { window.__recStarts++; setTimeout(() => this.onstart && this.onstart(), 10); }
  stop() { setTimeout(() => this.onend && this.onend(), 10); } abort() { this.stop(); } }
window.SpeechRecognition = R; window.webkitSpeechRecognition = R;
"""
QUIET_MIC = "class R{start(){} stop(){} abort(){}}; window.SpeechRecognition = R; window.webkitSpeechRecognition = R;"


def _phone(browser, base_url, auth_state, w=390, h=844, *, run_reply=None, init_js=QUIET_MIC, mobile=True):
    page = _page(browser, base_url, auth_state, w, h, mobile=mobile, init_js=init_js)
    if run_reply is not None:
        page.context.route("**/run?*", lambda r: r.fulfill(
            body=json.dumps({"ok": True, "message": run_reply}), content_type="application/json"))
    return page


def _box(page, sel):
    return page.locator(sel).bounding_box()


SMALL_TARGETS_JS = """(root) => {
  const bad = [];
  for (const el of document.querySelectorAll(root + ' button, ' + root + ' input, ' + root + ' textarea, ' + root + ' a, ' + root + ' select')) {
    const s = getComputedStyle(el); if (s.display === 'none' || s.visibility === 'hidden' || el.closest('[hidden]')) continue;
    const r = el.getBoundingClientRect(); if (!r.width) continue;
    if (r.width < 44 || r.height < 44) bad.push((el.id || el.className || el.tagName) + ' ' + Math.round(r.width) + 'x' + Math.round(r.height));
  }
  return bad;
}"""

OFFSCREEN_JS = """(root) => {
  const W = innerWidth, bad = [];
  for (const el of document.querySelectorAll(root + ' *')) {
    const s = getComputedStyle(el); if (s.display === 'none' || el.closest('[hidden]')) continue;
    let clipped = false;                                      // inside its own scroll box (logs, code, chips row)
    for (let a = el.parentElement; a && a !== document.body; a = a.parentElement) {
      if (/(auto|scroll|hidden|clip)/.test(getComputedStyle(a).overflowX) && a.matches(root + ' *')) { clipped = true; break; }
    }
    if (clipped) continue;
    const r = el.getBoundingClientRect(); if (!r.width) continue;
    if (r.right > W + 1 || r.left < -1) bad.push((el.id || el.className || el.tagName) + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
  }
  return { scroll: document.documentElement.scrollWidth, bodyScroll: document.body.scrollWidth, width: W, bad: bad.slice(0, 6) };
}"""


def _settled(page, sel):
    """Wait until `sel` is shown and its opening animation has finished. Sizes measured
    mid-animation go through the transform maths and come out a hair off (43.999px)."""
    page.wait_for_function("""s => { const el = document.querySelector(s);
      return el && !el.hidden && el.getAnimations().every(a => a.playState !== 'running'); }""", arg=sel)


def _no_overlap(boxes):
    for i, (na, a) in enumerate(boxes):
        for nb, b in boxes[i + 1:]:
            if a["x"] < b["x"] + b["width"] - 1 and b["x"] < a["x"] + a["width"] - 1 and \
               a["y"] < b["y"] + b["height"] - 1 and b["y"] < a["y"] + a["height"] - 1:
                return (na, a, nb, b)
    return None


# --- layout -------------------------------------------------------------------------


@pytest.mark.parametrize("w,h", PHONES + LANDSCAPE + LARGE)
def test_shell_only_on_phones_and_never_scrolls_sideways(browser, base_url, auth_state, w, h):
    phone = (w, h) in PHONES + LANDSCAPE
    page = _phone(browser, base_url, auth_state, w, h, mobile=phone)
    shown = page.locator("#mApp").is_visible()
    dash = page.locator(".dashboard").is_visible()
    r = page.evaluate(OFFSCREEN_JS, "#mApp" if phone else ".dashboard")
    page.context.close()
    assert shown is phone and dash is not phone, (shown, dash)
    assert r["scroll"] <= r["width"] and r["bodyScroll"] <= r["width"], r
    assert r["bad"] == [], r


@pytest.mark.parametrize("w,h", PHONES + LANDSCAPE)
def test_home_frame_targets_and_no_overlap(browser, base_url, auth_state, w, h):
    page = _phone(browser, base_url, auth_state, w, h)
    small = page.evaluate(SMALL_TARGETS_JS, "#mApp")
    top, main, tabs = _box(page, ".m-top"), _box(page, ".m-main"), _box(page, ".m-tabbar")
    parts = [(s, _box(page, s)) for s in (".m-hero", ".m-hello", ".m-composer", ".m-sec-head", ".m-quick")]
    if w > h:   # landscape: hero sits beside the rest
        parts = [p for p in parts if p[0] != ".m-hero"]
    fonts = page.evaluate("[...document.querySelectorAll('#mApp .m-qcard span:last-child, #mApp .m-tab span:last-child')].map(e => parseFloat(getComputedStyle(e).fontSize))")
    page.context.close()
    assert small == [], small
    assert top["y"] >= 0 and top["y"] + top["height"] <= main["y"] + 1
    assert main["y"] + main["height"] <= tabs["y"] + 1
    assert abs(tabs["y"] + tabs["height"] - h) <= 1, tabs                     # tab bar on the bottom edge
    assert _no_overlap(parts) is None, _no_overlap(parts)
    assert min(fonts) >= 11, fonts


def test_viewport_allows_zoom_and_uses_safe_areas(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state)
    meta = page.get_attribute("meta[name=viewport]", "content")
    css = page.evaluate("[...document.styleSheets].flatMap(s => { try { return [...s.cssRules].map(r => r.cssText); } catch (e) { return []; } }).join(' ')")
    page.context.close()
    assert "user-scalable=no" not in meta and "maximum-scale" not in meta, meta
    assert "viewport-fit=cover" in meta
    for side in ("top", "bottom", "left", "right"):
        assert f"safe-area-inset-{side}" in css, side
    assert "100dvh" in css


# --- navigation ---------------------------------------------------------------------


def test_bottom_tabs_switch_screens_and_maps_back_returns(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state)
    cur = lambda: page.evaluate("[document.documentElement.dataset.mscreen, document.querySelector('.m-tab[aria-current=page]').id]")  # noqa: E731
    assert cur() == ["home", "mNavHome"]
    page.click("#mNavChat")
    assert cur() == ["chat", "mNavChat"] and page.locator("#mChatInput").is_visible()
    page.click("#mNavApps")
    assert cur() == ["apps", "mNavApps"] and page.locator(".m-apps-grid").is_visible()
    page.click("#mNavMaps")
    page.wait_for_function("!mapsWin.hidden && !!mapsWin.dataset.engine")
    win = _box(page, "#mapsWin")
    assert win["x"] <= 1 and win["y"] <= 1 and win["width"] >= 389 and win["height"] >= 843
    assert page.evaluate("document.querySelector('.m-tab[aria-current=page]').id") == "mNavMaps"
    page.click("#mpBack")
    assert page.locator("#mapsWin").is_hidden()
    assert cur() == ["apps", "mNavApps"]
    page.click("#mNavHome")
    assert cur() == ["home", "mNavHome"]
    page.context.close()


def test_home_command_opens_chat_with_reply(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state, run_reply="Namaste! Main SARA hoon.")
    page.fill("#mCmd", "hello sara")
    page.press("#mCmd", "Enter")
    page.wait_for_selector("#mMsgs .m-msg.sara:not(.typing) .m-bubble", timeout=10000)
    r = page.evaluate("({screen: document.documentElement.dataset.mscreen, user: document.querySelector('#mMsgs .m-msg.user .m-bubble').textContent, sara: document.querySelector('#mMsgs .m-msg.sara:not(.typing) .m-bubble').textContent, empty: document.getElementById('mChatEmpty').hidden})")
    page.context.close()
    assert r == {"screen": "chat", "user": "hello sara", "sara": "Namaste! Main SARA hoon.", "empty": True}, r


# --- chat ---------------------------------------------------------------------------


def test_chat_markdown_code_and_html_is_escaped(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state, 360, 800, run_reply=MD_REPLY)
    page.click("#mNavChat")
    page.fill("#mChatInput", "<img src=x onerror=window.__xss=1> mausam")
    page.press("#mChatInput", "Enter")
    page.wait_for_selector("#mMsgs .m-msg.sara:not(.typing) pre code", timeout=10000)
    r = page.evaluate("""() => { const s = document.querySelector('#mMsgs .m-msg.sara:not(.typing) .m-bubble'), u = document.querySelector('#mMsgs .m-msg.user .m-bubble');
      return { strong: s.querySelector('strong').textContent, lis: s.querySelectorAll('li').length, code: s.querySelector('pre code').textContent,
               inline: s.querySelector('p code').textContent, scripts: s.querySelectorAll('script').length, imgs: document.querySelectorAll('#mMsgs img').length,
               user: u.textContent, xss: window.__xss || 0, input: document.getElementById('mChatInput').value }; }""")
    bar, tabs = _box(page, "#mChatForm"), _box(page, ".m-tabbar")
    page.context.close()
    assert r["strong"] == "Patna" and r["lis"] == 2 and r["code"] == "print('hi')" and r["inline"] == "code()", r
    assert r["scripts"] == 0 and r["imgs"] == 0 and r["xss"] == 0, r
    assert r["user"].startswith("<img src=x") and r["input"] == ""
    assert bar["y"] + bar["height"] <= tabs["y"] + 1                           # composer sits above the tabs


def test_chat_persists_in_session_and_clears(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state, run_reply="ok")
    page.click("#mNavChat")
    page.fill("#mChatInput", "first")
    page.press("#mChatInput", "Enter")
    page.wait_for_selector("#mMsgs .m-msg.sara:not(.typing)", timeout=10000)
    page.reload()
    page.wait_for_function("document.readyState === 'complete' && !!window.saraApp")
    page.click("#mNavChat")
    kept = page.locator("#mMsgs .m-msg").count()
    page.click("#mChatClear")
    left = page.locator("#mMsgs .m-msg").count()
    empty = page.locator("#mChatEmpty").is_visible()
    page.context.close()
    assert kept == 2 and left == 0 and empty


def test_virtual_keyboard_shrinks_shell_and_hides_tabs(browser, base_url, auth_state):
    # Headless browsers have no on-screen keyboard: fake the visual viewport the way
    # iOS/Android report it (height drops by the keyboard) and check the response.
    fake_vv = QUIET_MIC + """
      const vv = new EventTarget(); vv.offsetTop = 0; vv.scale = 1;
      Object.defineProperty(vv, 'height', { get: () => window.__vvH || innerHeight });
      Object.defineProperty(vv, 'width', { get: () => innerWidth });
      Object.defineProperty(window, 'visualViewport', { value: vv, configurable: true }); window.__vv = vv;"""
    page = _phone(browser, base_url, auth_state, init_js=fake_vv)
    page.click("#mNavChat")
    page.focus("#mChatInput")
    page.evaluate("__vvH = 480; __vv.dispatchEvent(new Event('resize'))")
    page.wait_for_function("getComputedStyle(document.querySelector('.m-tabbar')).display === 'none'")
    kb = page.evaluate("document.documentElement.classList.contains('m-kb')")
    tabs_hidden = page.locator(".m-tabbar").is_hidden()
    bar = _box(page, "#mChatForm")
    page.evaluate("document.activeElement.blur(); __vvH = 0; __vv.dispatchEvent(new Event('resize'))")
    page.wait_for_function("getComputedStyle(document.querySelector('.m-tabbar')).display !== 'none'")
    after = page.evaluate("document.documentElement.classList.contains('m-kb')")
    page.context.close()
    assert kb and tabs_hidden
    assert bar["y"] + bar["height"] <= 481, bar                               # input stays above the keyboard
    assert not after


# --- voice --------------------------------------------------------------------------


def test_mic_buttons_drive_existing_voice_engine(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state, init_js=VOICE_STUB, run_reply="Theek hai")
    page.evaluate("document.querySelector('#voiceOverlay') && 0")
    page.click("#mHomeMic")
    page.wait_for_function("document.getElementById('mOrb').dataset.state === 'listening'", timeout=5000)
    r = page.evaluate("({starts: window.__recStarts, pressed: mHomeMic.getAttribute('aria-pressed'), label: mOrbState.textContent})")
    assert r == {"starts": 1, "pressed": "true", "label": "Listening…"}, r
    page.evaluate("__rec.onresult({ results: [[{ transcript: 'aaj ka mausam' }]] }); __rec.onend && __rec.onend();")
    page.wait_for_selector("#mMsgs .m-msg.user", timeout=5000)
    said = page.locator("#mMsgs .m-msg.user .m-bubble").first.text_content()
    screen = page.evaluate("document.documentElement.dataset.mscreen")
    mic_box = _box(page, "#mChatMic")
    page.context.close()
    assert said == "aaj ka mausam" and screen == "chat"
    assert mic_box["width"] >= 44 and mic_box["height"] >= 44


# --- settings, apps and sheets ------------------------------------------------------


def test_settings_sheet_holds_existing_controls(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state)
    page.click("#mTopSettings")
    _settled(page, "#mSheetSettings")
    sheet = page.locator("#mSheetSettings")
    assert sheet.is_visible()
    for sel in ("#voiceToggle", "#themeToggle", "#autoMicToggle", "#mapsBtn", "#langSelect", "#replyLangSelect", "#mSetProfile", "a[href='/logout']"):
        assert page.locator("#mSheetSettings " + sel).is_visible(), sel
    small = page.evaluate(SMALL_TARGETS_JS, "#mSheetSettings")
    cloud = page.locator("#mCloudInfo").text_content()
    page.select_option("#replyLangSelect", "en")
    pref = page.evaluate("document.getElementById('replyLangSelect').value")
    page.keyboard.press("Escape")
    hidden_esc = sheet.is_hidden()
    page.click("#mTopSettings")
    page.click("#mSheetSettings [data-msheet-close]")
    hidden_back = sheet.is_hidden()
    page.context.close()
    assert small == [], small
    assert "Cloud mode" in cloud and pref == "en" and hidden_esc and hidden_back


def test_phone_follows_light_and_dark_theme(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state)
    bg = lambda sel: page.evaluate(f"getComputedStyle(document.querySelector('{sel}')).backgroundColor")  # noqa: E731
    lum = lambda c: sum(int(x) for x in c[c.index("(") + 1:c.index(")")].split(",")[:3]) / 3  # noqa: E731
    dark_tabs = lum(bg(".m-tabbar"))
    page.click("#mTopSettings")
    page.click("#mSheetSettings #themeToggle")                        # the existing theme button
    page.wait_for_function("document.documentElement.dataset.theme === 'light'")
    theme = page.evaluate("[document.documentElement.dataset.theme, localStorage.getItem('theme')]")
    light = {s: lum(bg(s)) for s in (".m-tabbar", "#mSheetSettings", ".m-top")}
    page.click("#mSheetSettings [data-msheet-close]")
    page.click("#mNavMaps")
    page.wait_for_function("!mapsWin.hidden && !!mapsWin.dataset.engine")
    maps_light = lum(bg("#mapsWin"))
    text = page.evaluate("getComputedStyle(document.querySelector('#mpTrip')).color")
    page.click("#mpBack")
    page.click("#mNavApps")
    page.click("#mScreenApps [data-app=calc]")
    calc = lum(bg("#calcWin"))                                         # tool windows keep their dark design
    page.click("#calcWin .tw-x")
    page.reload()
    page.wait_for_function("document.readyState === 'complete' && !!window.saraApp")
    kept = page.evaluate("document.documentElement.dataset.theme")
    page.context.close()
    assert dark_tabs < 60 and theme == ["light", "light"], (dark_tabs, theme)
    assert all(v > 200 for v in light.values()), light
    assert maps_light > 200 and lum(text) < 80, (maps_light, text)
    assert calc < 40 and kept == "light"


@pytest.mark.parametrize("app,win", [("quran", "#quranWin"), ("radio", "#radioWin"), ("skills", "#skillsWin"),
                                     ("notes", "#noteWin"), ("calc", "#calcWin")])
def test_apps_open_tool_windows_full_screen(browser, base_url, auth_state, app, win):
    page = _phone(browser, base_url, auth_state, 360, 800)
    page.click("#mNavApps")
    page.click(f"#mScreenApps [data-app={app}]")
    # Open, and its opening animation finished (it scales the window while it runs).
    page.wait_for_function("""w => { const el = document.querySelector(w);
      return el && !el.hidden && el.getAnimations().every(a => a.playState !== 'running'); }""", arg=win)
    box = _box(page, win)
    close = _box(page, win + " .tw-x")
    sw = page.evaluate("document.documentElement.scrollWidth")
    page.click(win + " .tw-x")
    page.wait_for_selector(win, state="hidden")
    closed = page.locator(win).is_hidden()
    page.context.close()
    assert box["x"] <= 1 and box["y"] <= 1 and box["width"] >= 359 and box["height"] >= 799, box
    assert close["width"] >= 44 and close["height"] >= 44, close
    assert sw <= 360 and closed


def test_skills_examples_use_the_chat_on_phones(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state, run_reply="Taj Mahal Shah Jahan ne banwaya.")
    page.click("#mQuick [data-app=skills]")
    page.wait_for_selector("#skillsGrid .sk-ex > *", timeout=10000)
    page.locator("#skillsGrid .sk-ex > *").first.click()
    page.wait_for_selector("#mMsgs .m-msg.sara:not(.typing)", timeout=10000)
    r = page.evaluate("({ skills: document.getElementById('skillsWin').hidden, screen: document.documentElement.dataset.mscreen, user: document.querySelector('#mMsgs .m-msg.user .m-bubble').textContent })")
    page.context.close()
    assert r["skills"] is True and r["screen"] == "chat" and r["user"], r


# Camera is not a sheet any more: the Apps card opens the visible Smart Camera workspace
# (covered by test_apps_camera_card_opens_visible_workspace in test_friend_camera_e2e.py).
@pytest.mark.parametrize("app,sheet,inner", [("news", "#mSheetNews", ".news-group"), ("logs", "#mSheetLogs", ".log-panel")])
def test_apps_open_sheets_with_original_panels(browser, base_url, auth_state, app, sheet, inner):
    page = _phone(browser, base_url, auth_state, 360, 800)
    page.click("#mNavApps")
    page.click(f"#mScreenApps [data-app={app}]")
    _settled(page, sheet)
    vis = page.locator(f"{sheet} {inner}").is_visible()
    r = page.evaluate(OFFSCREEN_JS, sheet)
    page.click(f"{sheet} [data-msheet-close]")
    gone = page.locator(sheet).is_hidden()
    page.context.close()
    assert vis and gone
    assert r["bad"] == [] and r["scroll"] <= 360, r


@pytest.mark.parametrize("app,said", [("weather", "Aaj ka mausam kaisa hai?"), ("stocks", "Nifty aur Sensex ka bhav batao")])
def test_weather_and_stocks_run_through_chat(browser, base_url, auth_state, app, said):
    page = _phone(browser, base_url, auth_state, run_reply="done")
    page.click(f"#mQuick [data-app={app}]")
    page.wait_for_selector("#mMsgs .m-msg.sara:not(.typing)", timeout=10000)
    user = page.locator("#mMsgs .m-msg.user .m-bubble").last.text_content()
    page.context.close()
    assert user == said


# --- maps ---------------------------------------------------------------------------


def test_maps_screen_route_distance_and_locate(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state, 375, 667)
    # Same approach as test_location_permission_denied: a deterministic position.
    page.evaluate("() => { navigator.geolocation.getCurrentPosition = (ok) => ok({ coords: { latitude: 28.57, longitude: 77.32, accuracy: 20 } }); }")
    page.click("#mNavMaps")
    page.fill("#mpFrom", "Noida")
    page.fill("#mpTo", "Patna")
    page.click("#mpGo")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=20000)
    route = page.locator("#mpRoutes .mp-route").first.text_content()
    nav_enabled = page.locator("#mpNav").is_enabled()
    boxes = [(s, _box(page, s)) for s in ("#mpForm", "#mpModes", "#mpMap", "#mpInfo", "#mpBack")]
    hidden_close = page.locator("#mpClose").is_hidden()
    page.click("#mpLocFab")
    page.wait_for_function("document.getElementById('mpTrip').textContent.includes('You are here')", timeout=10000)
    page.context.close()
    assert "993 km" in route and "11 h 21 min" in route and nav_enabled and hidden_close
    assert boxes[2][1]["height"] >= 150, boxes[2]
    assert _no_overlap([b for b in boxes if b[0] in ("#mpForm", "#mpModes", "#mpBack")]) is None


def test_orientation_change_keeps_shell_and_closed_map_hidden(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state, run_reply="ok")
    page.click("#mNavChat")
    page.fill("#mChatInput", "rotate test")
    page.press("#mChatInput", "Enter")
    page.wait_for_selector("#mMsgs .m-msg.sara:not(.typing)", timeout=10000)
    for w, h in ((844, 390), (390, 844), (932, 430)):
        page.set_viewport_size({"width": w, "height": h})
        # The shell sizes itself from --m-vvh, set by the async visualViewport "resize" event,
        # which can land after innerWidth/innerHeight change. Wait for that signal, then measure.
        page.wait_for_function("([w, h]) => innerWidth === w && innerHeight === h && "
                               "getComputedStyle(document.documentElement).getPropertyValue('--m-vvh').trim() === h + 'px'", arg=[w, h])
        r = page.evaluate("({app: getComputedStyle(mApp).display, map: getComputedStyle(mapsWin).display, screen: document.documentElement.dataset.mscreen, msgs: document.querySelectorAll('#mMsgs .m-msg').length, sw: document.documentElement.scrollWidth})")
        tabs = _box(page, ".m-tabbar")
        assert r["app"] == "flex" and r["map"] == "none", (w, r)               # regression: map stayed open in landscape
        assert r["screen"] == "chat" and r["msgs"] == 2 and r["sw"] <= w, (w, r)
        assert abs(tabs["y"] + tabs["height"] - h) <= 1, (w, tabs)
    page.context.close()


# --- wider screens & login ----------------------------------------------------------


def test_leaving_phone_size_restores_desktop_panels(browser, base_url, auth_state):
    page = _phone(browser, base_url, auth_state, 390, 844)
    assert page.locator("#mCameraSlot #feedPanel").count() == 1
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_function("innerWidth === 1440 && getComputedStyle(mApp).display === 'none'")
    r = page.evaluate("""({ app: getComputedStyle(mApp).display, feed: !!document.querySelector('#mainPanel #feedPanel'),
      media: !!document.querySelector('.main-area #mediaPlayer'), news: !!document.querySelector('#controlsPanel .news-group'),
      logs: !!document.querySelector('.main-area .log-panel'), detect: !!document.querySelector('.main-area #detectBox'),
      actions: !!document.querySelector('#headerPanel .header-actions'), screen: document.documentElement.dataset.mscreen || null })""")
    page.context.close()
    assert r == {"app": "none", "feed": True, "media": True, "news": True, "logs": True, "detect": True,
                 "actions": True, "screen": None}, r


@pytest.mark.parametrize("w,h", LARGE)
def test_desktop_and_tablet_keep_original_ui(browser, base_url, auth_state, w, h):
    page = _phone(browser, base_url, auth_state, w, h, mobile=False)
    page.evaluate("window.mapsBox.open()")
    page.wait_for_function("!mapsWin.hidden && !!mapsWin.dataset.engine")
    r = page.evaluate("""({ app: getComputedStyle(mApp).display, sheets: [...document.querySelectorAll('.m-sheet')].map(s => getComputedStyle(s).display),
      back: getComputedStyle(mpBack).display, fab: getComputedStyle(mpLocFab).display, close: getComputedStyle(mpClose).display,
      dash: getComputedStyle(document.querySelector('.dashboard')).display })""")
    page.context.close()
    assert r["app"] == "none" and set(r["sheets"]) == {"none"} and r["back"] == "none" and r["fab"] == "none"
    assert r["close"] != "none" and r["dash"] != "none"


@pytest.mark.parametrize("w,h", [(390, 844), (360, 800), (844, 390)])
def test_login_on_phone(browser, base_url, w, h):
    ctx = browser.new_context(viewport={"width": w, "height": h}, has_touch=True)
    page = ctx.new_page()
    page.goto(base_url + "/login")
    r = page.evaluate("""({ sw: document.documentElement.scrollWidth, inp: document.querySelector('input[name=pin]').getBoundingClientRect().height,
      btn: document.querySelector('button[type=submit]').getBoundingClientRect(), fs: parseFloat(getComputedStyle(document.querySelector('input[name=pin]')).fontSize) })""")
    assert r["sw"] <= w and r["inp"] >= 44 and r["btn"]["height"] >= 44 and r["fs"] >= 16, r
    assert r["btn"]["y"] + r["btn"]["height"] <= h, r                       # unlock button visible without scrolling
    if w == 390:   # one wrong attempt per engine (stays far below the lockout)
        page.fill("input[name=pin]", "wrong-pin-000")
        page.click("button[type=submit]")
        assert "Wrong PIN" in page.locator(".err").text_content()
    page.fill("input[name=pin]", PIN)
    page.click("button[type=submit]")
    page.wait_for_url("**/sara")
    page.wait_for_function("document.readyState === 'complete' && getComputedStyle(mApp).display !== 'none'")
    shell = page.locator("#mApp").is_visible() or page.locator("#onboardOverlay").is_visible()
    ctx.close()
    assert shell
