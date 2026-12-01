"""Real-browser regression tests (Playwright) for the responsive layout and the
Maps window, on Chromium and WebKit (Safari's engine).

Opt-in, because they need Playwright and a browser:

    pip install playwright pytest httpx && python -m playwright install webkit
    SARA_E2E=1 pytest tests/e2e -q

A real cloud-mode server is started with a test PIN. Network edges are stubbed
for determinism: map tiles, /maps/route (a canned Noida -> Patna result) and
the Google Maps JavaScript API (a small stub that records what SARA asks of
it), so no Google key or quota is used.
"""

from __future__ import annotations

import json
import os
import socket
import threading
import time

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
sync_api = pytest.importorskip("playwright.sync_api")

PIN = "e2e-pin-482"
FAKE_GOOGLE_KEY = "AIza" + "E2eTestKeyNotReal_0123456789abcdefgh"[:35]   # 39 chars, like a real key
ENV = {"SARA_MODE": "cloud", "SARA_PIN": PIN, "SARA_SECRET_KEY": "e2e-cookie-key",
       "SARA_RATE_LIMIT": "100000", "SARA_HEAVY_RATE_LIMIT": "100000", "SARA_AI_DAILY_LIMIT": "0",
       "SARA_GOOGLE_MAPS_DAILY_LIMIT": "1000"}

ROUTE = {
    "ok": True, "status": "ok", "mode": "driving", "origin": "Noida", "destination": "Patna",
    "source": {"label": "Noida", "lat": 28.5706, "lon": 77.3272},
    "target": {"label": "Patna", "lat": 25.6093, "lon": 85.1235},
    "routes": [
        {"distance_m": 993200, "duration_s": 40860,
         "geometry": [[28.5706, 77.3272], [27.18, 78.01], [26.45, 80.33], [25.6093, 85.1235]]},
        {"distance_m": 1021400, "duration_s": 41280,
         "geometry": [[28.5706, 77.3272], [27.9, 79.9], [26.8, 82.2], [25.6093, 85.1235]]},
    ],
    "google_url": "https://www.google.com/maps/dir/?api=1&origin=Noida&destination=Patna&travelmode=driving",
    "navigate_url": "https://www.google.com/maps/dir/?api=1&origin=Noida&destination=Patna&travelmode=driving&dir_action=navigate",
    "provider": "osrm", "attribution": "© OpenStreetMap contributors",
}

GOOGLE_STUB = """
(function () {
  const calls = window.__gcalls = { maps: [], markers: 0, lines: 0, fits: 0, key: null };
  class LatLngBounds { constructor() { this.n = 0; } extend() { this.n++; return this; } }
  class Overlay { setMap(m) { this.map = m; } addListener() { return { remove() {} }; } }
  class Map {
    constructor(el, opts) { calls.maps.push(opts); el.setAttribute("data-gmap-stub", "1"); el.style.background = "#a6d1ff"; }
    fitBounds(b) { calls.fits++; calls.lastFit = b.n; } setCenter() {} setZoom() {}
  }
  class Marker extends Overlay { constructor(o) { super(); calls.markers++; } }
  class Polyline extends Overlay { constructor(o) { super(); calls.lines++; } }
  window.google = { maps: { Map, Marker, Polyline, LatLngBounds, SymbolPath: { CIRCLE: 0 },
    MapTypeControlStyle: { DROPDOWN_MENU: 2 },
    importLibrary: async (n) => (n === "maps" ? { Map, Polyline } : { Marker }) } };
  const src = new URL(document.currentScript.src);
  calls.key = src.searchParams.get("key");
  setTimeout(() => {
    window[src.searchParams.get("callback")]();
    if (window.__stubAuthFail) setTimeout(() => window.gm_authFailure(), 30);
  }, 10);
})();
"""
# Deterministic defaults for every page (tests can override both via init_js):
# * WebKit's test build ships a fake speech recognizer that "hears" "Test"; with Auto
#   Mic on, every page sent "Test" to /run over and over, and each one emitted a
#   server event that other tests' pages then received.
# * Geolocation reports "permission not granted", like a browser before the user allows it.
DEFAULT_INIT = """
class SaraQuietMic { start() {} stop() {} abort() {} }
window.SpeechRecognition = SaraQuietMic; window.webkitSpeechRecognition = SaraQuietMic;
Object.defineProperty(navigator, 'geolocation', { configurable: true, value: {
  getCurrentPosition(ok, err) { setTimeout(() => err && err({ code: 1, message: 'User denied Geolocation' }), 0); },
  watchPosition(ok, err) { setTimeout(() => err && err({ code: 1, message: 'User denied Geolocation' }), 0); return 0; },
  clearWatch() {} } });
"""
PNG_1PX = bytes.fromhex("89504e470d0a1a0a0000000d4948445200000001000000010806000000"
                        "1f15c4890000000d4944415478da63f8cfc0f01f0005000201a1f3a5c50000000049454e44ae426082")


