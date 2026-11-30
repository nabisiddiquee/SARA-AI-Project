"""Routing providers for the Maps module, with a Google Maps fallback.

Configured with environment variables (all optional; every default is free):

    SARA_ROUTING_PROVIDER   osrm (default) | ors | none
    SARA_OSRM_URL           base URL of an OSRM-compatible service. Default:
                            FOSSGIS's public servers (routing.openstreetmap.de),
                            which have car, bike and foot profiles.
    ORS_API_KEY             OpenRouteService key (free tier) for provider "ors".
                            Kept server-side; never sent to the browser.
    SARA_GEOCODER_COUNTRIES optional ISO country codes to bias place search,
                            e.g. "in"

Place names are resolved with OpenStreetMap Nominatim (no key), at most one
request per ~1.1 s and cached, per its usage policy. Public transport has no
free routing source here, so it always uses Google Maps.

Nothing is invented: when a provider fails or has no route, the result simply
has no distance/duration and the UI offers Google Maps instead.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import OrderedDict
from dataclasses import dataclass, field

from . import navigation

_UA = "SaraOS/1.0 (personal voice assistant; maps module)"
_TIMEOUT = 12
_NOMINATIM = "https://nominatim.openstreetmap.org/search"
_FOSSGIS = "https://routing.openstreetmap.de"
# FOSSGIS runs one OSRM instance per profile.
_FOSSGIS_PROFILES = {"driving": ("routed-car", "driving"), "walking": ("routed-foot", "foot"),
                     "bicycling": ("routed-bike", "bike")}
_ORS_URL = "https://api.openrouteservice.org/v2/directions/{profile}/geojson"
_ORS_PROFILES = {"driving": "driving-car", "walking": "foot-walking", "bicycling": "cycling-regular"}

OSM_ATTRIBUTION = "© OpenStreetMap contributors"


@dataclass
class Place:
    label: str
    lat: float
    lon: float

    def as_dict(self) -> dict:
        return {"label": self.label, "lat": round(self.lat, 6), "lon": round(self.lon, 6)}


@dataclass
class Route:
    distance_m: float
    duration_s: float
    geometry: list[list[float]] = field(default_factory=list)   # [[lat, lon], ...]

    def as_dict(self) -> dict:
        return {"distance_m": round(self.distance_m), "duration_s": round(self.duration_s),
                "geometry": simplify(self.geometry)}


MAX_GEOMETRY_POINTS = 1200


def simplify(points: list[list[float]], epsilon: float = 0.0002,
             max_points: int = MAX_GEOMETRY_POINTS) -> list[list[float]]:
    """Shrink a polyline for the browser (Ramer–Douglas–Peucker, ~20 m
    tolerance), then thin evenly if it is still too long. Endpoints are kept."""
    n = len(points)
    if n <= 2:
        return points
    keep = [False] * n
    keep[0] = keep[-1] = True
    stack = [(0, n - 1)]
    while stack:
        i, j = stack.pop()
        (y1, x1), (y2, x2) = points[i], points[j]
        dx, dy = x2 - x1, y2 - y1
        norm = (dx * dx + dy * dy) ** 0.5
        best, idx = -1.0, -1
        for k in range(i + 1, j):
            y, x = points[k]
            d = abs(dy * (x - x1) - dx * (y - y1)) / norm if norm else ((x - x1) ** 2 + (y - y1) ** 2) ** 0.5
            if d > best:
                best, idx = d, k
        if idx > 0 and best > epsilon:
            keep[idx] = True
            stack += [(i, idx), (idx, j)]
    out = [p for p, k in zip(points, keep, strict=True) if k]
    if len(out) > max_points:
        step = len(out) / (max_points - 1)
        out = [out[int(i * step)] for i in range(max_points - 1)] + [out[-1]]
    return out


class RoutingError(Exception):
    """Provider unreachable, refused, or answered with something unusable."""


class RoutingProvider:
    """Interface: ``route`` returns 0+ routes, or raises RoutingError."""

    name = "none"
    attribution = ""
    modes: tuple[str, ...] = ()

    def supports(self, mode: str) -> bool:
        return mode in self.modes

    def route(self, start: Place, end: Place, mode: str, *, alternatives: bool = True) -> list[Route]:
        raise RoutingError("no routing provider configured")


class NoRouting(RoutingProvider):
    """Always defers to Google Maps."""


def _http_json(url: str, *, data: bytes | None = None, headers: dict | None = None) -> dict:
    req = urllib.request.Request(url, data=data, headers={"User-Agent": _UA, **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT) as r:
            return json.loads(r.read(5_000_000).decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RoutingError(f"HTTP {e.code}") from None
    except (OSError, ValueError) as e:
        raise RoutingError(type(e).__name__) from None


class OSRMProvider(RoutingProvider):
    """OSRM HTTP API (v1). Default: FOSSGIS public servers, which ask for fair
    use (no bulk requests) and OpenStreetMap attribution."""

    name = "osrm"
    attribution = "Routing: OSRM / FOSSGIS · " + OSM_ATTRIBUTION
    modes = ("driving", "walking", "bicycling")
    _min_gap = 1.0

    def __init__(self, base_url: str = ""):
        self.base_url = (base_url or _FOSSGIS).rstrip("/")
        self._lock = threading.Lock()
        self._last = 0.0

    def _url(self, start: Place, end: Place, mode: str, alternatives: bool) -> str:
        coords = f"{start.lon:.6f},{start.lat:.6f};{end.lon:.6f},{end.lat:.6f}"
        q = urllib.parse.urlencode({"overview": "full", "geometries": "geojson",
                                    "alternatives": "true" if alternatives else "false",
                                    "steps": "false"})
        if self.base_url == _FOSSGIS:
            path, profile = _FOSSGIS_PROFILES[mode]
            return f"{self.base_url}/{path}/route/v1/{profile}/{coords}?{q}"
        profile = {"driving": "driving", "walking": "foot", "bicycling": "bike"}[mode]
        return f"{self.base_url}/route/v1/{profile}/{coords}?{q}"

    def route(self, start: Place, end: Place, mode: str, *, alternatives: bool = True) -> list[Route]:
        if not self.supports(mode):
            raise RoutingError(f"mode {mode} not supported")
        with self._lock:                       # fair use: at most ~1 request/s
            wait = self._min_gap - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
        d = _http_json(self._url(start, end, mode, alternatives))
        if d.get("code") == "NoRoute":
            return []
        if d.get("code") != "Ok":
            raise RoutingError(str(d.get("code") or "bad response"))
        routes = []
        for r in d.get("routes") or []:
            coords = (r.get("geometry") or {}).get("coordinates") or []
            routes.append(Route(float(r.get("distance") or 0), float(r.get("duration") or 0),
                                [[round(c[1], 5), round(c[0], 5)] for c in coords]))
        return routes


class ORSProvider(RoutingProvider):
    """OpenRouteService (needs a free API key, kept server-side)."""

    name = "ors"
    attribution = "Routing: openrouteservice.org · " + OSM_ATTRIBUTION
    modes = ("driving", "walking", "bicycling")

    def __init__(self, api_key: str):
        self.api_key = api_key

    def route(self, start: Place, end: Place, mode: str, *, alternatives: bool = True) -> list[Route]:
        if not self.supports(mode):
            raise RoutingError(f"mode {mode} not supported")
        body: dict = {"coordinates": [[start.lon, start.lat], [end.lon, end.lat]]}
        if alternatives:
            body["alternative_routes"] = {"target_count": 3, "share_factor": 0.6, "weight_factor": 1.6}
        d = _http_json(_ORS_URL.format(profile=_ORS_PROFILES[mode]),
                       data=json.dumps(body).encode(),
                       headers={"Authorization": self.api_key, "Content-Type": "application/json",
                                "Accept": "application/geo+json"})
        routes = []
        for f in d.get("features") or []:
            s = (f.get("properties") or {}).get("summary") or {}
            coords = (f.get("geometry") or {}).get("coordinates") or []
            if not coords:
                continue
            routes.append(Route(float(s.get("distance") or 0), float(s.get("duration") or 0),
                                [[round(c[1], 5), round(c[0], 5)] for c in coords]))
        return routes


def get_provider() -> RoutingProvider:
    """The configured provider (read fresh from the environment)."""
    name = os.environ.get("SARA_ROUTING_PROVIDER", "osrm").strip().lower() or "osrm"
    if name == "none":
        return NoRouting()
    if name == "ors":
        key = os.environ.get("ORS_API_KEY", "").strip()
        return ORSProvider(key) if key else NoRouting()
    return _osrm_singleton(os.environ.get("SARA_OSRM_URL", "").strip())


_osrm_cache: dict[str, OSRMProvider] = {}


def _osrm_singleton(base: str) -> OSRMProvider:
    # One instance per URL so its fair-use throttle is shared by all requests.
    if base not in _osrm_cache:
        _osrm_cache[base] = OSRMProvider(base)
    return _osrm_cache[base]


# --- geocoding (Nominatim) --------------------------------------------------------

_geo_cache: OrderedDict[str, Place | None] = OrderedDict()
_geo_lock = threading.Lock()
_GEO_CACHE_MAX = 256


_COORDS_RE = re.compile(r"^\s*(-?\d{1,3}(?:\.\d+)?)\s*,\s*(-?\d{1,3}(?:\.\d+)?)\s*$")


def parse_coords(text: str) -> tuple[float, float] | None | bool:
    """"28.5706, 77.3272" -> (lat, lon). False if it looks like coordinates but
    is out of range (lat -90..90, lon -180..180); None if it isn't coordinates."""
    m = _COORDS_RE.match(text or "")
    if not m:
        return None
    lat, lon = float(m.group(1)), float(m.group(2))
    if not (-90 <= lat <= 90 and -180 <= lon <= 180):
        return False
    return lat, lon


