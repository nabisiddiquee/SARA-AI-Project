# Fixtures are imported from the maps module and requested by argument name, which
# ruff reports as F811 (redefinition); that is how shared pytest fixtures work.
# ruff: noqa: F811
"""Real-browser tests (Playwright, Chromium + WebKit) for automatic current
location in Maps, the redesigned map inputs, and the PIN login loader.

    SARA_E2E=1 pytest tests/e2e -q

The browser's geolocation is replaced by small stubs (granted / denied / timeout /
unavailable / invalid / unsupported) and /geo/reverse by a canned address, so no
real location or network lookup is used. This module starts its own server, so
its wrong-PIN attempts don't count against the other modules' login limits.
"""

from __future__ import annotations

import json
import os

import pytest

if not os.environ.get("SARA_E2E"):
    pytest.skip("browser tests: set SARA_E2E=1 to run", allow_module_level=True)
pytest.importorskip("playwright.sync_api")

from test_mobile_maps_e2e import (  # noqa: E402,F401
    PIN,
    ROUTE,
    _page,
    auth_state,
    base_url,
    browser,
    pw,
)

QUIET_MIC = "class R{start(){} stop(){} abort(){}}; window.SpeechRecognition = R; window.webkitSpeechRecognition = R;"
REVERSE = {"ok": True, "short": "Sector 18, Noida", "display": "Sector 18, Noida, Uttar Pradesh, India"}


def geo(kind="ok", delay=300, lat=28.5706, lon=77.3272, acc=18):
    """A navigator.geolocation stub that records calls and options."""
    if kind == "ok":
        act = f"ok({{ coords: {{ latitude: {lat}, longitude: {lon}, accuracy: {acc} }} }})"
    elif kind == "none":
        return QUIET_MIC + "Object.defineProperty(navigator, 'geolocation', { value: undefined, configurable: true });"
    else:
        code = {"denied": 1, "unavailable": 2, "timeout": 3}[kind]
        act = f"err && err({{ code: {code}, message: '{kind}' }})"
    return QUIET_MIC + f"""
      window.__geoCalls = 0; window.__geoOpts = [];
      const g = {{ getCurrentPosition(ok, err, opts) {{ window.__geoCalls++; window.__geoOpts.push(opts || {{}});
                   setTimeout(() => {act}, {delay}); }},
                  watchPosition() {{ window.__geoWatch = (window.__geoWatch || 0) + 1; return 1; }}, clearWatch() {{}} }};
      Object.defineProperty(navigator, 'geolocation', {{ value: g, configurable: true }});"""


def _maps(browser, base_url, auth_state, w=390, h=844, *, geo_js=None, mobile=None):
    page = _page(browser, base_url, auth_state, w, h, mobile=mobile, init_js=geo_js or geo())
    page.__routes, page.__reverse = [], []

    def on_route(r):
        page.__routes.append(json.loads(r.request.post_data or "{}"))
        r.fulfill(body=json.dumps(ROUTE), content_type="application/json")

    def on_reverse(r):
        page.__reverse.append(r.request.url)
        r.fulfill(body=json.dumps(REVERSE), content_type="application/json")

    page.context.route("**/maps/route", on_route)          # later routes win over _page's stub
    page.context.route("**/geo/reverse?*", on_reverse)
    # The dashboard's date/location HUD takes one fix on page load: count Maps' calls only.
    page.evaluate("window.__geoBase = window.__geoCalls || 0")
    return page


def _open(page):
    if page.locator("#mNavMaps").is_visible():             # phone tab bar
        page.click("#mNavMaps")
    elif page.locator("#mapsBtn").is_visible():            # desktop header
        page.click("#mapsBtn")
    else:                                                   # tablet: inside the menu
        page.click("#mMenuBtn")
        page.click(".m-nav-list [data-nav=maps]")
    page.wait_for_function("!mapsWin.hidden && !!mapsWin.dataset.engine")          # window open and the map engine initialised


def _loc(page):
    return page.evaluate("({ cls: mpLocBar.className, text: mpLocText.textContent, hidden: mpLocBar.hidden, from: mpFrom.value, here: mpFrom.dataset.here || '', to: mpTo.value, toHere: mpTo.dataset.here || '', calls: (window.__geoCalls || 0) - (window.__geoBase || 0), refresh: !mpLocRefresh.hidden, refreshLabel: mpLocRefresh.getAttribute('aria-label') })")


