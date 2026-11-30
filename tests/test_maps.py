"""Smart Maps & Navigation: command parsing (Hindi / English / Hinglish),
Google Maps URLs, routing providers + fallback, HTTP endpoints, privacy."""

from __future__ import annotations

import logging
from urllib.parse import parse_qs, urlsplit

import pytest

from my_python_project import navigation as nav
from my_python_project import routing

# --- parsing ------------------------------------------------------------------------

ROUTES = {
    "Mujhe Noida se Patna jana hai": ("Noida", "Patna", "driving"),
    "Noida se Patna ka rasta dikhao": ("Noida", "Patna", "driving"),
    "मुझे नोएडा से पटना जाना है": ("नोएडा", "पटना", "driving"),
    "नोएडा से पटना का रास्ता दिखाओ": ("नोएडा", "पटना", "driving"),
    "route from Noida to Patna": ("Noida", "Patna", "driving"),
    "directions from Noida to Patna": ("Noida", "Patna", "driving"),
    "Noida to Patna route": ("Noida", "Patna", "driving"),
    "noida se patna paidal jana hai": ("Noida", "Patna", "walking"),
    "मुझे नोएडा से पटना पैदल जाना है": ("नोएडा", "पटना", "walking"),
    "noida se patna cycle se jana hai": ("Noida", "Patna", "bicycling"),
    "noida se patna train se jaana hai": ("Noida", "Patna", "transit"),
    "Noida Sector 62 se Patna Junction jana hai": ("Noida Sector 62", "Patna Junction", "driving"),
    "Delhi airport jana hai": ("", "Delhi Airport", "driving"),
    "दिल्ली एयरपोर्ट जाना है": ("", "दिल्ली एयरपोर्ट", "driving"),
    "patna kaise jaun": ("", "Patna", "driving"),
    "take me to India Gate": ("", "India Gate", "driving"),
    "navigate to Patna by walking": ("", "Patna", "walking"),
    "I want to go to Agra": ("", "Agra", "driving"),
}


@pytest.mark.parametrize("text,expected", ROUTES.items())
def test_route_commands(text, expected):
    cmd = nav.parse_command(text)
    assert cmd and cmd["action"] == "route"
    assert (cmd["source"], cmd["destination"], cmd["mode"]) == expected


NEARBY = {
    "Nearby hospital dikhao": "hospital", "Nearest petrol pump": "petrol_pump",
    "Find nearby restaurants": "restaurant", "nearby ATM": "atm", "aas paas koi bank hai": "bank",
    "nearby hotels dikhao": "hotel", "nearest railway station": "railway_station",
    "nearest airport": "airport", "pharmacy near me": "pharmacy", "parking nearby": "parking",
    "nazdeeki EV charging station": "ev_charging", "पास में अस्पताल दिखाओ": "hospital",
    "नज़दीकी पेट्रोल पंप": "petrol_pump",
}


@pytest.mark.parametrize("text,cat", NEARBY.items())
def test_nearby_commands(text, cat):
    assert nav.parse_command(text) == {"action": "nearby", "category": cat}


@pytest.mark.parametrize("text,action", [
    ("Start navigation", "start"), ("navigation shuru karo", "start"), ("नेविगेशन शुरू करो", "start"),
    ("Open Google Maps", "open"), ("google maps kholo", "open"), ("map kholo", "open"),
    ("Close map", "close"), ("map band karo", "close"), ("मैप बंद करो", "close"),
])
def test_control_commands(text, action):
    assert nav.parse_command(text)["action"] == action


def test_open_flags_google():
    assert nav.parse_command("Open Google Maps")["google"] is True
    assert nav.parse_command("map kholo")["google"] is False


@pytest.mark.parametrize("text", [
    "hello", "mujhe sona hai", "what is the weather", "toss a coin", "delhi ka map",
    "news dikhao", "12 plus 5 kitna hai", "Main abhi kahan hoon", "",
])
def test_non_navigation_text_is_ignored(text):
    assert nav.parse_command(text) is None


def test_home_without_saved_address():
    cmd = nav.parse_command("mujhe ghar jana hai")
    assert cmd["action"] == "route" and cmd.get("home") and cmd["destination"] == ""