def geocode(query: str) -> Place | None:
    """Best match for a place name, or None. Cached; respects Nominatim's
    1 request/second policy (shared with geo.reverse). Typed coordinates
    ("28.5706, 77.3272") are used as they are, with no lookup."""
    from .geo import nominatim_turn

    q = " ".join((query or "").split())[: navigation.MAX_PLACE_CHARS]
    if not q:
        return None
    pt = parse_coords(q)
    if pt is False:
        return None                       # "123, 456": not a real place
    if pt:
        return Place(f"{pt[0]:.5f}, {pt[1]:.5f}", pt[0], pt[1])
    key = q.lower()
    with _geo_lock:
        if key in _geo_cache:
            _geo_cache.move_to_end(key)
            return _geo_cache[key]
    params = {"q": q, "format": "jsonv2", "limit": "1", "accept-language": "en"}
    countries = os.environ.get("SARA_GEOCODER_COUNTRIES", "").strip()
    if countries:
        params["countrycodes"] = countries
    nominatim_turn()
    try:
        d = _http_json(_NOMINATIM + "?" + urllib.parse.urlencode(params))
    except RoutingError:
        return None           # network trouble: don't cache, try again next time
    place = None
    if isinstance(d, list) and d:
        try:
            name = (d[0].get("name") or d[0].get("display_name") or q).strip()
            place = Place(name or q, float(d[0]["lat"]), float(d[0]["lon"]))
        except (KeyError, TypeError, ValueError):
            place = None
    with _geo_lock:
        _geo_cache[key] = place
        while len(_geo_cache) > _GEO_CACHE_MAX:
            _geo_cache.popitem(last=False)
    return place