def _type_command(page, text):
    sel = "#mCmd" if page.locator("#mCmd").is_visible() else "#cmdInput"
    page.fill(sel, text)
    page.press(sel, "Enter")


# --- automatic current location -----------------------------------------------------


@pytest.mark.parametrize("w,h", [(390, 844), (1440, 900)])
def test_opening_maps_fetches_location_and_fills_source(browser, base_url, auth_state, w, h):
    page = _maps(browser, base_url, auth_state, w, h)
    _open(page)
    page.wait_for_function("mpLocText.textContent.includes('Sector 18, Noida')", timeout=8000)
    r = _loc(page)
    pins = page.eval_on_selector_all("#mpMap .mp-pin.here", "els => els.map(e => e.getBoundingClientRect())")
    mp = page.locator("#mpMap").bounding_box()
    opts = page.evaluate("window.__geoOpts[window.__geoBase]")
    rev = list(page.__reverse)
    page.context.close()
    assert r["from"] == "Sector 18, Noida" and r["here"] == "1" and r["calls"] == 1, r
    assert "±18 m" in r["text"] and "ok" in r["cls"] and r["refresh"], r
    assert len(pins) == 1 and mp["x"] <= pins[0]["x"] <= mp["x"] + mp["width"] and mp["y"] <= pins[0]["y"] <= mp["y"] + mp["height"]
    assert opts["enableHighAccuracy"] is True and opts["timeout"] >= 10000
    # Maps' own address lookup sends only ~100 m precision (3 decimals), once.
    maps_rev = [u for u in rev if "lat=28.571&lon=77.327" in u]
    assert len(maps_rev) == 1, rev
    # Any other lookup is the dashboard HUD's existing one (raw coordinates; it predates
    # this change and is reported separately, not altered here).
    assert all(u in maps_rev or "lat=28.5706&lon=77.3272" in u for u in rev), rev


def test_loader_shows_while_locating(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state, geo_js=geo("ok", delay=1500))
    _open(page)
    page.wait_for_function("mpLocBar.classList.contains('busy')")
    busy = _loc(page)
    aria = page.get_attribute("#mpLocate", "aria-busy")
    page.wait_for_function("mpLocBar.classList.contains('ok')", timeout=8000)
    done = page.get_attribute("#mpLocate", "aria-busy")
    page.context.close()
    assert "busy" in busy["cls"] and "Getting your location" in busy["text"] and aria == "true", busy
    assert done == "false"


@pytest.mark.parametrize("kind,words,cls", [("denied", "blocked", "denied"), ("timeout", "timed out", "err"),
                                            ("unavailable", "couldn't find", "err"), ("none", "can't share location", "err")])
def test_location_failures_explain_and_allow_manual_start(browser, base_url, auth_state, kind, words, cls):
    page = _maps(browser, base_url, auth_state, geo_js=geo(kind))
    _open(page)
    page.wait_for_function("mpLocBar.className.includes('err') || mpLocBar.className.includes('denied')", timeout=8000)
    r = _loc(page)
    pins = page.locator("#mpMap .mp-pin.here").count()
    page.fill("#mpFrom", "Noida")                              # manual fallback
    page.fill("#mpTo", "Patna")
    page.click("#mpGo")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=10000)
    body = page.__routes[-1]
    page.context.close()
    assert words in r["text"] and cls in r["cls"] and r["from"] == "" and pins == 0, r
    if kind != "none":
        assert r["refresh"] and r["refreshLabel"] == "Try getting location again", r
    assert body["origin"] == "Noida" and body["origin_lat"] is None, body


@pytest.mark.parametrize("lat,lon", [(200, 77.3), (28.5, -999), (0, 0)])
def test_invalid_device_coordinates_are_rejected(browser, base_url, auth_state, lat, lon):
    page = _maps(browser, base_url, auth_state, geo_js=geo("ok", lat=lat, lon=lon))
    _open(page)
    page.wait_for_function("mpLocBar.className.includes('err')", timeout=8000)
    r = _loc(page)
    pins = page.locator("#mpMap .mp-pin.here").count()
    page.context.close()
    assert "invalid position" in r["text"] and r["from"] == "" and pins == 0, r