# --- live server --------------------------------------------------------------------


@pytest.fixture(scope="module")
def base_url():
    saved = {k: os.environ.get(k) for k in [*ENV, "GOOGLE_MAPS_API_KEY"]}
    os.environ.update(ENV)
    os.environ.pop("GOOGLE_MAPS_API_KEY", None)
    import importlib

    import uvicorn

    from my_python_project import server as srv

    # The server runs inside pytest, so a module the server first imports from a worker
    # thread goes through pytest's assertion-rewrite import hook, which isn't thread-safe:
    # two requests importing the same module at once can deadlock on the import lock.
    # Import the server's lazily-loaded modules here, on the main thread, first.
    for mod in ("ac", "bluetooth", "notes", "routing", "skills", "radio", "quran", "media", "friend",
                "captures_mail", "inbox", "backend_log", "schedule", "web", "profile_lookup", "news",
                "neural_tts", "geo", "article", "ai", "actions"):
        try:
            importlib.import_module("my_python_project." + mod)
        except Exception:  # noqa: BLE001  (optional extras may be missing)
            pass
    app = srv.create_app()
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(100):
        if server.started:
            break
        time.sleep(0.05)
    yield f"http://localhost:{port}"
    server.should_exit = True
    t.join(5)
    for k, v in saved.items():
        if v is None:
            os.environ.pop(k, None)
        else:
            os.environ[k] = v


@pytest.fixture(scope="module")
def pw():
    with sync_api.sync_playwright() as p:
        yield p


def _launch(pw, name):
    try:
        if name == "chromium":
            try:
                return pw.chromium.launch(channel="chrome")
            except Exception:  # noqa: BLE001
                return pw.chromium.launch()
        return pw.webkit.launch()
    except Exception as e:  # noqa: BLE001
        pytest.skip(f"{name} not available: {e}")


@pytest.fixture(scope="module", params=["chromium", "webkit"])
def browser(request, pw):
    b = _launch(pw, request.param)
    b.engine_name = request.param
    yield b
    b.close()


@pytest.fixture(scope="module")
def auth_state(browser, base_url):
    ctx = browser.new_context()
    page = ctx.new_page()
    page.goto(base_url + "/login")
    page.fill("input[name=pin]", PIN)
    page.click("button[type=submit]")
    page.wait_for_url("**/sara")
    run_id = page.evaluate("fetch('/session').then(r => r.json()).then(d => d.run_id)")
    state = ctx.storage_state()
    ctx.close()
    return state, run_id


def _page(browser, base_url, auth_state, w, h, *, mobile=None, path="/sara", init_js=""):
    state, run_id = auth_state
    mobile = (w < 768) if mobile is None else mobile
    opts = {"viewport": {"width": w, "height": h}, "storage_state": state, "device_scale_factor": 2,
            "has_touch": mobile}
    if browser.engine_name == "chromium":
        opts["is_mobile"] = mobile
    if mobile:
        opts["user_agent"] = ("Mozilla/5.0 (iPhone; CPU iPhone OS 17_5 like Mac OS X) AppleWebKit/605.1.15 "
                              "(KHTML, like Gecko) Version/17.5 Mobile/15E148 Safari/604.1")
    ctx = browser.new_context(**opts)
    profile = json.dumps({"name": "E2E", "gender": "male", "runId": run_id})
    ctx.add_init_script(f"localStorage.setItem('saraProfile', {json.dumps(profile)})")
    ctx.add_init_script(DEFAULT_INIT)
    if init_js:
        ctx.add_init_script(init_js)
    ctx.route("https://tile.openstreetmap.org/**", lambda r: r.fulfill(body=PNG_1PX, content_type="image/png"))
    ctx.route("https://maps.googleapis.com/**", lambda r: r.fulfill(body=GOOGLE_STUB, content_type="text/javascript"))
    ctx.route("**/maps/route", lambda r: r.fulfill(body=json.dumps(ROUTE), content_type="application/json"))
    ctx.route("**/tts?*", lambda r: r.fulfill(status=503, body=""))
    page = ctx.new_page()
    page.goto(base_url + path)
    # Ready = page loaded and the dashboard script ran (maps + phone shell set up).
    page.wait_for_function("document.readyState === 'complete' && !!window.mapsBox && !!window.saraApp")
    return page