# --- route planning ---------------------------------------------------------------

_route_cache: OrderedDict[tuple, list[Route]] = OrderedDict()
_ROUTE_CACHE_MAX = 64
_ROUTE_CACHE_TTL = 600.0
_route_times: dict[tuple, float] = {}


def _cached_route(provider: RoutingProvider, start: Place, end: Place, mode: str) -> list[Route]:
    key = (provider.name, round(start.lat, 4), round(start.lon, 4), round(end.lat, 4),
           round(end.lon, 4), mode)
    now = time.monotonic()
    with _geo_lock:
        if key in _route_cache and now - _route_times.get(key, 0) < _ROUTE_CACHE_TTL:
            return _route_cache[key]
    routes = provider.route(start, end, mode, alternatives=True)
    with _geo_lock:
        _route_cache[key] = routes
        _route_times[key] = now
        while len(_route_cache) > _ROUTE_CACHE_MAX:
            old, _ = _route_cache.popitem(last=False)
            _route_times.pop(old, None)
    return routes


def plan_route(destination: str, origin: str = "", mode: str = navigation.DEFAULT_MODE,
               origin_point: tuple[float, float] | None = None) -> dict:
    """Resolve places, ask the provider for routes, and always include Google
    Maps links. ``origin_point`` is the user's consented browser position; it is
    used for this request only and never stored or logged.

    ``status`` is one of: ok | no_route | provider_unavailable | transit_external |
    origin_unknown | destination_not_found | origin_not_found.
    """
    mode = navigation.normalize_mode(mode)
    destination = " ".join((destination or "").split())[: navigation.MAX_PLACE_CHARS]
    origin = " ".join((origin or "").split())[: navigation.MAX_PLACE_CHARS]
    # Google needs a text origin; with only GPS, "lat,lon" works and Google
    # also accepts a blank origin (it then uses the phone's own location).
    g_origin = origin or (f"{origin_point[0]:.5f},{origin_point[1]:.5f}" if origin_point else "")
    out: dict = {
        "mode": mode, "origin": origin, "destination": destination,
        "source": None, "target": None, "routes": [],
        "google_url": navigation.directions_url(destination, g_origin, mode),
        "navigate_url": navigation.directions_url(destination, g_origin, mode, navigate=True),
        "provider": None, "attribution": OSM_ATTRIBUTION,
    }
    if not destination:
        return {**out, "ok": False, "status": "destination_not_found"}

    target = geocode(destination)
    if target is None:
        return {**out, "ok": False, "status": "destination_not_found"}
    out["target"] = target.as_dict()

    if origin:
        start = geocode(origin)
        if start is None:
            return {**out, "ok": False, "status": "origin_not_found"}
    elif origin_point:
        start = Place("Your location", origin_point[0], origin_point[1])
    else:
        return {**out, "ok": True, "status": "origin_unknown"}
    out["source"] = start.as_dict()

    if mode == "transit":
        return {**out, "ok": True, "status": "transit_external"}
    provider = get_provider()
    out["provider"] = provider.name
    if not provider.supports(mode):
        return {**out, "ok": True, "status": "provider_unavailable"}
    try:
        routes = _cached_route(provider, start, target, mode)
    except RoutingError:
        return {**out, "ok": True, "status": "provider_unavailable"}
    out["attribution"] = provider.attribution or OSM_ATTRIBUTION
    if not routes:
        return {**out, "ok": True, "status": "no_route"}
    out["routes"] = [r.as_dict() for r in routes[:3]]
    return {**out, "ok": True, "status": "ok"}