def test_typed_out_of_range_coordinates_are_blocked(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state, geo_js=geo("denied"))
    _open(page)
    page.fill("#mpFrom", "123.5, 456.1")
    page.fill("#mpTo", "Patna")
    page.click("#mpGo")
    page.wait_for_function("mpStatus.textContent.includes('Coordinates')")
    r = page.evaluate("({ status: mpStatus.textContent, invalid: mpFrom.getAttribute('aria-invalid'), bad: mpFrom.closest('.mp-field').classList.contains('bad') })")
    sent = len(page.__routes)
    page.fill("#mpFrom", "28.6139, 77.2090")                   # valid coordinates are fine
    page.click("#mpGo")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=10000)
    body = page.__routes[-1]
    page.context.close()
    assert "Coordinates" in r["status"] and r["invalid"] == "true" and r["bad"] and sent == 0, r
    assert body["origin"] == "28.6139, 77.2090"


def test_route_from_current_location_sends_coordinates(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state)
    _open(page)
    page.wait_for_function("mpFrom.dataset.here === '1'", timeout=8000)
    page.fill("#mpTo", "Patna")
    page.press("#mpTo", "Enter")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=10000)
    body, trip = page.__routes[-1], page.locator("#mpTrip").text_content()
    calls = page.evaluate("window.__geoCalls - window.__geoBase")
    page.context.close()
    assert body["origin"] == "" and body["destination"] == "Patna", body
    assert (body["origin_lat"], body["origin_lon"]) == (28.5706, 77.3272), body     # lat, lon order
    assert calls == 1                                                                 # one fix, reused
    assert trip.startswith("Noida → Patna")                                           # server's labels


def test_voice_command_without_source_uses_current_location(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state)
    _type_command(page, "Mujhe Patna jana hai")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=20000)
    page.wait_for_function("mpFrom.value === 'Sector 18, Noida'", timeout=8000)
    body = page.__routes[-1]
    page.context.close()
    assert body["destination"] == "Patna" and body["origin"] == "" and body["origin_lat"] == 28.5706, body


def test_explicit_source_is_never_overwritten(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state)
    _type_command(page, "Noida se Patna jana hai")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=20000)
    # Automatic location is decided when Maps opens, before the route is requested,
    # so once the route is on screen a location request would already have been made.
    r = _loc(page)
    body = page.__routes[-1]
    page.context.close()
    assert body["origin"] == "Noida" and body["origin_lat"] is None, body
    assert r["from"] == "Noida" and r["here"] == "" and r["calls"] == 0, r          # not even asked


def test_refresh_button_gets_a_fresh_fix(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state)
    _open(page)
    page.wait_for_function("mpLocBar.classList.contains('ok')", timeout=8000)
    page.click("#mpLocRefresh")
    page.wait_for_function("window.__geoCalls - window.__geoBase === 2 && mpLocBar.classList.contains('ok')", timeout=8000)
    r = page.evaluate("({ opts: window.__geoOpts.slice(window.__geoBase), watch: window.__geoWatch || 0 })")
    page.context.close()
    assert r["opts"][0]["maximumAge"] > 0 and r["opts"][1]["maximumAge"] == 0, r       # cached first, then fresh
    assert r["watch"] == 0                                                              # never tracks


def test_closing_maps_forgets_the_location(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state, 1440, 900, mobile=False)
    _open(page)
    page.wait_for_function("mpFrom.dataset.here === '1'", timeout=8000)
    page.click("#mapsWin .tw-x")
    r = page.evaluate("""({ from: mpFrom.value, bar: mpLocBar.hidden,
      stored: JSON.stringify(Object.assign({}, localStorage, sessionStorage)).includes('28.57') })""")
    page.context.close()
    assert r == {"from": "", "bar": True, "stored": False}, r


# --- map inputs ---------------------------------------------------------------------


def test_swap_with_typed_places_and_with_my_location(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state)
    _open(page)
    page.wait_for_function("mpFrom.dataset.here === '1'", timeout=8000)
    page.fill("#mpTo", "Patna")
    page.click("#mpSwap")                                       # my location <-> Patna
    page.wait_for_selector("#mpRoutes .mp-route", timeout=10000)
    a = _loc(page)
    body1 = page.__routes[-1]
    page.fill("#mpFrom", "Noida")
    page.fill("#mpTo", "Agra")
    with page.expect_request("**/maps/route") as req:
        page.click("#mpSwap")
    body2 = json.loads(req.value.post_data)
    page.context.close()
    assert a["from"] == "Patna" and a["to"] == "Sector 18, Noida" and a["toHere"] == "1", a
    assert body1["origin"] == "Patna" and body1["destination"] == "28.57060, 77.32720", body1
    assert body2["origin"] == "Agra" and body2["destination"] == "Noida", body2