OVERFLOW_JS = """() => {
  const W = innerWidth, bad = [];
  for (const el of document.querySelectorAll('.dashboard button, .dashboard input, .dashboard select, .dashboard .glass-panel')) {
    if (el.closest('[hidden]')) continue;
    const s = getComputedStyle(el); if (s.display === 'none' || s.visibility === 'hidden') continue;
    const r = el.getBoundingClientRect(); if (!r.width) continue;
    if (r.right > W + 1 || r.left < -1) bad.push((el.id || el.className || el.tagName) + ' ' + Math.round(r.left) + '..' + Math.round(r.right));
  }
  return { scroll: document.documentElement.scrollWidth, width: W, bad: bad.slice(0, 5) };
}"""

SIZES = [(320, 640), (360, 800), (375, 667), (390, 844), (414, 896), (430, 932), (768, 1024), (1024, 768), (1440, 900)]


# --- layout -------------------------------------------------------------------------


@pytest.mark.parametrize("w,h", SIZES)
def test_no_horizontal_overflow_or_clipped_controls(browser, base_url, auth_state, w, h):
    page = _page(browser, base_url, auth_state, w, h)
    r = page.evaluate(OVERFLOW_JS)
    page.context.close()
    assert r["scroll"] <= r["width"], r
    assert r["bad"] == [], r


# Tablets keep the header + slide-out menu; phones use the app shell (test_mobile_app_e2e.py).
@pytest.mark.parametrize("w,h", [(768, 1024), (820, 1180), (900, 1200)])
def test_mobile_header_and_menu(browser, base_url, auth_state, w, h):
    page = _page(browser, base_url, auth_state, w, h)
    for bid in ("mMenuBtn", "mSettingsBtn"):
        box = page.locator("#" + bid).bounding_box()
        assert box and box["width"] >= 44 and box["height"] >= 44, (bid, box)
    assert page.locator(".header .status-indicator").is_visible()
    assert page.locator("#mNav #mapsBtn").count() == 1           # toolbar moved into the menu
    page.click("#mMenuBtn")
    assert page.locator("#mNav").is_visible()
    heights = page.eval_on_selector_all(".m-nav-list button", "els => els.map(e => e.getBoundingClientRect().height)")
    assert len(heights) == 10 and min(heights) >= 44, heights
    page.keyboard.press("Escape")
    assert page.locator("#mNav").is_hidden()
    page.click("#mSettingsBtn")
    assert page.locator("#mNav #replyLangSelect").is_visible()
    labels = page.eval_on_selector_all("#mNav .header-actions .btn[data-mlabel]", "els => els.map(e => e.dataset.mlabel)")
    assert "Maps and navigation" in labels and "Theme" in labels and len(labels) >= 10, labels
    z = page.evaluate("[+getComputedStyle(document.getElementById('mNav')).zIndex, +getComputedStyle(document.getElementById('saraCloudNote') || document.body).zIndex || 0]")
    assert z[0] > z[1], z
    page.keyboard.press("Escape")
    page.click("#mMenuBtn")
    page.click(".m-nav-list [data-nav=maps]")
    page.wait_for_function("!mapsWin.hidden && !!mapsWin.dataset.engine")
    win = page.locator("#mapsWin").bounding_box()
    page.context.close()
    # Tablets show the map as a floating window (phones: full screen, see test_mobile_app_e2e.py).
    assert win and win["x"] >= 0 and win["y"] >= 0 and win["x"] + win["width"] <= w + 1 and win["y"] + win["height"] <= h + 1, win


def test_desktop_layout_unchanged(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 1440, 900, mobile=False)
    g = page.evaluate("""() => {
      const b = s => { const r = document.querySelector(s).getBoundingClientRect(); return [Math.round(r.x), Math.round(r.y), Math.round(r.width), Math.round(r.height)]; };
      return { header: b('#headerPanel'), controls: b('#controlsPanel'), feed: b('#feedPanel'),
               actionsInHeader: !!document.querySelector('#headerPanel .header-actions'),
               menuBtn: getComputedStyle(document.getElementById('mMenuBtn')).display,
               navHidden: document.getElementById('mNav').hidden };
    }""")
    page.context.close()
    assert g["actionsInHeader"] and g["menuBtn"] == "none" and g["navHidden"]
    assert g["header"] == [16, 16, 1408, 64], g
    assert g["controls"][2] == 350 and g["controls"][0] == 16, g