# --- Google Maps URLs -----------------------------------------------------------------


def test_noida_to_patna_url_exact():
    assert nav.directions_url("Patna", "Noida", "driving") == (
        "https://www.google.com/maps/dir/?api=1&origin=Noida&destination=Patna&travelmode=driving")
    assert nav.directions_url("Patna", "Noida", "driving", navigate=True).endswith("&dir_action=navigate")


def test_url_encoding_and_modes():
    url = nav.directions_url("Patna Junction & Co, Bihar", "नोएडा सेक्टर 62", "cycle")
    q = parse_qs(urlsplit(url).query)
    assert q["destination"] == ["Patna Junction & Co, Bihar"]
    assert q["origin"] == ["नोएडा सेक्टर 62"]
    assert q["travelmode"] == ["bicycling"]
    assert " " not in url and "&Co" not in url
    assert nav.is_valid_maps_url(url)


def test_origin_omitted_uses_device_location():
    q = parse_qs(urlsplit(nav.directions_url("Delhi Airport")).query)
    assert "origin" not in q and q["destination"] == ["Delhi Airport"]


@pytest.mark.parametrize("mode", nav.MODES)
def test_every_mode_url_is_valid(mode):
    assert nav.is_valid_maps_url(nav.directions_url("Patna", "Noida", mode))


@pytest.mark.parametrize("cat", list(nav.CATEGORIES))
def test_every_nearby_category_url(cat):
    url = nav.nearby_url(cat)
    assert url.startswith("https://www.google.com/maps/search/?api=1&query=")
    assert "near+me" in url and nav.is_valid_maps_url(url)


@pytest.mark.parametrize("url", [
    "http://www.google.com/maps/dir/?api=1&destination=Patna",            # not https
    "https://evil.example/maps/dir/?api=1&destination=Patna",            # other host
    "https://www.google.com.evil.example/maps/dir/?api=1&destination=x",
    "https://user:pw@www.google.com/maps/dir/?api=1&destination=Patna",
    "https://www.google.com/maps/dir/?destination=Patna",                 # no api=1
    "https://www.google.com/maps/dir/?api=1&destination=Patna&redirect=x",  # unknown param
    "https://www.google.com/maps/dir/?api=1&destination=Patna&travelmode=flying",
    "https://www.google.com/maps/dir/?api=1&travelmode=driving",          # no endpoints
    "https://www.google.com/url?api=1&q=https://evil.example",
    "javascript:alert(1)", "https://www.google.com/maps/dir/?api=1&destination=a%0Ab",
    "https://www.google.com/maps/search/?api=1&query=" + "x" * 3000, 123, None,
])
def test_invalid_urls_rejected(url):
    assert not nav.is_valid_maps_url(url)


def test_control_chars_stripped_from_places():
    url = nav.directions_url("Pat\nna\x00", "No\tida")
    assert nav.is_valid_maps_url(url)
    assert parse_qs(urlsplit(url).query)["destination"] == ["Pat na"]


# --- routing providers + fallback ------------------------------------------------------

NOIDA, PATNA = routing.Place("Noida", 28.57, 77.32), routing.Place("Patna", 25.61, 85.12)


class FakeProvider(routing.RoutingProvider):
    name, attribution, modes = "fake", "Fake routing", ("driving", "walking", "bicycling")

    def __init__(self, routes=None, error=False):
        self.routes, self.error, self.calls = routes, error, 0

    def route(self, start, end, mode, *, alternatives=True):
        self.calls += 1
        if self.error:
            raise routing.RoutingError("down")
        return self.routes if self.routes is not None else [
            routing.Route(993_200, 40_860, [[28.57, 77.32], [27.0, 81.0], [25.61, 85.12]])]


@pytest.fixture
def places(monkeypatch):
    table = {"noida": NOIDA, "patna": PATNA}
    monkeypatch.setattr(routing, "geocode", lambda q: table.get(q.strip().lower()))
    routing._route_cache.clear()
    return table