def test_clear_buttons_and_keyboard_flow(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state, 1440, 900, mobile=False, geo_js=geo("denied"))
    _open(page)
    assert page.locator("[data-clear=mpTo]").is_hidden()
    page.fill("#mpFrom", "Noida")
    page.press("#mpFrom", "Enter")                              # Enter in From moves to an empty To
    focus1 = page.evaluate("document.activeElement.id")
    page.keyboard.type("Patna")
    assert page.locator("[data-clear=mpTo]").is_visible()
    page.click("[data-clear=mpTo]")
    r = page.evaluate("({ to: mpTo.value, focus: document.activeElement.id })")
    page.keyboard.type("Patna")
    page.keyboard.press("Enter")                                # Enter in To submits
    page.wait_for_selector("#mpRoutes .mp-route", timeout=10000)
    page.context.close()
    assert focus1 == "mpTo" and r == {"to": "", "focus": "mpTo"}, (focus1, r)


def test_validation_empty_destination_and_same_place(browser, base_url, auth_state):
    page = _maps(browser, base_url, auth_state, geo_js=geo("denied"))
    _open(page)
    page.click("#mpGo")
    page.wait_for_function("mpStatus.textContent.includes('Destination')")     # route() awaits the map first
    empty = page.evaluate("[mpStatus.textContent, mpTo.getAttribute('aria-invalid')]")
    page.fill("#mpFrom", "Patna")
    page.fill("#mpTo", "patna")
    page.click("#mpGo")
    page.wait_for_function("mpStatus.textContent.includes('same')")
    same = page.locator("#mpStatus").text_content()
    sent = len(page.__routes)
    page.context.close()
    assert "Destination" in empty[0] and empty[1] == "true", empty
    assert "same" in same and sent == 0


def test_destination_voice_input(browser, base_url, auth_state):
    # Auto Mic off: otherwise SARA's own recognizer starts on load and "hears" the stub's phrase.
    stub = geo("denied") + """
      localStorage.setItem('autoMic', 'off');
      class SR { constructor() { window.__sr = this; } start() { setTimeout(() => { this.onresult({ results: [[{ transcript: 'Mujhe Patna jana hai' }]] }); this.onend(); }, 50); } stop() {} abort() {} }
      window.SpeechRecognition = SR; window.webkitSpeechRecognition = SR;"""
    page = _maps(browser, base_url, auth_state, geo_js=stub)
    _open(page)
    page.fill("#mpFrom", "Noida")
    page.click("#mpMic")
    page.wait_for_selector("#mpRoutes .mp-route", timeout=10000)
    r = page.evaluate("({ to: mpTo.value, pressed: mpMic.getAttribute('aria-pressed') })")
    body = page.__routes[-1]
    page.context.close()
    assert r == {"to": "Patna", "pressed": "false"} and body["destination"] == "Patna", (r, body)


INPUTS = ["#mpFrom", "#mpTo", "#mpLocate", "#mpMic", "#mpSwap", "#mpGo"]


@pytest.mark.parametrize("w,h,mobile", [(320, 640, True), (390, 844, True), (430, 932, True), (844, 390, True),
                                        (768, 1024, False), (1440, 900, False)])