def test_resize_moves_toolbar_back(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 390, 844)
    assert page.locator("#mSheetSettings .header-actions").count() == 1     # phone: in the Settings sheet
    page.set_viewport_size({"width": 820, "height": 1180})
    page.wait_for_function("!!document.querySelector('#mNav .header-actions')", timeout=5000)   # tablet: in the menu
    page.set_viewport_size({"width": 1440, "height": 900})
    page.wait_for_function("!!document.querySelector('#headerPanel .header-actions')", timeout=5000)
    back = page.locator("#headerPanel .header-actions").count()
    groups = page.locator("#controlsPanel #langSelect").count()
    page.context.close()
    assert back == 1 and groups == 1


def test_login_page_mobile(browser, base_url):
    ctx = browser.new_context(viewport={"width": 360, "height": 800}, has_touch=True)
    page = ctx.new_page()
    page.goto(base_url + "/login")
    r = page.evaluate("({sw: document.documentElement.scrollWidth, w: innerWidth, "
                      "fs: parseFloat(getComputedStyle(document.querySelector('input[name=pin]')).fontSize), "
                      "ml: document.querySelector('input[name=pin]').getAttribute('minlength')})")
    ctx.close()
    assert r["sw"] <= r["w"] and r["fs"] >= 16 and r["ml"] == "6"


def test_long_chat_response_wraps(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 360, 800)
    page.click("#mNavChat")
    page.evaluate("window.saraChatHook('reply', 'A'.repeat(4000) + ' ' + 'long words '.repeat(400))")
    r = page.evaluate("(() => { const e = document.querySelector('#mMsgs .m-msg.sara:last-child .m-bubble').getBoundingClientRect(); "
                      "return {sw: document.documentElement.scrollWidth, w: innerWidth, right: e.right}; })()")
    page.context.close()
    assert r["sw"] <= r["w"] and r["right"] <= r["w"] + 1


def test_inputs_do_not_trigger_ios_zoom(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 390, 844)
    sizes = page.evaluate("['mCmd', 'mChatInput', 'mpTo', 'mpFrom'].map(id => parseFloat(getComputedStyle(document.getElementById(id)).fontSize))")
    page.context.close()
    assert min(sizes) >= 16, sizes


# --- maps ---------------------------------------------------------------------------


def _type_command(page, text):
    sel = "#mCmd" if page.locator("#mCmd").is_visible() else "#cmdInput"   # phone composer or desktop input
    page.fill(sel, text)
    page.press(sel, "Enter")


def _overlaps(boxes):
    for i, a in enumerate(boxes):
        for b in boxes[i + 1:]:
            if a["x"] < b["x"] + b["width"] - 1 and b["x"] < a["x"] + a["width"] - 1 and \
               a["y"] < b["y"] + b["height"] - 1 and b["y"] < a["y"] + a["height"] - 1:
                return True
    return False


@pytest.mark.parametrize("w,h", [(360, 800), (390, 844), (430, 932)])
def test_voice_command_opens_fullscreen_map_on_phone(browser, base_url, auth_state, w, h):
    os.environ.pop("GOOGLE_MAPS_API_KEY", None)
    page = _page(browser, base_url, auth_state, w, h)
    _type_command(page, "Mujhe Noida se Patna jana hai")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=20000)
    page.wait_for_function("document.querySelectorAll('#mpMap .mp-pin').length === 2")
    win = page.locator("#mapsWin").bounding_box()
    mp = page.locator("#mpMap").bounding_box()
    btns = [page.locator(s).bounding_box() for s in ("#mpGoogle", "#mpNav", "#mpBack", "#mpLocFab")]
    pins = page.eval_on_selector_all("#mpMap .mp-pin", "els => els.map(e => e.getBoundingClientRect())")
    info = page.evaluate("({from: mpFrom.value, to: mpTo.value, routes: [...document.querySelectorAll('#mpRoutes .mp-route')].map(b => b.textContent), engine: mapsWin.dataset.engine, nav: mpNav.dataset.url})")
    page.context.close()
    assert win["width"] >= w - 1 and win["height"] >= h - 1
    assert mp["height"] >= 200 and mp["width"] >= w - 2, mp
    assert all(b and b["height"] >= 44 and b["y"] + b["height"] <= h + 1 for b in btns), btns
    assert not _overlaps(btns)
    assert info["from"] == "Noida" and info["to"] == "Patna" and info["engine"] == "osm"
    assert "993 km" in info["routes"][0] and "11 h 21 min" in info["routes"][0]
    assert info["nav"].endswith("dir_action=navigate")
    assert len(pins) == 2 and all(mp["x"] - 1 <= p["x"] <= mp["x"] + mp["width"] and mp["y"] - 1 <= p["y"] <= mp["y"] + mp["height"] for p in pins), pins