def test_plan_route_ok(places, monkeypatch):
    monkeypatch.setattr(routing, "get_provider", lambda: FakeProvider())
    r = routing.plan_route("Patna", "Noida", "driving")
    assert r["ok"] and r["status"] == "ok" and r["provider"] == "fake"
    assert r["routes"][0]["distance_m"] == 993_200 and r["routes"][0]["duration_s"] == 40_860
    assert r["source"]["label"] == "Noida" and r["target"]["label"] == "Patna"
    assert nav.is_valid_maps_url(r["google_url"]) and "dir_action=navigate" in r["navigate_url"]


def test_provider_unavailable_falls_back_to_google(places, monkeypatch):
    monkeypatch.setattr(routing, "get_provider", lambda: FakeProvider(error=True))
    r = routing.plan_route("Patna", "Noida")
    assert r["ok"] and r["status"] == "provider_unavailable" and r["routes"] == []
    assert r["google_url"] == "https://www.google.com/maps/dir/?api=1&origin=Noida&destination=Patna&travelmode=driving"


def test_no_route_found(places, monkeypatch):
    monkeypatch.setattr(routing, "get_provider", lambda: FakeProvider(routes=[]))
    r = routing.plan_route("Patna", "Noida", "walking")
    assert r["status"] == "no_route" and r["routes"] == [] and "travelmode=walking" in r["google_url"]