def test_map_controls_fit_without_overlap(browser, base_url, auth_state, w, h, mobile):
    page = _maps(browser, base_url, auth_state, w, h, mobile=mobile)
    _open(page)
    page.wait_for_function("mpFrom.dataset.here === '1'", timeout=8000)
    page.fill("#mpTo", "Patna")
    boxes = {s: page.locator(s).bounding_box() for s in INPUTS + ["[data-clear=mpFrom]", "[data-clear=mpTo]"]}
    sw = page.evaluate("[document.documentElement.scrollWidth, document.getElementById('mapsWin').scrollWidth, document.getElementById('mapsWin').clientWidth]")
    page.context.close()
    assert sw[0] <= w and sw[1] <= sw[2], sw
    win_w = w
    for s, b in boxes.items():
        assert b and b["x"] >= 0 and b["x"] + b["width"] <= win_w + 1, (s, b)
        assert b["y"] >= 0 and b["y"] + b["height"] <= h, (s, b)
        if mobile:
            assert b["width"] >= 44 and b["height"] >= 44 or s in ("#mpFrom", "#mpTo"), (s, b)
    pairs = [("#mpLocate", "[data-clear=mpFrom]"), ("#mpMic", "[data-clear=mpTo]"), ("#mpSwap", "#mpLocate"),
             ("#mpSwap", "#mpMic"), ("#mpGo", "#mpTo"), ("#mpFrom", "#mpLocate"), ("#mpTo", "#mpMic")]
    for a, c in pairs:
        A, C = boxes[a], boxes[c]
        overlap = A["x"] < C["x"] + C["width"] - 1 and C["x"] < A["x"] + A["width"] - 1 and \
            A["y"] < C["y"] + C["height"] - 1 and C["y"] < A["y"] + A["height"] - 1
        assert not overlap, (a, A, c, C)


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_map_inputs_follow_theme_on_phone(browser, base_url, auth_state, theme):
    page = _maps(browser, base_url, auth_state, geo_js=geo() + f"localStorage.setItem('theme', '{theme}');")
    _open(page)
    page.wait_for_function("mpLocBar.classList.contains('ok')", timeout=8000)
    lum = page.evaluate("""() => { const v = s => getComputedStyle(document.querySelector(s)).backgroundColor.match(/[\\d.]+/g).slice(0, 3).reduce((a, b) => a + +b, 0) / 3;
      return { field: v('#mpForm .mp-from'), bar: v('#mpLocBar'), win: v('#mapsWin') }; }""")
    page.context.close()
    if theme == "light":
        assert all(x > 200 for x in lum.values()), lum
    else:
        assert lum["win"] < 40 and lum["field"] < 60, lum


# --- login --------------------------------------------------------------------------


def _login_ctx(browser, w=390, h=844, theme=None, mobile=True):
    opts = {"viewport": {"width": w, "height": h}, "has_touch": mobile}
    if mobile and browser.engine_name == "chromium":
        opts["is_mobile"] = True
    ctx = browser.new_context(**opts)
    if theme:
        ctx.add_init_script(f"localStorage.setItem('theme', '{theme}')")
    return ctx


# Chromium can't run page scripts while a navigation is pending, so the loading
# state is checked with the form's navigation stopped by a listener that runs
# AFTER SARA's own submit handler and records whether SARA let the submit through.
COUNT_SUBMITS = """
  window.__sent = 0;
  window.addEventListener('submit', e => { if (!e.defaultPrevented) window.__sent++; e.preventDefault(); });"""


def test_login_shows_authenticating_and_blocks_double_submit(browser, base_url):
    ctx = _login_ctx(browser)
    ctx.add_init_script(COUNT_SUBMITS)
    page = ctx.new_page()
    page.goto(base_url + "/login")
    page.fill("input[name=pin]", PIN)
    page.click("#unlockBtn")
    page.wait_for_function("document.body.classList.contains('auth') && unlockBtn.disabled")
    s = page.evaluate("""({ auth: document.body.classList.contains('auth'), label: unlockBtn.textContent.trim(),
      disabled: unlockBtn.disabled, busy: unlockBtn.getAttribute('aria-busy'), ro: pin.readOnly,
      bar: getComputedStyle(document.querySelector('.bar')).visibility, spin: getComputedStyle(document.querySelector('#unlockBtn .spin')).display })""")
    page.evaluate("loginForm.requestSubmit()")                 # a second submit
    page.press("input[name=pin]", "Enter")                      # and a third, from the keyboard
    sent = page.evaluate("window.__sent")
    ctx.close()
    assert s == {"auth": True, "label": "Authenticating…", "disabled": True, "busy": "true", "ro": True,
                 "bar": "visible", "spin": "block"}, s
    assert sent == 1, sent                                      # only the first one goes to the server


def test_login_success_reaches_dashboard_with_secure_cookie(browser, base_url):
    ctx = _login_ctx(browser)
    posts = []
    ctx.route("**/login", lambda r: (posts.append(1) if r.request.method == "POST" else None) or r.continue_())
    page = ctx.new_page()
    page.goto(base_url + "/login")
    page.fill("input[name=pin]", PIN)
    page.click("#unlockBtn")
    page.wait_for_url("**/sara", timeout=15000)
    cookie = [c for c in ctx.cookies() if c["name"] == "sara_auth"]
    ctx.close()
    assert posts == [1]
    assert cookie and cookie[0]["httpOnly"] and cookie[0]["sameSite"] == "Lax"