def test_landscape_map_layout_and_orientation_change(browser, base_url, auth_state):
    os.environ.pop("GOOGLE_MAPS_API_KEY", None)
    page = _page(browser, base_url, auth_state, 390, 844, path="/sara#maps?from=Noida&to=Patna&mode=driving")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=20000)
    page.set_viewport_size({"width": 844, "height": 390})        # rotate to landscape
    # The map re-fits after rotation (debounced): wait until it has the landscape size
    # and both pins are back inside it.
    page.wait_for_function("""() => { const m = mpMap.getBoundingClientRect(), pins = [...document.querySelectorAll('#mpMap .mp-pin')];
      return innerWidth === 844 && m.width >= 400 && pins.length === 2 &&
        pins.every(p => { const r = p.getBoundingClientRect(); return r.x >= m.x - 1 && r.x <= m.x + m.width; }); }""")
    mp = page.locator("#mpMap").bounding_box()
    btns = [page.locator(s).bounding_box() for s in ("#mpGoogle", "#mpNav", "#mpBack", "#mpLocFab")]
    pins = page.eval_on_selector_all("#mpMap .mp-pin", "els => els.map(e => e.getBoundingClientRect())")
    sw = page.evaluate("document.documentElement.scrollWidth")
    page.context.close()
    assert mp["width"] >= 400 and mp["height"] >= 250, mp
    assert not _overlaps(btns) and all(b["x"] + b["width"] <= 845 for b in btns)
    assert all(b["y"] >= 0 and b["y"] + b["height"] <= 391 and b["height"] >= 44 for b in btns), btns   # visible, no scrolling
    assert sw <= 844
    assert len(pins) == 2 and all(mp["x"] - 1 <= p["x"] <= mp["x"] + mp["width"] for p in pins), (mp, pins)


def test_location_permission_denied(browser, base_url, auth_state):
    page = _page(browser, base_url, auth_state, 390, 844)
    page.evaluate("window.mapsBox.open()")
    page.wait_for_function("!mapsWin.hidden && !!mapsWin.dataset.engine")
    page.evaluate("() => { navigator.geolocation.getCurrentPosition = (ok, err) => err({code: 1, message: 'denied'}); }")
    page.click("#mpLocate")
    page.wait_for_function("mpStatus.textContent.includes('denied')")
    status = page.locator("#mpStatus").text_content()
    page.context.close()
    assert "denied" in status


def test_google_maps_engine(browser, base_url, auth_state):
    os.environ["GOOGLE_MAPS_API_KEY"] = FAKE_GOOGLE_KEY
    try:
        page = _page(browser, base_url, auth_state, 1440, 900, mobile=False,
                     path="/sara#maps?from=Noida&to=Patna&mode=driving")
        page.wait_for_selector("#mpRoutes .mp-route", timeout=20000)
        page.wait_for_function("window.__gcalls && window.__gcalls.fits >= 1 && window.__gcalls.lines >= 3")
        calls = page.evaluate("window.__gcalls")
        engine = page.evaluate("mapsWin.dataset.engine")
        page.context.close()
    finally:
        os.environ.pop("GOOGLE_MAPS_API_KEY", None)
    assert engine == "google" and calls["key"] == FAKE_GOOGLE_KEY
    opts = calls["maps"][0]
    assert set(opts["mapTypeControlOptions"]["mapTypeIds"]) >= {"roadmap", "satellite", "terrain"}
    assert opts["zoomControl"] is True and opts["gestureHandling"] == "greedy"
    assert calls["markers"] >= 2 and calls["lines"] >= 3 and calls["fits"] >= 1


def test_google_auth_failure_falls_back_to_osm(browser, base_url, auth_state):
    os.environ["GOOGLE_MAPS_API_KEY"] = FAKE_GOOGLE_KEY
    try:
        # Google "rejects" the key after the map starts (as with a bad key,
        # wrong referrer or no billing): SARA must switch to OpenStreetMap.
        page = _page(browser, base_url, auth_state, 390, 844, path="/sara#maps?from=Noida&to=Patna&mode=driving",
                     init_js="window.__stubAuthFail = true;")
        page.wait_for_function("mapsWin.dataset.engine === 'osm' && document.querySelectorAll('#mpMap .mp-pin').length === 2", timeout=20000)
        status = page.locator("#mpStatus").text_content()
        page.context.close()
    finally:
        os.environ.pop("GOOGLE_MAPS_API_KEY", None)
    assert "Google Maps failed" in status or "OpenStreetMap" in status