def test_transit_never_calls_provider(places, monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(routing, "get_provider", lambda: fake)
    r = routing.plan_route("Patna", "Noida", "transit")
    assert r["status"] == "transit_external" and r["routes"] == [] and fake.calls == 0
    assert "travelmode=transit" in r["google_url"]


def test_invalid_destination(places):
    r = routing.plan_route("Qxzvplk Nowheresville", "Noida")
    assert r["ok"] is False and r["status"] == "destination_not_found"
    assert nav.is_valid_maps_url(r["google_url"])          # Google may still find it


def test_invalid_origin(places):
    r = routing.plan_route("Patna", "Qxzvplk")
    assert r["ok"] is False and r["status"] == "origin_not_found"


def test_missing_origin_without_location(places, monkeypatch):
    monkeypatch.setattr(routing, "get_provider", lambda: FakeProvider())
    r = routing.plan_route("Patna", "")
    assert r["status"] == "origin_unknown" and r["routes"] == []
    assert "origin" not in parse_qs(urlsplit(r["google_url"]).query)


def test_browser_location_used_as_origin(places, monkeypatch):
    monkeypatch.setattr(routing, "get_provider", lambda: FakeProvider())
    r = routing.plan_route("Patna", "", origin_point=(28.5355, 77.391))
    assert r["status"] == "ok" and r["source"]["label"] == "Your location"
    assert parse_qs(urlsplit(r["google_url"]).query)["origin"] == ["28.53550,77.39100"]


def test_routes_are_cached(places, monkeypatch):
    fake = FakeProvider()
    monkeypatch.setattr(routing, "get_provider", lambda: fake)
    routing.plan_route("Patna", "Noida")
    routing.plan_route("Patna", "Noida")
    assert fake.calls == 1


def test_provider_selection(monkeypatch):
    monkeypatch.setenv("SARA_ROUTING_PROVIDER", "none")
    assert isinstance(routing.get_provider(), routing.NoRouting)
    monkeypatch.setenv("SARA_ROUTING_PROVIDER", "ors")
    monkeypatch.delenv("ORS_API_KEY", raising=False)
    assert isinstance(routing.get_provider(), routing.NoRouting)   # no key -> Google fallback
    monkeypatch.setenv("ORS_API_KEY", "k")
    assert isinstance(routing.get_provider(), routing.ORSProvider)
    monkeypatch.delenv("SARA_ROUTING_PROVIDER")
    assert isinstance(routing.get_provider(), routing.OSRMProvider)


def test_no_routing_provider_means_google_only(places, monkeypatch):
    monkeypatch.setenv("SARA_ROUTING_PROVIDER", "none")
    r = routing.plan_route("Patna", "Noida")
    assert r["status"] == "provider_unavailable" and r["google_url"]


def test_osrm_response_parsing(monkeypatch):
    seen = {}

    def fake_http(url, **_k):
        seen["url"] = url
        return {"code": "Ok", "routes": [{"distance": 993200.4, "duration": 40860.2,
                                          "geometry": {"coordinates": [[77.32, 28.57], [85.12, 25.61]]}}]}

    monkeypatch.setattr(routing, "_http_json", fake_http)
    p = routing.OSRMProvider()
    p._min_gap = 0
    [r] = p.route(NOIDA, PATNA, "walking")
    assert seen["url"].startswith("https://routing.openstreetmap.de/routed-foot/route/v1/foot/77.320000,28.570000;")
    assert r.geometry == [[28.57, 77.32], [25.61, 85.12]] and round(r.distance_m) == 993200


def test_osrm_no_route_and_errors(monkeypatch):
    p = routing.OSRMProvider()
    p._min_gap = 0
    monkeypatch.setattr(routing, "_http_json", lambda *a, **k: {"code": "NoRoute"})
    assert p.route(NOIDA, PATNA, "driving") == []
    monkeypatch.setattr(routing, "_http_json", lambda *a, **k: {"code": "InvalidQuery"})
    with pytest.raises(routing.RoutingError):
        p.route(NOIDA, PATNA, "driving")
    with pytest.raises(routing.RoutingError):
        p.route(NOIDA, PATNA, "transit")


def test_ors_keeps_key_server_side(monkeypatch):
    seen = {}

    def fake_http(url, data=None, headers=None):
        seen.update(url=url, headers=headers)
        return {"features": [{"properties": {"summary": {"distance": 10, "duration": 5}},
                              "geometry": {"coordinates": [[77.3, 28.5], [77.4, 28.6]]}}]}

    monkeypatch.setattr(routing, "_http_json", fake_http)
    [r] = routing.ORSProvider("demo-ors-key").route(NOIDA, PATNA, "bicycling")
    assert "cycling-regular" in seen["url"] and "demo-ors-key" not in seen["url"]
    assert seen["headers"]["Authorization"] == "demo-ors-key" and r.distance_m == 10


def test_simplify_keeps_endpoints_and_shrinks():
    line = [[25 + i * 0.001, 77 + (i % 2) * 0.00001] for i in range(5000)]
    out = routing.simplify(line)
    assert out[0] == line[0] and out[-1] == line[-1] and len(out) <= routing.MAX_GEOMETRY_POINTS
    assert routing.simplify([[1, 2]]) == [[1, 2]]


# --- command router -----------------------------------------------------------------


@pytest.fixture
def quiet(monkeypatch):
    from my_python_project import actions

    monkeypatch.setattr(actions, "speak", lambda *a, **k: False)
    opened = []
    monkeypatch.setattr(actions.webbrowser, "open", lambda url, *a, **k: opened.append(url))
    return opened


@pytest.mark.parametrize("text,kind", [
    ("Mujhe Noida se Patna jana hai", "map_route"), ("मुझे नोएडा से पटना जाना है", "map_route"),
    ("Delhi airport jana hai", "map_route"), ("Nearby hospital dikhao", "map_nearby"),
    ("Nearest petrol pump", "map_nearby"), ("Find nearby restaurants", "map_nearby"),
    ("Start navigation", "map_start"), ("Open Google Maps", "map_open"), ("Close map", "map_close"),
    ("Main abhi kahan hoon", "map_where"),
])
def test_dashboard_kinds(quiet, text, kind):
    from my_python_project import actions

    r = actions.dispatch_command(text, web_ui=True)
    assert r.kind == kind
    assert quiet == []                       # the dashboard opens maps in the browser


def test_route_payload_and_language(quiet):
    from my_python_project import actions

    r = actions.dispatch_command("Mujhe Noida se Patna jana hai", web_ui=True, reply_lang="hi")
    assert r.data["source"] == "Noida" and r.data["destination"] == "Patna" and r.data["mode"] == "driving"
    assert r.data["google_url"] == "https://www.google.com/maps/dir/?api=1&origin=Noida&destination=Patna&travelmode=driving"
    assert "पटना" in r.message or "Patna" in r.message
    en = actions.dispatch_command("Mujhe Noida se Patna jana hai", web_ui=True, reply_lang="en")
    assert en.message == "Opening the route from Noida to Patna on the map (driving)."


def test_cli_local_opens_users_browser(quiet, monkeypatch):
    from my_python_project import actions

    monkeypatch.setenv("SARA_MODE", "local")
    actions.dispatch_command("Mujhe Noida se Patna jana hai")
    assert quiet == ["https://www.google.com/maps/dir/?api=1&origin=Noida&destination=Patna&travelmode=driving"]


def test_cloud_never_opens_server_browser(quiet, monkeypatch):
    from my_python_project import actions

    monkeypatch.setenv("SARA_MODE", "cloud")
    r = actions.dispatch_command("Mujhe Noida se Patna jana hai")
    assert quiet == [] and "https://www.google.com/maps/dir/" in r.message
    assert actions._cloud_blocked_feature("Open Google Maps") is None
    assert actions._cloud_blocked_feature("Nearby hospital dikhao") is None


def test_where_am_i_variants():
    from my_python_project import geo

    for t in ("Main abhi kahan hoon", "abhi main kaha hu", "मैं अभी कहाँ हूँ", "where am i"):
        assert geo.is_location_question(t), t
    for t in ("main kahan jaun", "delhi location"):
        assert not geo.is_location_question(t), t


# --- HTTP endpoints -----------------------------------------------------------------

pytest.importorskip("fastapi")
from fastapi.testclient import TestClient  # noqa: E402

from my_python_project import server  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SARA_MODE", "local")
    monkeypatch.setenv("SARA_PIN", "")
    return TestClient(server.create_app())


def test_maps_route_endpoint(client, places, monkeypatch):
    monkeypatch.setattr(routing, "get_provider", lambda: FakeProvider())
    r = client.post("/maps/route", json={"origin": "Noida", "destination": "Patna", "mode": "driving"})
    d = r.json()
    assert r.status_code == 200 and d["status"] == "ok" and d["routes"][0]["distance_m"] == 993_200
    assert nav.is_valid_maps_url(d["google_url"]) and nav.is_valid_maps_url(d["navigate_url"])


@pytest.mark.parametrize("body", [None, "not json", [1, 2], 5])
def test_maps_route_rejects_bad_bodies(client, body):
    kw = {"content": body, "headers": {"content-type": "application/json"}} if isinstance(body, str) else {"json": body}
    assert client.post("/maps/route", **kw).status_code == 400


def test_maps_route_sanitizes_input(client, places, monkeypatch):
    seen = {}

    def fake_plan(dest, origin, mode, point):
        seen.update(dest=dest, origin=origin, mode=mode, point=point)
        return {"ok": True, "status": "ok", "google_url": "javascript:alert(1)", "navigate_url": None}

    monkeypatch.setattr(routing, "plan_route", fake_plan)
    d = client.post("/maps/route", json={"destination": "Pat\x00na " + "x" * 500, "origin": 7,
                                         "mode": "rocket", "origin_lat": "nan", "origin_lon": 77}).json()
    assert len(seen["dest"]) <= 120 and "\x00" not in seen["dest"]
    assert seen["origin"] == "" and seen["mode"] == "driving" and seen["point"] is None
    assert d["google_url"] is None                         # invalid URLs never reach the browser
    client.post("/maps/route", json={"destination": "Patna", "origin_lat": 95, "origin_lon": 0})
    assert seen["point"] is None
    client.post("/maps/route", json={"destination": "Patna", "origin_lat": 28.5, "origin_lon": 77.3})
    assert seen["point"] == (28.5, 77.3)


def test_maps_nearby_endpoint(client):
    d = client.get("/maps/nearby?category=hospital").json()
    assert d["ok"] and d["google_url"] == "https://www.google.com/maps/search/?api=1&query=hospitals+near+me"
    assert client.get("/maps/nearby?category=casino").status_code == 400


def test_maps_config_defaults_and_override(client, monkeypatch):
    d = client.get("/maps/config").json()
    assert d["tile_url"] == "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
    assert "OpenStreetMap" in d["tile_attribution"] and len(d["nearby"]) == len(nav.CATEGORIES)
    monkeypatch.setenv("SARA_MAP_TILE_URL", "http://insecure.example/{z}/{x}/{y}.png")
    monkeypatch.setenv("SARA_MAP_TILE_ATTRIBUTION", "x")
    assert client.get("/maps/config").json()["tile_url"].startswith("https://tile.openstreetmap.org/")
    assert "ORS_API_KEY" not in client.get("/maps/config").text


def test_leaflet_assets_allowlisted(client):
    js = client.get("/static/leaflet/leaflet.js")
    assert js.status_code == 200 and js.headers["content-type"].startswith("text/javascript")
    assert b"Leaflet 1.9.4" in js.content[:200]
    assert client.get("/static/leaflet/leaflet.css").status_code == 200
    for bad in ("LICENSE", "VERSION.txt", "..%2F..%2Fserver.py", "x.js"):
        assert client.get("/static/leaflet/" + bad).status_code == 404


def test_dashboard_has_maps_ui(client):
    html = client.get("/sara").text
    for needle in ('id="mapsBtn"', 'id="mapsWin"', 'id="mpMap"', 'id="mpNav"', 'id="mpGoogle"',
                   'id="mpClose"', "window.mapsBox = mapsBox", 'data-mode="transit"'):
        assert needle in html, needle
    assert '<script src="https://' not in html               # no third-party scripts


def test_maps_endpoints_require_login_in_cloud(monkeypatch):
    monkeypatch.setenv("SARA_MODE", "cloud")
    monkeypatch.setenv("SARA_PIN", "k7m2qx")
    monkeypatch.setenv("SARA_SECRET_KEY", "t")
    c = TestClient(server.create_app(), base_url="https://testserver")
    assert c.post("/maps/route", json={"destination": "Patna"}).status_code == 401
    assert c.get("/maps/config").status_code == 401
    assert c.get("/static/leaflet/leaflet.js").status_code == 401
    c.post("/login", data={"pin": "k7m2qx"})
    assert c.get("/maps/config").status_code == 200


def test_access_log_strips_query_strings():
    f = server._StripQueryFilter()
    rec = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                            ("1.2.3.4:5", "GET", "/geo/reverse?lat=28.5355&lon=77.391", "1.1", 200), None)
    assert f.filter(rec) is True
    assert "28.5355" not in rec.getMessage() and "/geo/reverse" in rec.getMessage()
    server._install_access_log_privacy()
    server._install_access_log_privacy()
    assert sum(isinstance(x, server._StripQueryFilter) for x in logging.getLogger("uvicorn.access").filters) == 1