def test_login_cold_start_keeps_loading_with_notice(browser, base_url):
    ctx = _login_ctx(browser, 1440, 900, mobile=False)
    ctx.add_init_script(COUNT_SUBMITS)                          # a server that hasn't answered yet
    page = ctx.new_page()
    page.goto(base_url + "/login")
    page.fill("input[name=pin]", PIN)
    page.click("#unlockBtn")
    page.wait_for_function("loginMsg.textContent.includes('waking up')", timeout=8000)   # notice after 4 s
    r = page.evaluate("({ msg: loginMsg.textContent, auth: document.body.classList.contains('auth'), label: unlockBtn.textContent.trim() })")
    ctx.close()
    assert "waking up" in r["msg"] and r["auth"] and r["label"] == "Authenticating…", r


def test_wrong_pin_shows_error_and_restores_button(browser, base_url):
    ctx = _login_ctx(browser)
    page = ctx.new_page()
    page.goto(base_url + "/login")
    page.fill("input[name=pin]", "wrong-pin-123")               # one failure per engine (limit is 5)
    page.click("#unlockBtn")
    page.wait_for_url("**/login?error=1")
    r = page.evaluate("({ err: document.querySelector('.err').textContent, label: unlockBtn.textContent.trim(), disabled: unlockBtn.disabled, auth: document.body.classList.contains('auth'), ro: pin.readOnly })")
    ctx.close()
    assert r == {"err": "Wrong PIN — try again.", "label": "Unlock", "disabled": False, "auth": False, "ro": False}, r


def test_short_pin_is_blocked_by_the_browser_without_loader(browser, base_url):
    ctx = _login_ctx(browser)
    posts = []
    ctx.route("**/login", lambda r: (posts.append(1) if r.request.method == "POST" else None) or r.continue_())
    page = ctx.new_page()
    page.goto(base_url + "/login")
    page.fill("input[name=pin]", "123")
    page.click("#unlockBtn")
    page.wait_for_function("pin.matches(':invalid') && document.activeElement === pin")   # browser check ran
    r = page.evaluate("({ short: pin.validity.tooShort, auth: document.body.classList.contains('auth'), min: pin.getAttribute('minlength') })")
    ctx.close()
    assert r == {"short": True, "auth": False, "min": "6"} and posts == [], (r, posts)


def test_show_hide_pin_and_mobile_keyboard(browser, base_url):
    ctx = _login_ctx(browser)
    page = ctx.new_page()
    page.goto(base_url + "/login")
    page.fill("input[name=pin]", "abcdef")
    page.click("#pinEye")
    shown = page.evaluate("[pin.type, pinEye.getAttribute('aria-pressed'), pinEye.getAttribute('aria-label'), document.activeElement.id]")
    page.click("#pinEye")
    hidden = page.evaluate("[pin.type, pinEye.getAttribute('aria-pressed')]")
    attrs = page.evaluate("""({ hint: pin.getAttribute('enterkeyhint'), fs: parseFloat(getComputedStyle(pin).fontSize),
      eye: pinEye.getBoundingClientRect().width, h: pin.getBoundingClientRect().height, sw: document.documentElement.scrollWidth })""")
    ctx.close()
    assert shown == ["text", "true", "Hide PIN", "pin"] and hidden == ["password", "false"], (shown, hidden)
    assert attrs["hint"] == "go" and attrs["fs"] >= 16 and attrs["eye"] >= 44 and attrs["h"] >= 44 and attrs["sw"] <= 390, attrs


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_login_follows_theme(browser, base_url, theme):
    ctx = _login_ctx(browser, theme=theme)
    page = ctx.new_page()
    page.goto(base_url + "/login")
    r = page.evaluate("""({ attr: document.documentElement.dataset.theme || 'dark',
      card: getComputedStyle(document.querySelector('.card')).backgroundColor })""")
    ctx.close()
    assert r["attr"] == theme, r
    nums = [float(x) for x in r["card"][r["card"].index("(") + 1:r["card"].index(")")].split(",")[:3]]
    assert (sum(nums) / 3 > 200) if theme == "light" else (sum(nums) / 3 < 60), r