# --- Google Maps JavaScript API configuration -----------------------------------------

TEST_GKEY = "AIza" + "UnitTestKeyNotARealKey_0123456789abc"[:35]


def _cloud_client(monkeypatch, **env):
    monkeypatch.setenv("SARA_MODE", "cloud")
    monkeypatch.setenv("SARA_PIN", "k7m2qx")
    monkeypatch.setenv("SARA_SECRET_KEY", "t")
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    c = TestClient(server.create_app(), base_url="https://testserver")
    return c


def test_google_key_only_for_logged_in_users(monkeypatch):
    c = _cloud_client(monkeypatch, GOOGLE_MAPS_API_KEY=TEST_GKEY)
    r = c.get("/maps/config")
    assert r.status_code == 401 and TEST_GKEY not in r.text
    c.post("/login", data={"pin": "k7m2qx"})
    d = c.get("/maps/config").json()
    assert d["engine"] == "google" and d["google_maps_key"] == TEST_GKEY
    assert TEST_GKEY not in c.get("/sara").text            # never embedded in the page


@pytest.mark.parametrize("bad", ["", "not-a-key", "AIza-too-short", TEST_GKEY + "x", "Bearer " + TEST_GKEY])
def test_malformed_google_key_falls_back_to_osm(monkeypatch, bad):
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", bad)
    monkeypatch.setenv("SARA_MODE", "local")
    monkeypatch.setenv("SARA_PIN", "")
    d = TestClient(server.create_app()).get("/maps/config").json()
    assert d["engine"] == "osm" and d["google_maps_key"] is None
    assert d["tile_url"].startswith("https://tile.openstreetmap.org/")


def test_google_daily_load_budget(monkeypatch):
    monkeypatch.setenv("SARA_MODE", "local")
    monkeypatch.setenv("SARA_PIN", "")
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", TEST_GKEY)
    monkeypatch.setenv("SARA_GOOGLE_MAPS_DAILY_LIMIT", "2")
    c = TestClient(server.create_app())
    engines = [c.get("/maps/config").json()["engine"] for _ in range(3)]
    assert engines == ["google", "google", "osm"]
    assert c.get("/maps/config").json()["engine_note"] == "google_daily_limit"


def test_google_limit_zero_disables_google(monkeypatch):
    monkeypatch.setenv("SARA_MODE", "local")
    monkeypatch.setenv("SARA_PIN", "")
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", TEST_GKEY)
    monkeypatch.setenv("SARA_GOOGLE_MAPS_DAILY_LIMIT", "0")
    assert TestClient(server.create_app()).get("/maps/config").json()["engine"] == "osm"


def test_google_map_id_validated(monkeypatch):
    monkeypatch.setenv("SARA_MODE", "local")
    monkeypatch.setenv("SARA_PIN", "")
    monkeypatch.setenv("GOOGLE_MAPS_API_KEY", TEST_GKEY)
    monkeypatch.setenv("GOOGLE_MAPS_MAP_ID", "abc123DEF")
    assert TestClient(server.create_app()).get("/maps/config").json()["google_map_id"] == "abc123DEF"
    monkeypatch.setenv("GOOGLE_MAPS_MAP_ID", "<script>")
    assert TestClient(server.create_app()).get("/maps/config").json()["google_map_id"] is None


def test_startup_diagnostics_never_print_google_key(monkeypatch, capsys):
    _cloud_client(monkeypatch, GOOGLE_MAPS_API_KEY=TEST_GKEY)
    out = capsys.readouterr().out
    assert "[sara] GOOGLE_MAPS_KEY_PRESENT=true" in out and "[sara] GOOGLE_MAPS_KEY_FORMAT_VALID=true" in out
    assert TEST_GKEY not in out and "AIza" not in out


def test_referrer_policy_sends_origin_for_tiles_and_key_restrictions(client):
    h = client.get("/health").headers
    assert h["referrer-policy"] == "strict-origin-when-cross-origin"
    csp = h["content-security-policy"]
    for d in ("object-src 'none'", "base-uri 'self'", "form-action 'self'", "frame-ancestors 'self'"):
        assert d in csp


def test_dashboard_has_mobile_navigation(client):
    html = client.get("/sara").text
    for needle in ('id="mMenuBtn"', 'id="mSettingsBtn"', 'id="mNav"', 'data-nav="maps"', 'data-nav="weather"',
                   'data-nav="news"', 'data-nav="stocks"', 'data-nav="chat"', "viewport-fit=cover",
                   "100dvh", "env(safe-area-inset-bottom)", "window.gm_authFailure", "importLibrary"):
        assert needle in html, needle
    assert "maps.googleapis.com/maps/api/js?" in html and "loading: \"async\"" in html


# --- typed coordinates --------------------------------------------------------------


def test_geocode_accepts_typed_coordinates_without_lookup(monkeypatch):
    monkeypatch.setattr(routing, "_http_json", lambda *a, **k: pytest.fail("no network for coordinates"))
    p = routing.geocode("28.5706, 77.3272")
    assert (p.lat, p.lon) == (28.5706, 77.3272) and p.label == "28.57060, 77.32720"
    assert routing.geocode("-33.8688,151.2093").lon == 151.2093


@pytest.mark.parametrize("bad", ["123.0, 77.3", "28.5, 200", "-91, 0"])
def test_geocode_rejects_out_of_range_coordinates(monkeypatch, bad):
    monkeypatch.setattr(routing, "_http_json", lambda *a, **k: pytest.fail("no network for coordinates"))
    assert routing.parse_coords(bad) is False
    assert routing.geocode(bad) is None


def test_parse_coords_ignores_place_names():
    assert routing.parse_coords("Patna") is None
    assert routing.parse_coords("Sector 18, Noida") is None
