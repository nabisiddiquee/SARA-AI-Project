from __future__ import annotations

import json
import os
import re
import socket
import threading
import time
import urllib.request
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from time import monotonic, perf_counter, sleep

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from . import cloud, security
from . import navigation as _nav
from .actions import dispatch_command
from .events import emit, list_events
from .tts import set_muted


def _lan_ip() -> str:
    """Best-effort local network IP of this machine."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))  # no packets sent; just picks the right interface
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


_NETINFO_TTL = 600.0
_netinfo_cache: dict = {"at": -_NETINFO_TTL, "data": None}


def _netinfo() -> dict:
    """LAN IP plus public IP and its approximate location (ip-api.com, free,
    no key). The lookup is cached for 10 minutes; on failure only the LAN IP
    is returned."""
    now = monotonic()
    if _netinfo_cache["data"] and now - _netinfo_cache["at"] < _NETINFO_TTL:
        return {**_netinfo_cache["data"], "lan_ip": _lan_ip()}
    data: dict = {}
    try:
        url = ("http://ip-api.com/json/?fields=status,query,city,regionName,"
               "country,countryCode,lat,lon,isp,timezone")
        with urllib.request.urlopen(url, timeout=5) as r:
            j = json.loads(r.read().decode("utf-8"))
        if j.get("status") == "success":
            data = {
                "public_ip": j.get("query"), "city": j.get("city"),
                "region": j.get("regionName"), "country": j.get("country"),
                "country_code": j.get("countryCode"), "lat": j.get("lat"),
                "lon": j.get("lon"), "isp": j.get("isp"), "timezone": j.get("timezone"),
            }
            _netinfo_cache.update(at=now, data=data)
    except Exception:  # noqa: BLE001
        pass
    return {**data, "lan_ip": _lan_ip()}


# The original SARA icon, identical to the dashboard's inline data-URI icon.
SARA_ICON_SVG = (
    b'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
    b'<circle cx="50" cy="50" r="50" fill="#10b981"/>'
    b'<text x="50" y="50" font-family="monospace" font-size="50" font-weight="bold" '
    b'text-anchor="middle" dy=".3em" fill="#050b14">S</text></svg>'
)
_ICON_PATHS = frozenset({"/favicon.ico", "/favicon.svg"})


def _login_html(*, error: bool = False, locked: bool = False, min_len: int = 0) -> str:
    """Small themed PIN login page. ``min_len`` (CLOUD_MODE) adds browser-side
    length validation; the server still checks the PIN itself."""
    length_attrs = (f' required minlength="{min_len}" title="At least {min_len} characters"'
                    if min_len else "")
    if locked:
        err = '<div class="err">Too many attempts — wait a few minutes and try again.</div>'
    elif error:
        err = '<div class="err">Wrong PIN — try again.</div>'
    else:
        err = '<div class="err"></div>'
    return f"""
<!doctype html>
<html lang="en"><head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<title>SARA_OS // LOCKED</title>
<link rel="icon" type="image/svg+xml" href="/favicon.svg">
<style>
  * {{ box-sizing: border-box; margin: 0; padding: 0; }}
  body {{
    height: 100vh; display: flex; align-items: center; justify-content: center;
    font-family: 'JetBrains Mono', ui-monospace, monospace;
    background: radial-gradient(circle at center, #0a1424, #050b14);
    color: #a7f3d0;
  }}
  .card {{
    width: min(360px, 90vw); padding: 32px;
    background: rgba(10,20,35,0.7); border: 1px solid rgba(16,185,129,0.3);
    border-radius: 14px; box-shadow: 0 0 40px rgba(16,185,129,0.25); text-align: center;
  }}
  .title {{ font-size: 20px; font-weight: 700; letter-spacing: 3px; color: #10b981;
    text-shadow: 0 0 12px rgba(16,185,129,0.6); margin-bottom: 6px; }}
  .sub {{ font-size: 11px; letter-spacing: 1px; color: #059669; margin-bottom: 20px; }}
  input {{ width: 100%; padding: 14px; text-align: center; letter-spacing: 6px; font-size: 18px;
    background: rgba(0,0,0,0.4); border: 1px solid rgba(255,255,255,0.1); border-radius: 8px;
    color: #a7f3d0; outline: none; font-family: inherit; }}
  input:focus {{ border-color: #10b981; box-shadow: 0 0 15px rgba(16,185,129,0.3); }}
  button {{ width: 100%; margin-top: 16px; padding: 14px; cursor: pointer; font-weight: 700;
    letter-spacing: 2px; text-transform: uppercase; background: rgba(16,185,129,0.15);
    border: 1px solid #10b981; border-radius: 8px; color: #10b981; font-family: inherit; }}
  button:hover {{ background: rgba(16,185,129,0.25); box-shadow: 0 0 15px rgba(16,185,129,0.4); }}
  .err {{ min-height: 18px; margin-top: 12px; font-size: 11px; color: #ef4444; letter-spacing: 1px; }}
  /* PIN field with show/hide, loader, progress and status (all screen sizes). */
  .pinwrap {{ position: relative; }}
  .pinwrap input {{ padding-left: 48px; padding-right: 48px; }}
  .eye {{ position: absolute; right: 4px; top: 50%; transform: translateY(-50%); width: 44px; height: 44px;
    margin: 0; padding: 0; min-height: 0; display: grid; place-items: center; border: 0; border-radius: 10px;
    background: none; color: #6ee7b7; letter-spacing: 0; text-transform: none; box-shadow: none; }}
  .eye:hover {{ background: rgba(16,185,129,0.12); box-shadow: none; }}
  .eye svg {{ width: 20px; height: 20px; }} .eye .off {{ display: none; }}
  .eye[aria-pressed="true"] .on {{ display: none; }} .eye[aria-pressed="true"] .off {{ display: block; }}
  #unlockBtn {{ position: relative; display: flex; align-items: center; justify-content: center; gap: 10px; }}
  #unlockBtn .spin {{ display: none; width: 18px; height: 18px; border-radius: 50%; border: 2px solid currentColor;
    border-right-color: transparent; animation: spin .8s linear infinite; }}
  #unlockBtn:disabled {{ cursor: progress; opacity: 0.95; }}
  .bar {{ height: 3px; margin-top: 14px; border-radius: 3px; overflow: hidden; background: rgba(16,185,129,0.12); visibility: hidden; }}
  .bar i {{ display: block; height: 100%; width: 40%; border-radius: 3px; background: linear-gradient(90deg, #10b981, #22d3ee); }}
  .msg {{ min-height: 0; margin-top: 10px; font-size: 12px; line-height: 1.45; color: #6ee7b7; letter-spacing: 0.3px; }}
  .msg:empty {{ margin: 0; }}
  body.auth #unlockBtn .spin {{ display: block; }}
  body.auth #unlockBtn {{ opacity: 1 !important; color: #6ee7b7 !important; background: rgba(16,185,129,0.22) !important; border-color: #10b981 !important; }}
  body.auth .bar {{ visibility: visible; }}
  body.auth .bar i {{ animation: slide 1.1s ease-in-out infinite; }}
  body.auth .card {{ box-shadow: 0 0 60px rgba(16,185,129,0.35); }}
  body.auth .err {{ visibility: hidden; }}
  @keyframes spin {{ to {{ transform: rotate(360deg); }} }}
  @keyframes slide {{ 0% {{ transform: translateX(-110%); }} 100% {{ transform: translateX(260%); }} }}
  @media (prefers-reduced-motion: reduce) {{ body.auth .bar i {{ animation-duration: 2.4s; }} }}
  /* Light theme (same "theme" setting as the dashboard). */
  :root[data-theme="light"] body {{ background: radial-gradient(circle at center, #f4f8fc, #e3ebf5); color: #065f46; }}
  :root[data-theme="light"] .card {{ background: rgba(255,255,255,0.92); border-color: rgba(5,150,105,0.3); box-shadow: 0 10px 40px rgba(15,23,42,0.12); }}
  :root[data-theme="light"] .title {{ color: #047857; text-shadow: none; }}
  :root[data-theme="light"] .sub, :root[data-theme="light"] .msg {{ color: #047857; }}
  :root[data-theme="light"] input {{ background: #fff; color: #0f172a; border-color: rgba(15,23,42,0.18); }}
  :root[data-theme="light"] .eye {{ color: #047857; }}
  :root[data-theme="light"] .err {{ color: #b91c1c; }}
  :root[data-theme="light"] button[type=submit] {{ color: #065f46; }}
  /* Phones: a full-height, thumb-friendly unlock screen (desktop unchanged). */
  @media (max-width: 767px), (orientation: landscape) and (max-height: 500px) and (max-width: 1000px) {{
    body {{ height: auto; min-height: 100vh; min-height: 100dvh;
      padding: max(24px, env(safe-area-inset-top)) max(16px, env(safe-area-inset-right))
               max(24px, env(safe-area-inset-bottom)) max(16px, env(safe-area-inset-left));
      background: radial-gradient(120% 60% at 50% 0%, rgba(16,185,129,0.16), transparent 60%), #050b14; }}
    .card {{ width: min(400px, 100%); padding: 32px 22px 26px; border-radius: 22px; }}
    .card::before {{ content: ""; display: block; width: 76px; height: 76px; margin: 0 auto 18px; border-radius: 50%;
      background: radial-gradient(circle at 34% 28%, #d1fae5 0%, #6ee7b7 10%, #10b981 30%, #0891b2 58%, #0c2d4d 85%);
      box-shadow: 0 0 34px rgba(34,211,238,0.45), 0 0 70px rgba(16,185,129,0.25); }}
    .title {{ font-size: 26px; letter-spacing: 5px; }}
    .sub {{ font-size: 13px; letter-spacing: 1.5px; margin-bottom: 24px; color: #34d399; }}
    input {{ height: 56px; font-size: 22px; border-radius: 14px; }}
    button {{ min-height: 54px; margin-top: 14px; font-size: 15px; border-radius: 14px;
      background: linear-gradient(135deg, #10b981, #22d3ee); color: #04121a; border: 0; }}
    .err {{ font-size: 13px; }}
    .msg {{ font-size: 13px; }}
    :root[data-theme="light"] body {{ background: radial-gradient(120% 60% at 50% 0%, rgba(16,185,129,0.14), transparent 60%), #eef3f9; }}
    :root[data-theme="light"] button[type=submit] {{ color: #04121a; }}
    body.auth #unlockBtn {{ color: #04121a !important; background: linear-gradient(135deg, #10b981, #22d3ee) !important; border: 0 !important; }}
  }}
  @media (orientation: landscape) and (max-height: 500px) and (max-width: 1000px) {{
    .card {{ padding: 18px 22px; }} .card::before {{ width: 44px; height: 44px; margin-bottom: 8px; }}
    .sub {{ margin-bottom: 12px; }}
  }}
</style></head>
<body>
  <form class="card" method="post" action="/login" id="loginForm">
    <div class="title">SARA_OS</div>
    <div class="sub" id="pinLabel">ENTER PIN TO UNLOCK</div>
    <div class="pinwrap">
      <input type="password" name="pin" id="pin" inputmode="numeric" autocomplete="off" enterkeyhint="go"
             aria-labelledby="pinLabel" placeholder="••••" autofocus{length_attrs}>
      <button type="button" class="eye" id="pinEye" aria-label="Show PIN" aria-pressed="false" aria-controls="pin">
        <svg class="on" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M1 12s4-7 11-7 11 7 11 7-4 7-11 7S1 12 1 12z"/><circle cx="12" cy="12" r="3"/></svg>
        <svg class="off" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17.9 17.9A10.4 10.4 0 0 1 12 19C5 19 1 12 1 12a18.5 18.5 0 0 1 5-5.9M9.9 4.2A9.6 9.6 0 0 1 12 4c7 0 11 8 11 8a18.6 18.6 0 0 1-2.2 3.2M14.1 14.1a3 3 0 1 1-4.2-4.2M1 1l22 22"/></svg>
      </button>
    </div>
    <button type="submit" id="unlockBtn"><span class="spin" aria-hidden="true"></span><span class="lbl">Unlock</span></button>
    <div class="bar" aria-hidden="true"><i></i></div>
    <div class="msg" id="loginMsg" role="status" aria-live="polite"></div>
    {err}
  </form>
<script>
(function () {{
  try {{ var t = localStorage.getItem("theme"); if (t === "light") document.documentElement.setAttribute("data-theme", "light"); }} catch (e) {{}}
  var form = document.getElementById("loginForm"), btn = document.getElementById("unlockBtn"),
      pin = document.getElementById("pin"), eye = document.getElementById("pinEye"),
      msg = document.getElementById("loginMsg"), lbl = btn.querySelector(".lbl");
  var busy = false, timers = [];
  eye.addEventListener("click", function () {{
    var show = pin.type === "password";
    pin.type = show ? "text" : "password";
    eye.setAttribute("aria-pressed", String(show));
    eye.setAttribute("aria-label", show ? "Hide PIN" : "Show PIN");
    pin.focus();
  }});
  function reset(text) {{
    busy = false; timers.forEach(clearTimeout); timers = [];
    document.body.classList.remove("auth");
    btn.disabled = false; btn.removeAttribute("aria-busy"); pin.readOnly = false;
    lbl.textContent = "Unlock"; msg.textContent = text || "";
  }}
  // The browser only fires "submit" after its own checks (e.g. minimum length) pass.
  form.addEventListener("submit", function (e) {{
    if (busy) {{ e.preventDefault(); return; }}      // no double submissions
    busy = true;
    document.body.classList.add("auth");
    lbl.textContent = "Authenticating…";
    btn.setAttribute("aria-busy", "true");
    pin.readOnly = true;                             // readOnly (not disabled) so the PIN is still sent
    setTimeout(function () {{ if (busy) btn.disabled = true; }}, 0);
    // A sleeping free server can take a while to wake up: say so, keep waiting.
    timers.push(setTimeout(function () {{ msg.textContent = "Server is waking up… this can take up to a minute."; }}, 4000));
    timers.push(setTimeout(function () {{ msg.textContent = "Still connecting… please keep this page open."; }}, 25000));
    timers.push(setTimeout(function () {{ reset("No response from the server. Check your connection and try again."); }}, 120000));
  }});
  // Coming back with the browser's Back button: start fresh.
  window.addEventListener("pageshow", function (e) {{ if (e.persisted) reset(""); }});
}})();
</script>
</body></html>
"""


# CLOUD_MODE input caps: keep AI prompts and TTS jobs a sane size.
_MAX_COMMAND_CHARS = 2000
_MAX_TTS_CHARS = 3000

_CLOUD_BANNER = """
<div id="saraCloudNote" role="status" style="position:fixed;left:50%;bottom:12px;transform:translateX(-50%);
  z-index:99999;max-width:min(560px,calc(100vw - 32px));padding:10px 36px 10px 14px;border-radius:10px;
  background:rgba(10,20,35,.92);border:1px solid rgba(34,211,238,.4);color:#cffafe;
  font:12.5px/1.45 system-ui,-apple-system,'Segoe UI',sans-serif;box-shadow:0 6px 24px rgba(0,0,0,.4)">
  &#9729;&#65039; <b>Cloud mode</b> &mdash; chat, voice, news, weather, music, radio, Quran and games work.
  Desktop controls (apps, power, files, Bluetooth, AC, WhatsApp, email) run only on your own computer.
  <button type="button" aria-label="Dismiss" onclick="this.parentNode.remove();try{sessionStorage.setItem('saraCloudNote','1')}catch(e){}"
    style="position:absolute;top:6px;right:8px;background:none;border:0;color:#67e8f9;font-size:16px;cursor:pointer">&times;</button>
</div>
<script>try{if(sessionStorage.getItem('saraCloudNote'))document.getElementById('saraCloudNote').remove()}catch(e){}</script>
"""


def _with_cloud_banner(html: str) -> str:
    """Insert the cloud-mode notice just before the page's closing </body>."""
    i = html.rfind("</body>")
    return html if i < 0 else html[:i] + _CLOUD_BANNER + html[i:]


def _clean_text(value, limit: int = 120) -> str:
    """User-entered place text: printable, single-spaced, bounded."""
    if not isinstance(value, str):
        return ""
    value = "".join(c for c in value if c.isprintable())
    return " ".join(value.split())[:limit]


def _coords(lat, lon) -> tuple[float, float] | None:
    """A valid (lat, lon) pair from JSON, or None."""
    try:
        la, lo = float(lat), float(lon)
    except (TypeError, ValueError):
        return None
    if la != la or lo != lo or not (-90 <= la <= 90 and -180 <= lo <= 180):   # NaN / range
        return None
    return la, lo


_GOOGLE_KEY_RE = re.compile(r"AIza[0-9A-Za-z_-]{35}")
_MAP_ID_RE = re.compile(r"[0-9A-Za-z_-]{1,64}")


def _google_maps_key() -> str:
    """The browser key for the Google Maps JavaScript API, if configured and
    well-formed. Restrict it in Google Cloud to this site's address and to the
    Maps JavaScript API only; it is visible to the logged-in browser by design."""
    key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    return key if _GOOGLE_KEY_RE.fullmatch(key) else ""


def _google_map_id() -> str | None:
    """Optional Map ID (Google Cloud map styling); None when not set/invalid."""
    mid = os.environ.get("GOOGLE_MAPS_MAP_ID", "").strip()
    return mid if _MAP_ID_RE.fullmatch(mid) else None


_DEFAULT_TILES = "https://tile.openstreetmap.org/{z}/{x}/{y}.png"
_DEFAULT_TILE_ATTR = ('&copy; <a href="https://www.openstreetmap.org/copyright" '
                      'target="_blank" rel="noopener">OpenStreetMap</a> contributors')


def _map_tiles() -> dict:
    """Tile layer for Leaflet. Default: OpenStreetMap's standard tiles (free,
    attribution required, light use). Override with SARA_MAP_TILE_URL /
    SARA_MAP_TILE_ATTRIBUTION for another compliant provider."""
    url = os.environ.get("SARA_MAP_TILE_URL", "").strip()
    attr = os.environ.get("SARA_MAP_TILE_ATTRIBUTION", "").strip()
    ok = url.startswith("https://") and all(k in url for k in ("{z}", "{x}", "{y}"))
    if not ok or not attr:
        url, attr = _DEFAULT_TILES, _DEFAULT_TILE_ATTR
    return {"tile_url": url, "tile_attribution": attr, "max_zoom": 19}


class _StripQueryFilter:
    """Remove query strings from uvicorn access-log lines: they can carry
    typed commands, place names or GPS coordinates."""

    def filter(self, record) -> bool:
        args = record.args
        if isinstance(args, tuple) and len(args) >= 3 and isinstance(args[2], str) and "?" in args[2]:
            record.args = (*args[:2], args[2].split("?", 1)[0], *args[3:])
        return True


def _install_access_log_privacy() -> None:
    import logging

    log = logging.getLogger("uvicorn.access")
    if not any(isinstance(f, _StripQueryFilter) for f in log.filters):
        log.addFilter(_StripQueryFilter())


def _normalize_text(text: str) -> str:
    return " ".join(text.lower().strip().split())


def create_app() -> FastAPI:
    # Load .env so SARA_PIN / SARA_MODE (and other settings) are available at
    # startup. Real environment variables (e.g. Render's) always win.
    try:
        from .ai import _load_dotenv

        dotenv_files = _load_dotenv()
    except Exception:  # noqa: BLE001
        dotenv_files = []

    is_cloud = cloud.is_cloud()

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        # New Gmail / WhatsApp message alerts (only while the server is running).
        # They read the owner's Gmail and Windows notifications, so LOCAL_MODE only.
        if not is_cloud:
            from . import captures_mail, inbox

            inbox.start()
            captures_mail.start()
        yield

    # The interactive API docs list every route; not needed on a public server.
    docs = {"docs_url": None, "redoc_url": None, "openapi_url": None} if is_cloud else {}
    app = FastAPI(title="my_python_project", version="0.1.0", lifespan=lifespan, **docs)
    app.state.mode = cloud.mode()

    # A fresh id each time the server process starts. The UI re-asks the user's
    # name whenever this changes (i.e. on every server restart).
    run_id = uuid.uuid4().hex

    # PIN lock. When SARA_PIN is set, every page/API requires a login cookie —
    # important when serving on the network (`serve --lan`). CLOUD_MODE makes it
    # mandatory: without a PIN of at least CLOUD_MIN_PIN_LENGTH characters the
    # server fails closed and serves nothing but /health.
    pin = os.environ.get("SARA_PIN", "").strip()
    misconfigured = is_cloud and len(pin) < cloud.CLOUD_MIN_PIN_LENGTH
    # Safe startup diagnostics (booleans, names and paths only; never the PIN).
    for line in cloud.auth_diagnostics(
        os.environ.get(cloud.PIN_ENV), cloud_mode=is_cloud,
        cookie_secret_present=bool(os.environ.get("SARA_SECRET_KEY", "").strip()),
        dotenv_files=dotenv_files or [],
    ):
        print(f"[sara] {line}", flush=True)
    _gkey_raw = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    print(f"[sara] GOOGLE_MAPS_KEY_PRESENT={'true' if _gkey_raw else 'false'}", flush=True)
    if _gkey_raw:
        print(f"[sara] GOOGLE_MAPS_KEY_FORMAT_VALID={'true' if _google_maps_key() else 'false'}", flush=True)
    # Cost guard: at most this many Google map loads per UTC day; 0 turns
    # Google off entirely (OpenStreetMap is used instead).
    google_daily_limit = max(0, security.env_int("SARA_GOOGLE_MAPS_DAILY_LIMIT", 300))
    maps_load_budget = security.DailyBudget(google_daily_limit)
    auth_token = security.session_token(pin, security.server_secret()) if pin else ""
    _cookie = "sara_auth"
    # Reachable without logging in.
    _open_paths = {"/login", "/health", *_ICON_PATHS}

    # Rate limits (per client, per minute). On by default in CLOUD_MODE only, so
    # LOCAL_MODE behaves exactly as before unless you opt in via the env vars.
    general_limit = security.SlidingWindowLimiter(
        security.env_int("SARA_RATE_LIMIT", 600 if is_cloud else 0), 60)
    heavy_limit = security.SlidingWindowLimiter(
        security.env_int("SARA_HEAVY_RATE_LIMIT", 30 if is_cloud else 0), 60)
    # Neural TTS is free (Edge voices) and SARA Friend now speaks sentence by sentence (one short clip
    # per sentence group), so it gets its own, larger per-IP budget instead of sharing the AI one.
    tts_limit = security.SlidingWindowLimiter(
        security.env_int("SARA_TTS_RATE_LIMIT", 90 if is_cloud else 0), 60)
    # Global daily cap on requests that may call the paid AI API.
    ai_budget = security.DailyBudget(
        security.env_int("SARA_AI_DAILY_LIMIT", 300 if is_cloud else 0))
    login_guard = security.LoginGuard()
    # Endpoints that call an AI model or a third-party service.
    _heavy_paths = {"/run", "/tts", "/remote/say", "/ac/ask", "/profile/lookup",
                    "/news/article", "/yt/search", "/geo/reverse", "/radio/stations",
                    "/maps/route", "/friend/chat", "/friend/chat/stream", "/friend/vision", "/friend/diagnose",
                    "/friend/music/search"}
    _ai_paths = {"/run", "/remote/say", "/ac/ask"}
    _max_body = 1_000_000 if is_cloud else 0       # bytes; 0 = no limit

    def _ip(request: Request) -> str:
        peer = request.client.host if request.client else None
        return security.client_ip(request.headers, peer, behind_proxy=is_cloud)

    def _too_many(retry: int, what: str = "Too many requests") -> Response:
        return JSONResponse({"ok": False, "error": f"{what}. Try again in {retry}s."},
                            status_code=429, headers={"Retry-After": str(retry)})

    # Paths that fire on a timer from the UI; logging them would flood the feed.
    _quiet_paths = {"/events", "/health", *_ICON_PATHS, "/logs/backend"}
    # Timer polls: in the BACKEND log only when they fail or are slow.
    _poll_paths = {"/bluetooth/state", "/ac/state", "/ac/history", "/ac/report", "/ac/schedule", "/remote/status", "/netinfo", "/session"}

    from . import backend_log
    backend_log.install()
    _install_access_log_privacy()

    # Small cache of rendered TTS audio so repeated phrases (e.g. the greeting)
    # replay instantly instead of hitting the neural service again.
    _tts_cache: dict[tuple[str, str, str], bytes] = {}
    _TTS_CACHE_MAX = 48

    def _secure_headers(response: Response) -> Response:
        for k, v in security.BASE_SECURITY_HEADERS.items():
            response.headers.setdefault(k, v)
        if is_cloud:
            response.headers.setdefault(*security.HSTS_HEADER)
        return response

    @app.middleware("http")
    async def gate_and_log(request: Request, call_next):
        path = request.url.path
        if path != "/health":
            early = _gate(request, path)
            if early is not None:
                return _secure_headers(early)
        # Every request goes to the BACKEND log with its status and time taken
        # (path only: query strings can carry text the user typed).
        t0 = perf_counter()
        try:
            response = await call_next(request)
        except Exception as e:  # noqa: BLE001
            backend_log.add("ERROR", "http", f"{request.method} {path} crashed · {type(e).__name__}: {e}")
            raise
        ms = (perf_counter() - t0) * 1000
        status = response.status_code
        if path not in _quiet_paths and (path not in _poll_paths or status >= 400 or ms > 1500):
            backend_log.request(request.method, path, status, ms)
        return _secure_headers(response)

    def _gate(request: Request, path: str) -> Response | None:
        """Checks run before any route. Returns a response to stop the request."""
        # CLOUD_MODE without a strong PIN: fail closed rather than go public open.
        if misconfigured and path not in _ICON_PATHS:
            return Response(
                "Sara is not configured: set SARA_PIN (at least "
                f"{cloud.CLOUD_MIN_PIN_LENGTH} characters) in the server environment.",
                status_code=503, media_type="text/plain",
            )
        ip = _ip(request)
        ok, retry = general_limit.hit(ip)
        if not ok:
            return _too_many(retry)
        if _max_body:
            try:
                size = int(request.headers.get("content-length") or 0)
            except ValueError:
                size = 0
            if size > _max_body:
                return JSONResponse({"ok": False, "error": "Request too large."}, status_code=413)
        # Enforce the PIN lock (if configured).
        if auth_token and path not in _open_paths:
            if not security.tokens_match(request.cookies.get(_cookie), auth_token):
                # Send browser page-loads to the login screen; fail API calls.
                if request.method == "GET" and path in {"/", "/sara", "/ui"}:
                    return RedirectResponse(url="/login")
                return Response("Unauthorized", status_code=401)
        # Desktop-only routes don't exist on a cloud server.
        if is_cloud and cloud.is_blocked_path(path):
            return JSONResponse(
                {"ok": False, "error": "This feature only works when Sara runs on your own computer.",
                 "mode": cloud.CLOUD_MODE},
                status_code=403,
            )
        if path in _heavy_paths:
            ok, retry = (tts_limit if path == "/tts" else heavy_limit).hit(ip)
            if not ok:
                return _too_many(retry)
            if path in _ai_paths and request.method == "POST" and not ai_budget.take():
                return _too_many(3600, "Daily AI request limit reached")
        return None

    @app.get("/login", response_class=HTMLResponse)
    def login_page(error: int = 0):
        if not auth_token:
            return RedirectResponse(url="/sara")
        return _login_html(error=error == 1, locked=error == 2,
                           min_len=cloud.CLOUD_MIN_PIN_LENGTH if is_cloud else 0)

    @app.post("/login")
    async def login_submit(request: Request):
        # Parse the urlencoded form body directly (avoids a python-multipart dep).
        from urllib.parse import parse_qs

        if not auth_token:
            return RedirectResponse(url="/sara", status_code=303)
        ip = _ip(request)
        if login_guard.blocked(ip):
            backend_log.add("WARNING", "auth", "Login locked: too many wrong PINs")
            return RedirectResponse(url="/login?error=2", status_code=303)
        body = (await request.body()).decode("utf-8", "ignore")
        entered = (parse_qs(body).get("pin", [""])[0]).strip()
        given = security.session_token(entered, security.server_secret())
        if security.tokens_match(given, auth_token):
            resp = RedirectResponse(url="/sara", status_code=303)
            resp.set_cookie(
                _cookie, auth_token, httponly=True, samesite="lax",
                secure=is_cloud,           # cloud is HTTPS-only; LAN stays plain HTTP
                max_age=60 * 60 * 24 * 30,
            )
            return resp
        login_guard.failed(ip)
        backend_log.add("WARNING", "auth", "Wrong PIN entered")
        return RedirectResponse(url="/login?error=1", status_code=303)

    @app.get("/logout")
    def logout():
        resp = RedirectResponse(url="/login" if auth_token else "/sara")
        resp.delete_cookie(_cookie)
        return resp

    # Redirect root (and the old /ui path) to the Sara dashboard. Registered here
    # (not on the module-level app) so `--factory` deployments get them too.
    @app.get("/", response_class=RedirectResponse)
    def root_redirect():
        return RedirectResponse(url="/sara")

    @app.get("/ui", response_class=RedirectResponse)
    def ui_redirect():
        return RedirectResponse(url="/sara")

    # Liveness probe for Render's healthCheckPath and external uptime monitors
    # (cron-job.org). Deliberately trivial: no AI calls, no database, no
    # network I/O, no secrets or version/host details — it only proves the
    # process is up and serving requests. Open without the PIN (see
    # _open_paths) and kept out of the request log (see _quiet_paths).
    # HEAD is accepted too, since some monitors probe with HEAD.
    @app.api_route("/health", methods=["GET", "HEAD"], include_in_schema=False)
    def health():
        return JSONResponse(
            {"ok": True, "status": "healthy"},
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/netinfo")
    def netinfo():
        return _netinfo()

    # --- Notebook: .txt files in the project's notes/ folder ---------------
    @app.get("/notes")
    def notes_list():
        from . import notes

        return {"ok": True, "notes": notes.list_notes(), "new_name": notes.new_name()}

    @app.get("/notes/get")
    def notes_get(name: str):
        from . import notes

        return notes.read(name)

    @app.post("/notes/save")
    async def notes_save(request: Request):
        from . import notes

        body = await request.json()
        try:
            return notes.save(str(body.get("name") or ""), str(body.get("text") or ""),
                              body.get("old_name") or None, bool(body.get("is_new")))
        except OSError as e:
            return {"ok": False, "error": str(e)}

    @app.post("/notes/delete")
    def notes_delete(name: str):
        from . import notes

        return notes.delete(name)

    # Real place name for the browser's precise (GPS / Wi-Fi) position; the
    # IP-based city in /netinfo is only the internet provider's hub.
    @app.get("/geo/reverse")
    def geo_reverse(lat: float, lon: float):
        from .geo import reverse

        return reverse(lat, lon)

    # --- Smart Maps & Navigation ---------------------------------------------
    # Leaflet is vendored (src/my_python_project/static/leaflet) so the
    # dashboard loads no third-party script. Only these two files are served.
    _static_dir = Path(__file__).resolve().parent / "static" / "leaflet"
    _static_files = {"leaflet.js": "text/javascript", "leaflet.css": "text/css"}

    @app.get("/static/leaflet/{name}")
    def leaflet_asset(name: str):
        if name not in _static_files:
            return Response(status_code=404)
        return Response((_static_dir / name).read_bytes(), media_type=_static_files[name],
                        headers={"Cache-Control": "public, max-age=604800"})

    @app.get("/maps/config")
    def maps_config():
        from . import routing

        tiles = _map_tiles()
        provider = routing.get_provider()
        nearby = [{"category": k, "label": _nav.category_label(k, hi=False),
                   "label_hi": _nav.category_label(k, hi=True), "google_url": _nav.nearby_url(k)}
                  for k in _nav.CATEGORIES]
        out = {"ok": True, **tiles, "provider": provider.name,
               "routed_modes": list(provider.modes),
               "modes": list(_nav.MODES), "center": [22.5, 79.0], "zoom": 5,
               "nearby": [n for n in nearby if _nav.is_valid_maps_url(n["google_url"])],
               "engine": "osm", "google_maps_key": None, "google_map_id": None}
        # Google Maps JavaScript API: the browser key goes only to logged-in
        # pages (this route is behind the PIN), only if it looks like a real
        # key, and only within a daily map-load budget (cost guard). The page
        # fetches this once and loads the map only when the user opens it.
        key = _google_maps_key()
        if key and google_daily_limit > 0 and maps_load_budget.take():
            out.update(engine="google", google_maps_key=key, google_map_id=_google_map_id())
        elif key:
            out["engine_note"] = "google_daily_limit"
        return out

    @app.post("/maps/route")
    async def maps_route(request: Request):
        """Plan a route. POST + JSON so places and coordinates never appear in
        URLs or access logs. The browser position is used for this request only."""
        from starlette.concurrency import run_in_threadpool

        from . import routing

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "status": "bad_request"}, status_code=400)
        dest = _clean_text(body.get("destination"))
        origin = _clean_text(body.get("origin"))
        mode = _nav.normalize_mode(str(body.get("mode") or ""))
        point = _coords(body.get("origin_lat"), body.get("origin_lon"))
        result = await run_in_threadpool(routing.plan_route, dest, origin, mode, point)
        for key in ("google_url", "navigate_url"):
            if not _nav.is_valid_maps_url(result.get(key) or ""):
                result[key] = None
        return result

    # --- SARA Friend (Gemini companion) -------------------------------------------
    # The browser keeps the conversation and memories; the server keeps neither and
    # never logs message text. Actions come only from parsing the user's own words.
    from . import friend as _friend

    _friend_settings = _friend.Settings.from_env()
    _friend_budget = _friend.Budget(_friend_settings.daily_limit)
    _vision_budget = _friend.Budget(_friend_settings.vision_daily_limit)
    _friend_cool = _friend.Cooldown(_friend_settings.cooldown_s)
    _FRIEND_HTTP = {"ok": 200, "no_key": 200, "blocked": 200, "quota": 429, "rate_limited": 429,
                    "too_large": 413, "bad_image": 400, "auth": 502, "model_unavailable": 502,
                    "invalid_request": 502, "service": 503, "timeout": 504, "network": 503,
                    "sdk_missing": 503, "error": 503}
    _friend.log_config(_friend_settings)    # GEMINI_KEY_PRESENT / GEMINI_MODEL (never the key)

    @app.get("/friend/config")
    def friend_config():
        s = _friend_settings
        return {"enabled": _friend.has_key(), "model": s.model, "vision_model": s.vision_model,
                "max_history_turns": s.history_turns, "idle_seconds": s.idle_s,
                "daily_limit": s.daily_limit, "vision_daily_limit": s.vision_daily_limit,
                "max_memories": _friend.MAX_MEMORY_ITEMS, "max_image_bytes": _friend.MAX_IMAGE_BYTES}

    @app.get("/friend/diagnose")
    async def friend_diagnose(request: Request):
        # Login-protected and rate-limited like the other AI routes; returns sanitized fields only.
        from starlette.concurrency import run_in_threadpool

        gate = _friend_gate(request, _friend_budget)
        if gate is not None:
            return gate
        return await run_in_threadpool(_friend.diagnose, _friend_settings)

    def _friend_gate(request: Request, budget):
        left = _friend_cool.wait_left(_ip(request))
        if left > 0:
            return JSONResponse({"ok": False, "status": "rate_limited", "retry_after": round(left, 1),
                                 "text": "Ek pal ruk jaiye... · One moment, please."}, status_code=429)
        if not budget.take():
            return JSONResponse({"ok": False, "status": "quota", "text": _friend._msg("quota", "en"),
                                 "text_hi": _friend._msg("quota", "hi")}, status_code=429)
        return None

    from . import friend_lang as _flang

    def _neural_voice(lang: str, choice: str = "") -> str:
        from .neural_tts import FRIEND_VOICES, pick_voice

        return choice if choice in FRIEND_VOICES else pick_voice(_flang.tts_voice_lang(lang), "female")

    async def _friend_body(request: Request):
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return None, None, None, None, JSONResponse({"ok": False, "status": "bad_request"}, status_code=400)
        message = " ".join(str(body.get("message") or "").split())[:_friend.MAX_MESSAGE_CHARS]
        if not message:
            return None, None, None, None, JSONResponse({"ok": False, "status": "bad_request"}, status_code=400)
        setting = str(body.get("lang") or "auto")
        setting = setting if setting in _friend.LANGS else "auto"
        # This turn's language: a manual setting wins; otherwise the message itself, an explicit
        # request ("Can we speak in English?") or, for "ok"/"haan", the previous turn's language.
        turn = _flang.resolve(message, setting, str(body.get("prev_lang") or ""), body.get("input") == "voice")
        lang = turn["lang"]
        turn["voice"] = _neural_voice(lang, str(body.get("voice") or ""))
        body["_turn"] = turn
        music = body.get("music") if isinstance(body.get("music"), dict) else None
        action = _friend.route_message(message, music)
        if action and action.get("type") == "maps" and action.get("action") == "search":
            action["google_url"] = _nav.search_url(action["query"])
        if action and action.get("type") != "suggest_travel":
            # A tool / music request: the browser runs it with SARA's existing handlers. No AI call.
            return body, message, lang, action, {"ok": True, "status": "action", "action": action,
                                                 "lang": _friend.detect_language(message), "turn": turn}
        return body, message, lang, action, None

    @app.post("/friend/chat/stream")
    async def friend_chat_stream(request: Request):
        """Like /friend/chat, but the reply streams as NDJSON lines while Gemini writes it:
        {"t":"delta","text":...} ... then {"t":"done", ok, status, text, ...}. Actions (tools, music)
        answer at once with the plain JSON of /friend/chat, without any AI call."""
        from fastapi.responses import StreamingResponse
        from starlette.concurrency import iterate_in_threadpool

        body, message, lang, action, early = await _friend_body(request)
        if early is not None:
            return early
        gate = _friend_gate(request, _friend_budget)
        if gate is not None:
            return gate
        t0 = perf_counter()
        events = _friend.chat_stream(message, history=body.get("history"), lang=lang,
                                     memories=body.get("memories"),
                                     mode="camera" if body.get("camera") else "", settings=_friend_settings)

        def lines():
            yield json.dumps({"t": "meta", "turn": body["_turn"]}, ensure_ascii=False) + "\n"
            for kind, data in events:
                if kind == "delta":
                    yield json.dumps({"t": "delta", "text": data}, ensure_ascii=False) + "\n"
                    continue
                out = {"t": "done", "ok": data.ok, "status": data.status, "text": data.text, **data.meta,
                       "turn": body["_turn"],
                       "server_ms": round((perf_counter() - t0) * 1000)}
                if data.ok:
                    offer = _friend.music_offer(message, data.text)
                    if offer:
                        out["music_offer"] = offer
                if action:
                    out["suggest"] = [{"type": "open", "app": "maps", "label": "Open Maps"}]
                yield json.dumps(out, ensure_ascii=False) + "\n"

        return StreamingResponse(iterate_in_threadpool(lines()), media_type="application/x-ndjson",
                                 headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"})

    @app.post("/friend/warm")
    def friend_warm():
        threading.Thread(target=_friend.warm, args=(_friend_settings,), daemon=True).start()
        return {"ok": True}

    _music_cool = _friend.Cooldown(0.4)

    @app.get("/friend/music/search")
    async def friend_music_search(request: Request, q: str = "", mood: str = "", limit: int = 15):
        """Playable tracks from authorized, keyless sources (Apple previews, Audius full tracks)."""
        from starlette.concurrency import run_in_threadpool

        from . import friend_music

        if _music_cool.wait_left(_ip(request)) > 0:
            return JSONResponse({"ok": False, "tracks": [], "error": "rate_limited"}, status_code=429)
        res = await run_in_threadpool(friend_music.search, q[:80], mood[:20], max(1, min(limit, 30)))
        return JSONResponse(res, headers={"Cache-Control": "no-store"})

    @app.post("/friend/chat")
    async def friend_chat(request: Request):
        from starlette.concurrency import run_in_threadpool

        body, message, lang, action, early = await _friend_body(request)
        if early is not None:
            return early
        gate = _friend_gate(request, _friend_budget)
        if gate is not None:
            return gate
        reply = await run_in_threadpool(
            _friend.chat, message, history=body.get("history"), lang=lang,
            memories=body.get("memories"), mode="camera" if body.get("camera") else "",
            settings=_friend_settings)
        out = {"ok": reply.ok, "status": reply.status, "text": reply.text, **reply.meta, "turn": body["_turn"]}
        if reply.ok and _friend.music_offer(message, reply.text):
            out["music_offer"] = _friend.music_offer(message, reply.text)
        if action:
            out["suggest"] = [{"type": "open", "app": "maps", "label": "Open Maps"}]
        return JSONResponse(out, status_code=_FRIEND_HTTP.get(reply.status, 503))

    @app.post("/friend/vision")
    async def friend_vision(request: Request):
        """Analyse ONE photo the user explicitly chose to share. Nothing is stored or logged."""
        from starlette.concurrency import run_in_threadpool

        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = None
        if not isinstance(body, dict):
            return JSONResponse({"ok": False, "status": "bad_request"}, status_code=400)
        if body.get("consent") is not True:
            return JSONResponse({"ok": False, "status": "consent_required"}, status_code=400)
        image = str(body.get("image") or "")
        if len(image) > _friend.MAX_IMAGE_BYTES * 4 // 3 + 16:
            return JSONResponse({"ok": False, "status": "too_large"}, status_code=413)
        gate = _friend_gate(request, _vision_budget)
        if gate is not None:
            return gate
        reply = await run_in_threadpool(
            _friend.vision, image, str(body.get("mime") or ""), str(body.get("question") or ""),
            lang=str(body.get("lang") or "auto"), settings=_friend_settings)
        code = _FRIEND_HTTP.get(reply.status, 503)
        return JSONResponse({"ok": reply.ok, "status": reply.status, "text": reply.text, **reply.meta},
                            status_code=code)

    @app.get("/maps/nearby")
    def maps_nearby(category: str):
        """Google Maps search for a nearby category. "near me" lets Google use
        the user's own device location; the server never needs it."""
        cat = category.strip().lower()
        if cat not in _nav.CATEGORIES:
            return JSONResponse({"ok": False, "error": "unknown category"}, status_code=400)
        url = _nav.nearby_url(cat)
        return {"ok": _nav.is_valid_maps_url(url), "category": cat,
                "label": _nav.category_label(cat, hi=False),
                "label_hi": _nav.category_label(cat, hi=True),
                "google_url": url if _nav.is_valid_maps_url(url) else None}

    # Info card beside the camera circle, built from what the user types
    # (link / name / question) — never from the face itself.
    @app.get("/profile/lookup")
    def profile_lookup(q: str, lang: str = "en"):
        from .profile_lookup import lookup

        return lookup(q, lang=lang)

    # YouTube search for the panel's search screen ("open youtube").
    @app.get("/yt/search")
    def yt_search(q: str):
        from .web import youtube_search

        try:
            return {"ok": True, "results": youtube_search(q.strip())[:12]}
        except Exception:  # noqa: BLE001
            return {"ok": False, "results": []}

    # --- Bluetooth screen: list, search, pair, connect (Windows) ---
    @app.get("/bluetooth/state")
    def bt_state():
        from . import bluetooth

        return bluetooth.state()

    @app.post("/bluetooth/scan")
    def bt_scan():
        from . import bluetooth

        return {"ok": bluetooth.available() and bluetooth.start_scan()}

    @app.post("/bluetooth/radio")
    def bt_radio(on: bool):
        from . import bluetooth

        try:
            return {"ok": True, "radio": bluetooth.radio(on)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    @app.post("/bluetooth/pair")
    def bt_pair(id: str):  # noqa: A002 - matches the query parameter name
        from . import bluetooth

        return {"ok": bluetooth.pair(id)}

    @app.post("/bluetooth/pair/respond")
    def bt_pair_respond(answer: str = ""):
        from . import bluetooth

        bluetooth.respond(answer)
        return {"ok": True}

    @app.post("/bluetooth/unpair")
    def bt_unpair(id: str):  # noqa: A002
        from . import bluetooth

        try:
            ok, status = bluetooth.unpair(id)
            return {"ok": ok, "status": status}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    @app.post("/bluetooth/connect")
    def bt_connect(mac: str, on: bool = True):
        from . import bluetooth

        ok = bluetooth.connect(mac) if on else bluetooth.disconnect(mac)
        return {"ok": ok}

    # Star / unstar a paired device for auto-connect (reconnects when it comes
    # in range; the page announces it).
    @app.post("/bluetooth/auto")
    def bt_auto(mac: str, on: bool = True, name: str = ""):
        from . import bluetooth

        try:
            return {"ok": True, "auto": list(bluetooth.set_auto(mac, name, on))}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    def _start_bt_auto() -> None:
        try:
            from . import bluetooth

            bluetooth.start_auto_watch(emit)
        except Exception:  # noqa: BLE001 - Bluetooth is optional
            pass

    # Desktop background workers: Bluetooth auto-connect and the AC poller /
    # scheduler. Neither makes sense on a cloud server.
    if not is_cloud:
        threading.Thread(target=_start_bt_auto, name="bt-auto-start", daemon=True).start()

        from . import ac as _ac_mod

        _ac_mod.start(emit)

    # --- AC screen: Blue Star Smart AC through its cloud ---
    @app.get("/ac/state")
    def ac_state():
        from . import ac

        return ac.state()

    def _ac_do(fn, *args, id: str = ""):  # noqa: A002 - matches the query parameter name
        from . import ac

        try:
            return {"ok": True, "device": fn(*args, id or None)}
        except ac.ACError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}

    @app.post("/ac/power")
    def ac_power(on: bool, id: str = ""):  # noqa: A002
        from . import ac

        return _ac_do(ac.power, on, id=id)

    @app.post("/ac/temp")
    def ac_temp(value: float, id: str = ""):  # noqa: A002
        from . import ac

        return _ac_do(ac.set_temp, value, id=id)

    @app.post("/ac/mode")
    def ac_mode(value: str, id: str = ""):  # noqa: A002
        from . import ac

        return _ac_do(ac.set_mode, value, id=id)

    @app.post("/ac/fan")
    def ac_fan(value: str, id: str = ""):  # noqa: A002
        from . import ac

        return _ac_do(ac.set_fan, value, id=id)

    @app.post("/ac/swing")
    def ac_swing(value: str, id: str = ""):  # noqa: A002
        from . import ac

        return _ac_do(ac.set_swing, value, id=id)

    @app.post("/ac/eco")
    def ac_eco(value: str, id: str = ""):  # noqa: A002
        from . import ac

        return _ac_do(ac.set_eco, value, id=id)

    @app.post("/ac/feature")
    def ac_feature(name: str, on: bool, id: str = ""):  # noqa: A002
        from . import ac

        return _ac_do(ac.set_feature, name, on, id=id)

    @app.post("/ac/login")
    async def ac_login(request: Request):
        """Link the AC from the screen: the login travels in the body, never the URL."""
        from . import ac

        try:
            data = await request.json()
            count = ac.save_credentials(str(data.get("user", "")), str(data.get("password", "")))
        except ac.ACError as e:
            return {"ok": False, "error": str(e)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": f"{type(e).__name__}: {e}"}
        return {"ok": True, "devices": count}

    @app.get("/ac/history")
    def ac_history(days: int = 1):
        from . import ac

        return ac.history(max(1, min(days, 30)))

    @app.get("/ac/report")
    def ac_report(days: int = 7):
        from . import ac

        return ac.daily_report(max(1, min(days, 90)))

    @app.get("/ac/report.csv")
    def ac_report_csv(days: int = 30):
        from . import ac

        return Response(ac.report_csv(max(1, min(days, 90))), media_type="text/csv",
                        headers={"Content-Disposition": 'attachment; filename="ac-usage-report.csv"'})

    @app.get("/ac/schedule")
    def ac_schedule():
        from . import ac

        return {"ok": True, "rules": ac.schedule_list()}

    def _ac_rules(fn, *args, **kw):
        from . import ac

        try:
            return {"ok": True, "rules": fn(*args, **kw)}
        except ac.ACError as e:
            return {"ok": False, "error": str(e), "rules": ac.schedule_list()}

    @app.post("/ac/schedule/add")
    def ac_schedule_add(name: str, start: str, end: str, temp: float = 24, mode: str = "cool"):
        from . import ac

        return _ac_rules(ac.schedule_add, name, start, end, temp, mode)

    @app.post("/ac/schedule/toggle")
    def ac_schedule_toggle(id: str, on: bool):  # noqa: A002
        from . import ac

        return _ac_rules(ac.schedule_update, id, enabled=on)

    @app.post("/ac/schedule/delete")
    def ac_schedule_delete(id: str):  # noqa: A002
        from . import ac

        return _ac_rules(ac.schedule_update, id, delete=True)

    @app.post("/ac/timer")
    def ac_timer(minutes: int = 0):
        from . import ac

        return {"ok": True, "timer_secs": ac.set_timer(max(0, min(minutes, 720)))}

    @app.post("/ac/ask")
    def ac_ask(text: str):
        """The AI assistant box: AC voice commands typed in, plus usage questions."""

        from . import ac
        from .actions import _ac_command, is_hindi

        text = text.strip()[:200]
        if not text:
            return {"ok": False, "message": ""}
        query = text if ac.mentions_ac(text) else "ac " + text
        cmd = ac.parse_command(query)
        if cmd and cmd["action"] == "report":
            return {"ok": True, "message": ac.report_text(cmd["days"])}
        r = _ac_command(query, is_hindi(text), False)
        if r is None:
            return {"ok": False, "message": "Try: 'set temperature to 22', 'fan high', 'turn off the AC'."}
        return {"ok": r.ok, "message": r.message}

    # Daily jobs (e.g. "send today's note on WhatsApp at 11:59:58 PM").
    from . import schedule as _schedule

    if not is_cloud:   # daily WhatsApp note sender drives the desktop app
        _schedule.start(emit)

    @app.get("/schedule")
    def schedule_list():
        return {"ok": True, "jobs": _schedule.jobs()}

    @app.post("/schedule/clear")
    def schedule_clear(kind: str = "whatsapp_note"):
        return {"ok": True, "removed": _schedule.clear(kind)}

    # (Re)set the daily WhatsApp-note schedule (used by "Undo" in the Notebook).
    @app.post("/schedule/whatsapp")
    def schedule_whatsapp(number: str, at: str = "23:59:58"):
        return {"ok": True, "job": _schedule.set_whatsapp_note(number, at)}

    # "📲 Send" in the Notebook: send a note on WhatsApp right now.
    @app.post("/notes/send")
    def notes_send(name: str, number: str = ""):
        ok, msg = _schedule.send_note(name, number)
        emit("whatsapp", msg)
        return {"ok": ok, "message": msg, "number": number or _schedule.scheduled_number()}

    # Reader view of one headline, so stories open inside the dashboard.
    @app.get("/news/article")
    def news_article(link: str):
        from .article import read

        try:
            return {"ok": True, **read(link)}
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    # Headlines for the dashboard's news panel, cached per language for 10 min.
    _news_cache: dict = {}

    @app.get("/news/headlines")
    def news_headlines(lang: str = "en"):
        from .news import headlines

        lang = "hi" if lang == "hi" else "en"
        hit = _news_cache.get(lang)
        if hit and monotonic() - hit[0] < 600:
            return {"ok": True, "lang": lang, "items": hit[1]}
        try:
            items = headlines(lang=lang, count=12)
        except Exception:  # noqa: BLE001
            if hit:  # serve stale headlines rather than nothing
                return {"ok": True, "lang": lang, "items": hit[1], "stale": True}
            return {"ok": False, "lang": lang, "items": []}
        _news_cache[lang] = (monotonic(), items)
        return {"ok": True, "lang": lang, "items": items}

    @app.get("/session")
    def session():
        # The UI compares this against the saved profile; a new id means the
        # server restarted, so it asks for the name again.
        return {"run_id": run_id, "mode": cloud.mode()}

    def _sara_html():
        return """
<!doctype html>
<html lang="en">
  <head>
    <meta charset="utf-8" />
    <meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover, interactive-widget=resizes-content" />
    <title>SARA_TERMINAL_OS</title>
    <link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><circle cx=%2250%22 cy=%2250%22 r=%2250%22 fill=%22%2310b981%22/><text x=%2250%22 y=%2250%22 font-family=%22monospace%22 font-size=%2250%22 font-weight=%22bold%22 text-anchor=%22middle%22 dy=%22.3em%22 fill=%22%23050b14%22>S</text></svg>">
    <link href="https://fonts.googleapis.com/css2?family=JetBrains+Mono:wght@400;600;700&family=Orbitron:wght@700&family=Amiri:wght@400;700&display=swap" rel="stylesheet">
    <style>
      :root {
        --bg-color: #050b14;
        --panel-bg: rgba(10, 20, 35, 0.7);
        --panel-border: rgba(16, 185, 129, 0.3);
        --neon-green: #10b981;
        --neon-glow: rgba(16, 185, 129, 0.6);
        --text-primary: #a7f3d0;
        --text-secondary: #059669;
        --alert-red: #ef4444;
        --ai-blue: #3b82f6;
        --glass-blur: blur(12px);
        --pre-bg: rgba(0, 0, 0, 0.5);
        --input-bg: rgba(0, 0, 0, 0.4);
        --input-border: rgba(255, 255, 255, 0.1);
        --video-bg: #000;
        --btn-bg: rgba(255, 255, 255, 0.05);
        --header-text: #fff;
        --no-signal-color: rgba(255, 255, 255, 0.2);
      }

      :root[data-theme="light"] {
        --bg-color: #f8fafc;
        --panel-bg: rgba(255, 255, 255, 0.85);
        --panel-border: rgba(16, 185, 129, 0.4);
        --neon-green: #059669;
        --neon-glow: rgba(16, 185, 129, 0.3);
        --text-primary: #0f172a;
        --text-secondary: #047857;
        --alert-red: #dc2626;
        --ai-blue: #2563eb;
        --pre-bg: rgba(241, 245, 249, 0.8);
        --input-bg: rgba(255, 255, 255, 0.9);
        --input-border: rgba(0, 0, 0, 0.1);
        /* Keep the video feed dark in light mode too, so the green-on-black
           surveillance HUD stays readable (a bright feed washes it out). */
        --video-bg: #0a1420;
        --btn-bg: rgba(0, 0, 0, 0.05);
        --header-text: #065f46;
        --no-signal-color: rgba(255, 255, 255, 0.35);
      }

      * { box-sizing: border-box; margin: 0; padding: 0; }

      html, body { 
        height: 100%; 
        width: 100%;
        overflow: hidden; 
        font-family: 'JetBrains Mono', monospace; 
        background: var(--bg-color); 
        color: var(--text-primary); 
        transition: background-color 0.3s ease, color 0.3s ease;
      }
      
      body::before {
        content: "";
        position: absolute;
        inset: 0;
        background: radial-gradient(circle at center, transparent 0%, #000 100%);
        pointer-events: none;
        z-index: -1;
        transition: opacity 0.3s ease;
      }

      :root[data-theme="light"] body::before {
        opacity: 0;
      }

      .dashboard {
        display: grid;
        grid-template-columns: 350px 1fr;
        grid-template-rows: 60px 1fr;
        gap: 20px;
        height: 100vh;
        padding: 20px;
        position: relative;
        z-index: 1;
      }

      .glass-panel {
        background: var(--panel-bg);
        border: 1px solid var(--panel-border);
        border-radius: 12px;
        backdrop-filter: var(--glass-blur);
        -webkit-backdrop-filter: var(--glass-blur);
        box-shadow: 0 8px 32px 0 rgba(0, 0, 0, 0.37);
        padding: 20px;
        display: flex;
        flex-direction: column;
        overflow: hidden;
        position: relative;
        transition: filter 0.3s ease;
      }

      .glass-panel::before {
        content: "";
        position: absolute;
        top: 0; left: 0; right: 0; height: 1px;
        background: linear-gradient(90deg, transparent, var(--neon-green), transparent);
        opacity: 0.5;
      }

      /* Header Area */
      .header {
        grid-column: 1 / -1;
        display: flex;
        justify-content: space-between;
        align-items: center;
        padding: 0 20px;
        border-radius: 8px;
        flex-direction: row;
      }

      .header-title {
        font-weight: 700;
        font-size: 24px;
        text-transform: uppercase;
        letter-spacing: 4px;
        color: var(--header-text);
        text-shadow: 0 0 10px var(--neon-glow);
        display: flex;
        align-items: center;
        gap: 15px;
      }

      .status-indicator {
        font-size: 12px;
        padding: 4px 10px;
        border-radius: 20px;
        background: rgba(16, 185, 129, 0.1);
        border: 1px solid var(--neon-green);
        color: var(--neon-green);
        display: flex;
        align-items: center;
        gap: 6px;
      }

      /* Animations */
      @keyframes blink { 50% { opacity: 0.3; } }
      .dot {
        height: 8px; width: 8px;
        background-color: var(--neon-green);
        border-radius: 50%;
        display: inline-block;
        animation: blink 1.5s infinite;
        box-shadow: 0 0 8px var(--neon-green);
      }

      @keyframes scanline {
        0% { transform: translateY(-100%); }
        100% { transform: translateY(100vh); }
      }

      .scanline-overlay {
        position: fixed;
        inset: 0;
        background: linear-gradient(to bottom, transparent, rgba(16, 185, 129, 0.05), transparent);
        height: 50px;
        pointer-events: none;
        animation: scanline 8s linear infinite;
        z-index: 999;
      }

      @keyframes pulse {
        0% { box-shadow: 0 0 5px var(--neon-green); }
        50% { box-shadow: 0 0 20px var(--neon-green); }
        100% { box-shadow: 0 0 5px var(--neon-green); }
      }
      .pulse { animation: pulse 1.5s infinite; color: #fff !important; background: rgba(16, 185, 129, 0.2) !important; border-color: var(--neon-green) !important; }
      
      .blur { filter: blur(8px) brightness(0.6); pointer-events: none; }

      /* Sidebar Controls */
      .controls-area {
        grid-column: 1;
        grid-row: 2;
        gap: 20px;
      }

      .control-group {
        display: flex;
        flex-direction: column;
        gap: 12px;
        margin-bottom: 25px;
      }

      .control-group label {
        font-size: 11px;
        color: var(--text-secondary);
        text-transform: uppercase;
        letter-spacing: 1px;
      }

      input, select {
        width: 100%;
        padding: 14px;
        background: var(--input-bg);
        border: 1px solid var(--input-border);
        border-radius: 6px;
        color: var(--text-primary);
        font-family: inherit;
        font-size: 14px;
        transition: all 0.3s ease;
        outline: none;
      }

      input:focus, select:focus {
        border-color: var(--neon-green);
        box-shadow: 0 0 15px rgba(16, 185, 129, 0.2);
        background: rgba(16, 185, 129, 0.05);
      }

      .input-ai:focus {
        border-color: var(--ai-blue);
        box-shadow: 0 0 15px rgba(59, 130, 246, 0.3);
        background: rgba(59, 130, 246, 0.05);
        color: #93c5fd;
      }

      .btn {
        padding: 12px 20px;
        background: var(--btn-bg);
        border: 1px solid var(--input-border);
        border-radius: 6px;
        color: var(--text-primary);
        font-family: inherit;
        font-weight: bold;
        cursor: pointer;
        transition: all 0.2s ease;
        text-transform: uppercase;
        letter-spacing: 1px;
        display: flex;
        align-items: center;
        justify-content: center;
        gap: 8px;
      }

      .btn:hover {
        background: rgba(16, 185, 129, 0.1);
        border-color: var(--neon-green);
        box-shadow: 0 0 15px var(--neon-glow);
        color: var(--neon-green);
      }
      
      .btn:active { transform: scale(0.96); }

      .btn-ai:hover {
        background: rgba(59, 130, 246, 0.1);
        border-color: var(--ai-blue);
        box-shadow: 0 0 15px rgba(59, 130, 246, 0.4);
        color: #60a5fa;
      }

      /* --- Today_News panel (fills the sidebar gap) --- */
      .news-group { flex: 1; min-height: 140px; gap: 8px; margin-bottom: 18px; }
      .news-head { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
      .news-head label { display: flex; align-items: center; gap: 6px; }
      .news-live {
        width: 6px; height: 6px; border-radius: 50%;
        background: var(--alert-red); box-shadow: 0 0 6px var(--alert-red);
        animation: blink 1.4s infinite;
      }
      .news-tabs { display: flex; border: 1px solid var(--input-border); border-radius: 5px; overflow: hidden; }
      .news-tabs button {
        font: inherit; font-size: 10px; letter-spacing: 1px;
        padding: 3px 9px; cursor: pointer;
        color: var(--text-secondary); background: transparent; border: 0;
      }
      .news-tabs button + button { border-left: 1px solid var(--input-border); }
      .news-tabs button.active { color: #04121a; background: var(--neon-green); font-weight: 700; }
      .news-list {
        list-style: none; margin: 0; padding: 0;
        flex: 1; min-height: 0; overflow-y: auto;
        display: flex; flex-direction: column; gap: 6px;
        scrollbar-width: thin;
      }
      .news-item a {
        display: block; padding: 6px 9px;
        border: 1px solid var(--input-border); border-left: 2px solid var(--neon-green);
        border-radius: 5px; background: var(--pre-bg);
        color: inherit; text-decoration: none;
        opacity: 0; animation: newsIn .4s ease-out forwards;
        transition: border-color .15s, transform .15s, background .15s;
      }
      .news-item a:hover, .news-item a:focus-visible {
        border-color: var(--neon-green); transform: translateX(3px); outline: none;
        background: rgba(16, 185, 129, 0.06);
      }
      @keyframes newsIn { from { opacity: 0; transform: translateY(5px); } to { opacity: 1; transform: none; } }
      .news-title {
        font-size: 12px; line-height: 1.45; color: var(--text-primary, #e2e8f0);
        display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden;
      }
      .news-meta { margin-top: 4px; font-size: 10px; color: var(--text-secondary); letter-spacing: .5px; }
      .news-meta b { color: var(--neon-green); font-weight: 600; }
      .news-empty { font-size: 11px; color: var(--text-secondary); padding: 8px 2px; }
      .news-foot { display: flex; align-items: center; justify-content: space-between; font-size: 10px; color: var(--text-secondary); }
      .news-refresh {
        font: inherit; font-size: 13px; line-height: 1; cursor: pointer;
        color: var(--text-secondary); background: transparent;
        border: 1px solid var(--input-border); border-radius: 4px; padding: 2px 7px;
      }
      .news-refresh:hover { color: var(--neon-green); border-color: var(--neon-green); }
      .news-refresh.spin { animation: spin .8s linear infinite; }

      .row-actions { display: flex; gap: 10px; margin-top: 10px; }
      .row-actions .btn { flex: 1; }

      /* Main View Area */
      .main-area {
        grid-column: 2;
        grid-row: 2;
        display: grid;
        grid-template-columns: 1fr 400px;
        gap: 20px;
        min-height: 0;
      }

      .top-view {
        display: flex;
        flex-direction: column;
        gap: 20px;
        min-height: 0;
      }
      
      .top-view .glass-panel {
        flex: 1;
      }

      .panel-title {
        font-size: 11px;
        color: var(--text-secondary);
        text-transform: uppercase;
        letter-spacing: 2px;
        margin-bottom: 12px;
        display: flex;
        align-items: center;
        gap: 8px;
      }
      
      .panel-title::before {
        content: "";
        display: block;
        width: 12px;
        height: 2px;
        background: var(--text-secondary);
      }

      pre {
        flex: 1;
        background: var(--pre-bg);
        padding: 15px;
        border-radius: 6px;
        border: 1px solid var(--input-border);
        overflow: auto;
        font-size: 13px;
        line-height: 1.6;
        min-height: 0;
      }

      pre::-webkit-scrollbar { width: 6px; }
      pre::-webkit-scrollbar-thumb { background: rgba(16, 185, 129, 0.3); border-radius: 3px; }
      pre::-webkit-scrollbar-track { background: transparent; }

      #aiBrain {
        color: #93c5fd;
        border-color: rgba(59, 130, 246, 0.2);
        box-shadow: inset 0 0 20px rgba(59, 130, 246, 0.05);
      }

      /* Song player + playlist menu inside the AI output panel. */
      .media-player {
        margin-bottom: 10px;
        border: 1px solid rgba(59, 130, 246, 0.35);
        border-radius: 6px;
        overflow: hidden;
        background: #000;
        box-shadow: 0 0 18px rgba(59, 130, 246, 0.15);
        animation: mediaIn .45s cubic-bezier(.2, .8, .2, 1);
      }
      .media-player[hidden] { display: none; }
      /* Quran list: calm gold accent */
      .media-player.quran { border-color: rgba(251, 191, 36, 0.45); box-shadow: 0 0 18px rgba(251, 191, 36, 0.15); }
      .media-player.quran .media-bar { background: rgba(251, 191, 36, 0.08); border-bottom-color: rgba(251, 191, 36, 0.3); }
      .media-player.quran .media-title small { color: #fbbf24; }
      @keyframes mediaIn { from { opacity: 0; transform: translateY(-6px) scale(.98); } }
      .media-bar {
        display: flex; align-items: center; gap: 10px;
        padding: 8px 10px;
        background: rgba(59, 130, 246, 0.08);
        border-bottom: 1px solid rgba(59, 130, 246, 0.25);
      }
      .media-title { flex: 1; min-width: 0; display: flex; flex-direction: column; line-height: 1.3; }
      .media-title small { font-size: 9px; letter-spacing: 2px; color: #60a5fa; }
      .media-title b {
        font-size: 12px; color: #dbeafe;
        white-space: nowrap; overflow: hidden; text-overflow: ellipsis;
      }
      :root[data-theme="light"] .media-title b { color: #fff; }
      .media-btn {
        flex: none;
        font: inherit; font-size: 11px; font-weight: 700;
        color: #93c5fd; background: transparent;
        border: 1px solid rgba(59, 130, 246, 0.4); border-radius: 4px;
        padding: 3px 8px; cursor: pointer; text-decoration: none;
      }
      .media-btn:hover { background: rgba(59, 130, 246, 0.2); color: #fff; }
      .media-eq { display: inline-flex; align-items: flex-end; gap: 2px; height: 14px; }
      .media-eq i {
        width: 3px; height: 100%; background: #60a5fa; border-radius: 1px;
        transform-origin: bottom; animation: eqBounce .9s ease-in-out infinite;
      }
      .media-eq i:nth-child(2) { animation-delay: -.3s; }
      .media-eq i:nth-child(3) { animation-delay: -.6s; }
      .media-eq i:nth-child(4) { animation-delay: -.15s; }
      @keyframes eqBounce { 0%, 100% { transform: scaleY(.3); } 50% { transform: scaleY(1); } }
      .media-frame { aspect-ratio: 16 / 9; position: relative; }
      .media-frame iframe { position: absolute; inset: 0; width: 100%; height: 100%; border: 0; display: block; }
      .media-note { margin: 0; padding: 24px 14px; text-align: center; font-size: 12px; color: #93c5fd; }
      .media-list {
        list-style: none; margin: 0; padding: 8px;
        display: grid; gap: 6px;
        max-height: 250px; overflow: auto;
        background: var(--pre-bg);
      }
      .media-item {
        width: 100%; display: flex; align-items: center; gap: 10px;
        padding: 6px; text-align: left; cursor: pointer;
        font: inherit; color: inherit;
        background: rgba(59, 130, 246, 0.05);
        border: 1px solid rgba(59, 130, 246, 0.2); border-radius: 6px;
        opacity: 0; animation: itemIn .35s ease-out forwards;
        transition: background .15s, border-color .15s, transform .15s;
      }
      .media-item:hover, .media-item:focus-visible {
        background: rgba(59, 130, 246, 0.16); border-color: #60a5fa;
        transform: translateX(3px); outline: none;
      }
      @keyframes itemIn { from { opacity: 0; transform: translateY(6px); } to { opacity: 1; transform: none; } }
      .media-thumb { position: relative; flex: none; width: 96px; aspect-ratio: 16 / 9; border-radius: 4px; overflow: hidden; background: #000; }
      .media-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
      .media-num {
        position: absolute; left: 4px; top: 4px;
        min-width: 18px; height: 18px; padding: 0 4px; border-radius: 3px;
        display: grid; place-items: center;
        font-size: 11px; font-weight: 700; color: #04121a; background: #60a5fa;
      }
      .media-info { min-width: 0; display: flex; flex-direction: column; gap: 2px; }
      .media-info b { font-size: 12px; color: #dbeafe; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .media-info span { font-size: 10px; color: var(--text-secondary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      :root[data-theme="light"] .media-info b { color: #1d4ed8; }

      /* The pale-blue AI text is unreadable on the light panel — darken it. */
      :root[data-theme="light"] #aiBrain { color: #1d4ed8; }

      .video-wrap {
        flex: 1;
        background: var(--video-bg);
        border-radius: 6px;
        border: 1px solid var(--input-border);
        position: relative;
        overflow: hidden;
        display: flex;
        align-items: center;
        justify-content: center;
      }
      
      /* AI visual (animated core) filling the video panel when the camera is off. */
      .ai-visual {
        position: absolute;
        inset: 0;
        z-index: 0;
      }
      .ai-visual canvas { width: 100%; height: 100%; display: block; }
      .ai-visual-label {
        position: absolute;
        left: 0; right: 0; bottom: 18px;
        display: flex; flex-direction: column; align-items: center; gap: 4px;
        pointer-events: none;
        font-size: 11px; letter-spacing: 3px; text-transform: uppercase;
      }
      .ai-visual-name { color: var(--text-secondary); }
      .ai-visual-state {
        color: var(--neon-green);
        font-weight: 700;
        text-shadow: 0 0 10px var(--neon-glow);
      }
      .ai-visual[data-state="idle"] .ai-visual-state,
      .ai-visual[data-state="speaking"] .ai-visual-state { color: #7dd3fc; text-shadow: 0 0 10px rgba(59, 130, 246, 0.6); }
      .ai-visual[data-state="listening"] .ai-visual-state { color: #22d3ee; }
      .ai-visual[data-state="thinking"] .ai-visual-state { color: #a78bfa; }

      .video-overlay {
        position: absolute;
        inset: 0;
        background: 
          linear-gradient(rgba(16, 185, 129, 0.05) 1px, transparent 1px),
          linear-gradient(90deg, rgba(16, 185, 129, 0.05) 1px, transparent 1px);
        background-size: 40px 40px;
        pointer-events: none;
        z-index: 1;
        box-shadow: inset 0 0 50px rgba(0, 0, 0, 0.8);
      }

      .video-wrap::after {
        content: "REC";
        position: absolute;
        top: 15px; right: 15px;
        color: var(--alert-red);
        font-weight: bold;
        font-size: 12px;
        letter-spacing: 2px;
        display: flex;
        align-items: center;
        gap: 6px;
      }
      
      .video-wrap::before {
        content: "";
        position: absolute;
        top: 19px; right: 48px;
        width: 8px; height: 8px;
        background: var(--alert-red);
        border-radius: 50%;
        animation: blink 2s infinite;
        z-index: 2;
      }

      /* --- Stage: news board inside the feed panel --- */
      .stage {
        position: absolute; inset: 0; z-index: 5;
        display: flex; flex-direction: column;
        background: #05080d;
        animation: stageIn .5s cubic-bezier(.2, .8, .2, 1);
      }
      .stage[hidden] { display: none; }
      @keyframes stageIn {
        0% { clip-path: inset(48% 0 48% 0); filter: brightness(2); }
        60% { clip-path: inset(0 0 0 0); filter: brightness(1.2); }
        100% { clip-path: inset(0 0 0 0); filter: none; }
      }
      .stage-bar {
        flex: none; display: flex; align-items: center; gap: 10px;
        padding: 7px 10px;
        background: linear-gradient(90deg, rgba(16, 185, 129, 0.14), rgba(16, 185, 129, 0.03));
        border-bottom: 1px solid rgba(16, 185, 129, 0.35);
        font-size: 11px; letter-spacing: 1px;
      }
      .stage-kind {
        flex: none; padding: 2px 7px; border-radius: 3px;
        font-weight: 700; font-size: 10px; letter-spacing: 2px;
        color: #04121a; background: var(--neon-green);
      }
      .stage-title { flex: 1; min-width: 0; color: #d1fae5; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .stage-btn {
        flex: none; font: inherit; font-size: 12px; font-weight: 700; line-height: 1;
        color: #a7f3d0; background: transparent; text-decoration: none; cursor: pointer;
        border: 1px solid rgba(16, 185, 129, 0.45); border-radius: 4px; padding: 4px 9px;
      }
      .stage-btn:hover { background: rgba(16, 185, 129, 0.2); color: #fff; }
      .stage-body { flex: 1; min-height: 0; position: relative; }
      /* While staged: hide the HUD and shrink the live camera to a corner. */
      .video-wrap.staged .feed-hud { display: none; }
      .video-wrap.staged video {
        position: absolute !important; z-index: 7 !important;
        right: 14px; bottom: 14px; width: 24%; min-width: 160px; height: auto;
        aspect-ratio: 4 / 3; object-fit: cover;
        border: 1px solid #22d3ee; border-radius: 8px;
        box-shadow: 0 0 0 3px rgba(34, 211, 238, 0.15), 0 8px 24px rgba(0, 0, 0, 0.6);
        animation: pipIn .5s cubic-bezier(.2, .8, .2, 1);
      }
      @keyframes pipIn { from { opacity: 0; transform: scale(.85); } }
      /* News board ("news dikhao"): lead story, grid, bottom ticker. */
      .news-board {
        position: absolute; inset: 0 0 34px 0; overflow: auto;
        padding: 16px; display: grid; gap: 10px; align-content: start;
        grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
        background:
          radial-gradient(ellipse at top left, rgba(16, 185, 129, 0.08), transparent 60%),
          #05080d;
      }
      .nb-card {
        position: relative; display: flex; flex-direction: column; gap: 6px;
        padding: 12px 12px 10px 14px; text-decoration: none; color: inherit;
        background: rgba(16, 185, 129, 0.04);
        border: 1px solid var(--input-border); border-left: 3px solid var(--neon-green);
        border-radius: 8px;
        opacity: 0; animation: newsIn .4s ease-out forwards;
        transition: border-color .15s, transform .15s, background .15s;
      }
      .nb-card:hover, .nb-card:focus-visible {
        border-color: var(--neon-green); background: rgba(16, 185, 129, 0.09);
        transform: translateY(-2px); outline: none;
      }
      .nb-lead {
        grid-column: 1 / -1; padding: 16px 18px 14px;
        border-left-color: var(--alert-red);
        background: linear-gradient(90deg, rgba(239, 68, 68, 0.10), rgba(16, 185, 129, 0.03));
      }
      .nb-num { font-size: 10px; font-weight: 700; letter-spacing: 2px; color: var(--neon-green); }
      .nb-lead .nb-num { color: var(--alert-red); }
      .nb-title { font-size: 13px; line-height: 1.45; color: #e2e8f0; font-weight: 600; }
      .nb-lead .nb-title { margin: 0; font-size: 19px; line-height: 1.35; color: #fff; }
      .nb-meta { font-size: 10px; letter-spacing: .5px; color: var(--text-secondary); margin-top: auto; }
      .nb-meta b { color: var(--neon-green); font-weight: 600; }
      .nb-ticker {
        position: absolute; left: 0; right: 0; bottom: 0; height: 34px;
        display: flex; align-items: center; overflow: hidden;
        background: #0a1119; border-top: 1px solid rgba(239, 68, 68, 0.4);
        font-size: 12px; color: #fecaca;
      }
      .nb-live {
        flex: none; align-self: stretch; display: flex; align-items: center; padding: 0 12px;
        font-weight: 700; font-size: 11px; letter-spacing: 2px; color: #fff; background: var(--alert-red);
      }
      .nb-track { flex: 1; overflow: hidden; display: flex; white-space: nowrap; }
      .nb-run { flex: none; padding-left: 20px; animation: tickerRun linear infinite; }
      @keyframes tickerRun { to { transform: translateX(-100%); } }

      /* Reader view: a news story opened inside the panel. */
      .reader {
        position: absolute; inset: 0; overflow: auto;
        padding: 16px max(18px, calc((100% - 760px) / 2)) 28px;
        background: #05080d; color: #cbd5e1;
        font-size: 15px; line-height: 1.75;
        animation: newsIn .35s ease-out;
      }
      .reader-back {
        font: inherit; font-size: 11px; font-weight: 700; letter-spacing: 1px; cursor: pointer;
        color: var(--neon-green); background: transparent;
        border: 1px solid rgba(16, 185, 129, 0.45); border-radius: 4px; padding: 5px 10px;
        margin-bottom: 14px;
      }
      .reader-back:hover { background: rgba(16, 185, 129, 0.15); }
      .reader-hero {
        display: block; width: 100%; max-height: 360px; object-fit: cover;
        border-radius: 8px; border: 1px solid var(--input-border); margin-bottom: 14px;
      }
      .reader-title { margin: 0 0 8px; font-size: 24px; line-height: 1.35; color: #fff; }
      .reader-meta {
        font-size: 11px; letter-spacing: .5px; color: var(--text-secondary);
        margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--input-border);
      }
      .reader-meta b { color: var(--neon-green); font-weight: 600; }
      .reader p { margin: 0 0 14px; }
      .reader .reader-lead { font-size: 17px; color: #e2e8f0; }
      .reader .reader-status { color: var(--text-secondary); font-size: 13px; }
      .reader-orig {
        display: inline-block; margin-top: 6px;
        font-size: 12px; font-weight: 700; letter-spacing: .5px; text-decoration: none;
        color: #04121a; background: var(--neon-green); border-radius: 5px; padding: 7px 12px;
      }

      /* --- Bluetooth screen --- */
      .bt-screen {
        position: fixed; inset: 0; z-index: 1000;
        display: grid; place-items: center; padding: 16px;
        background: rgba(2, 6, 12, 0.72); backdrop-filter: blur(4px);
        animation: newsIn .25s ease-out;
      }
      .bt-screen[hidden] { display: none; }
      .bt-card {
        width: min(560px, 100%); max-height: min(720px, calc(100vh - 32px));
        display: flex; flex-direction: column;
        background: var(--panel-bg); border: 1px solid rgba(96, 165, 250, 0.35); border-radius: 12px;
        box-shadow: 0 0 40px rgba(59, 130, 246, 0.18), 0 20px 50px rgba(0, 0, 0, 0.6);
        overflow: hidden;
      }
      .bt-head { display: flex; align-items: center; gap: 10px; padding: 14px 16px 10px; }
      .bt-logo {
        display: grid; place-items: center; width: 30px; height: 30px; border-radius: 50%;
        color: #fff; background: #2563eb; box-shadow: 0 0 14px rgba(37, 99, 235, 0.6);
      }
      .bt-head h3 { flex: 1; margin: 0; font-size: 15px; letter-spacing: 2px; text-transform: uppercase; color: var(--text-primary); }
      .bt-scan { padding: 6px 12px; font-size: 11px; }
      .bt-switch { position: relative; width: 40px; height: 22px; flex: none; cursor: pointer; }
      .bt-switch input { position: absolute; opacity: 0; inset: 0; margin: 0; cursor: pointer; }
      .bt-switch span {
        position: absolute; inset: 0; border-radius: 11px; background: #334155; transition: background .2s;
      }
      .bt-switch span::after {
        content: ""; position: absolute; top: 3px; left: 3px; width: 16px; height: 16px; border-radius: 50%;
        background: #fff; transition: transform .2s;
      }
      .bt-switch input:checked + span { background: #2563eb; }
      .bt-switch input:checked + span::after { transform: translateX(18px); }
      .bt-switch input:focus-visible + span { outline: 2px solid #60a5fa; outline-offset: 2px; }
      .bt-progress { height: 2px; background: rgba(96, 165, 250, 0.12); }
      .bt-progress i { display: block; height: 100%; width: 0; background: #60a5fa; box-shadow: 0 0 8px #60a5fa; transition: width .9s linear; }
      .bt-status { margin: 0; padding: 8px 16px 0; font-size: 11px; color: var(--text-secondary); min-height: 1.4em; }
      .bt-prompt {
        margin: 10px 16px 0; padding: 12px; border-radius: 8px;
        border: 1px solid rgba(251, 191, 36, 0.5); background: rgba(251, 191, 36, 0.08);
        font-size: 13px; color: var(--text-primary);
      }
      .bt-prompt[hidden] { display: none; }
      .bt-prompt b.bt-pin { display: block; margin: 6px 0 10px; font-size: 26px; letter-spacing: 6px; color: #fbbf24; }
      .bt-prompt .bt-row-actions { justify-content: flex-start; }
      .bt-prompt input { width: 140px; margin-right: 8px; }
      .bt-body { overflow: auto; padding: 4px 16px 16px; }
      .bt-sec { margin: 14px 0 6px; font-size: 10px; letter-spacing: 2px; text-transform: uppercase; color: #60a5fa; }
      .bt-sec span { color: var(--text-secondary); }
      .bt-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
      .bt-empty { font-size: 12px; color: var(--text-secondary); padding: 6px 2px; }
      .bt-item {
        display: flex; align-items: center; gap: 10px; padding: 9px 10px;
        border: 1px solid var(--input-border); border-radius: 8px; background: rgba(96, 165, 250, 0.04);
      }
      .bt-item.connected { border-color: rgba(16, 185, 129, 0.6); background: rgba(16, 185, 129, 0.07); }
      .bt-ico { flex: none; width: 32px; height: 32px; display: grid; place-items: center; font-size: 17px;
        border-radius: 8px; background: rgba(96, 165, 250, 0.1); }
      .bt-info { flex: 1; min-width: 0; }
      .bt-name { font-size: 13px; font-weight: 700; color: var(--text-primary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .bt-sub { display: flex; align-items: center; gap: 6px; margin-top: 2px; font-size: 10px; color: var(--text-secondary); letter-spacing: .5px; }
      .bt-chip { padding: 1px 6px; border-radius: 3px; font-weight: 700; letter-spacing: 1px; font-size: 9px; }
      .bt-chip.on { color: #04121a; background: var(--neon-green); }
      .bt-chip.paired { color: #bfdbfe; background: rgba(59, 130, 246, 0.25); }
      .bt-sig { display: inline-flex; align-items: flex-end; gap: 1px; height: 9px; }
      .bt-sig i { width: 2px; background: rgba(148, 163, 184, 0.35); }
      .bt-sig i.lit { background: #60a5fa; }
      .bt-row-actions { display: flex; gap: 6px; flex: none; }
      .bt-act {
        font: inherit; font-size: 11px; font-weight: 700; cursor: pointer; padding: 5px 10px; border-radius: 5px;
        color: #04121a; background: #60a5fa; border: 1px solid #60a5fa;
      }
      .bt-act:hover { filter: brightness(1.15); }
      .bt-act.ghost { color: var(--text-secondary); background: transparent; border-color: var(--input-border); }
      .bt-act.ghost:hover { color: var(--alert-red); border-color: var(--alert-red); }
      .bt-act.auto { color: #fbbf24; background: transparent; border-color: rgba(251, 191, 36, 0.45); }
      .bt-act.auto.on { color: #04121a; background: #fbbf24; border-color: #fbbf24; }
      .bt-act:disabled { opacity: .5; cursor: progress; }

      /* --- AC screen (Blue Star Smart AC) --- */
      :root {
        --ac-bg: #040b1c;
        --ac-bg2: #071533;
        --ac-panel: rgba(10, 22, 48, 0.82);
        --ac-tile: rgba(255, 255, 255, 0.04);
        --ac-line: rgba(96, 165, 250, 0.16);
        --ac-text: #e8eefc;
        --ac-muted: #8a9bbd;
        --ac-accent: #3b9bff;
        --ac-accent-2: #22d3ee;
        --ac-good: #34d399;
        --ac-warm: #fbbf24;
        --ac-bad: #f87171;
        --ac-track: rgba(148, 163, 184, 0.16);
        --ac-glow: rgba(59, 155, 255, 0.45);
      }
      :root[data-theme="light"] {
        --ac-bg: #eef3fb;
        --ac-bg2: #dfe9f8;
        --ac-panel: rgba(255, 255, 255, 0.92);
        --ac-tile: rgba(15, 23, 42, 0.04);
        --ac-line: rgba(37, 99, 235, 0.16);
        --ac-text: #0f172a;
        --ac-muted: #55657d;
        --ac-accent: #1d6fe0;
        --ac-accent-2: #0891b2;
        --ac-good: #059669;
        --ac-warm: #b45309;
        --ac-bad: #dc2626;
        --ac-track: rgba(15, 23, 42, 0.11);
        --ac-glow: rgba(29, 111, 224, 0.28);
      }
      .ac-screen {
        position: fixed; inset: 0; z-index: 1000; overflow: auto;
        color: var(--ac-text);
        background: radial-gradient(900px 500px at 70% -10%, color-mix(in srgb, var(--ac-accent) 16%, transparent), transparent 70%), linear-gradient(160deg, var(--ac-bg2), var(--ac-bg));
        animation: newsIn .25s ease-out;
      }
      .ac-screen[hidden] { display: none; }
      .ac-app { min-height: 100%; display: grid; grid-template-columns: 224px minmax(0, 1fr); }
      .ac-side {
        position: sticky; top: 0; height: 100vh; display: flex; flex-direction: column; gap: 6px; padding: 18px 14px;
        border-right: 1px solid var(--ac-line); background: color-mix(in srgb, var(--ac-bg) 70%, transparent);
      }
      .ac-brand { display: flex; align-items: center; gap: 10px; padding: 2px 6px 16px; }
      .ac-brand .ac-star {
        width: 38px; height: 38px; flex: none; display: grid; place-items: center; border-radius: 9px; color: #fff;
        background: linear-gradient(135deg, #1d4ed8, #3b9bff); box-shadow: 0 0 18px var(--ac-glow);
      }
      .ac-brand b { display: block; font-family: 'Orbitron', 'JetBrains Mono', monospace; font-size: 16px; letter-spacing: 1.5px; }
      .ac-brand small { display: block; font-size: 9px; letter-spacing: 1.2px; color: var(--ac-muted); text-transform: uppercase; }
      .ac-nav { display: flex; flex-direction: column; gap: 3px; }
      .ac-nav button {
        display: flex; align-items: center; gap: 11px; width: 100%; padding: 11px 12px; cursor: pointer; text-align: left;
        font: inherit; font-size: 13px; color: var(--ac-muted); background: transparent; border: 1px solid transparent; border-radius: 10px;
        transition: color .15s, background .15s;
      }
      .ac-nav button:hover { color: var(--ac-text); background: var(--ac-tile); }
      .ac-nav button.on { color: #fff; background: linear-gradient(90deg, #1d4ed8, #2f7fe8); box-shadow: 0 6px 18px var(--ac-glow); }
      .ac-nav svg { flex: none; }
      .ac-side-ai {
        margin-top: auto; padding: 12px; border-radius: 14px; border: 1px solid var(--ac-line);
        background: linear-gradient(145deg, color-mix(in srgb, var(--ac-accent) 14%, transparent), var(--ac-tile));
      }
      .ac-side-ai b { display: block; font-size: 12px; }
      .ac-side-ai small { display: block; margin: 3px 0 9px; font-size: 10.5px; line-height: 1.4; color: var(--ac-muted); }
      .ac-side-ai button { width: 100%; padding: 8px; cursor: pointer; font: inherit; font-size: 11px; font-weight: 700; color: var(--ac-accent-2);
        background: transparent; border: 1px solid var(--ac-line); border-radius: 9px; }
      .ac-side-ai button:hover { border-color: var(--ac-accent-2); }
      .ac-main { padding: 20px 24px 28px; min-width: 0; display: flex; flex-direction: column; gap: 16px; }
      .ac-top { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
      .ac-top .ac-grow { flex: 1; min-width: 200px; }
      .ac-top h2 { margin: 0; font-size: 24px; font-weight: 700; letter-spacing: .3px; color: var(--ac-text); }
      .ac-top p { margin: 3px 0 0; font-size: 12.5px; color: var(--ac-muted); }
      .ac-top select {
        font: inherit; font-size: 12px; color: var(--ac-text); background: var(--ac-panel);
        border: 1px solid var(--ac-line); border-radius: 9px; padding: 8px 10px; max-width: 200px;
      }
      .ac-live { display: inline-flex; align-items: center; gap: 9px; padding: 7px 14px 7px 10px; border-radius: 99px;
        border: 1px solid var(--ac-line); background: var(--ac-panel); font-size: 11px; line-height: 1.25; }
      .ac-live i { width: 9px; height: 9px; border-radius: 50%; background: #64748b; flex: none; }
      .ac-live small { display: block; font-size: 9.5px; color: var(--ac-muted); }
      .ac-live b { font-weight: 700; letter-spacing: .5px; }
      .ac-live.on i { background: var(--ac-good); box-shadow: 0 0 9px var(--ac-good); animation: blink 1.6s infinite; }
      .ac-live.off i { background: var(--ac-bad); }
      .ac-x { width: 38px; height: 38px; cursor: pointer; font: inherit; font-size: 15px; color: var(--ac-text);
        background: var(--ac-panel); border: 1px solid var(--ac-line); border-radius: 50%; }
      .ac-x:hover { border-color: var(--ac-accent); }
      .ac-home { height: 38px; padding: 0 14px; cursor: pointer; font: inherit; font-size: 12px; font-weight: 700; white-space: nowrap;
        color: var(--ac-accent-2); background: var(--ac-panel); border: 1px solid var(--ac-line); border-radius: 999px; }
      .ac-home:hover { border-color: var(--ac-accent-2); }
      .ac-panel { border: 1px solid var(--ac-line); border-radius: 18px; background: var(--ac-panel); padding: 16px 18px; min-width: 0; backdrop-filter: blur(8px); }
      .ac-panel h3 { margin: 0; display: flex; align-items: center; gap: 9px; font-size: 14px; font-weight: 700; color: var(--ac-text); }
      .ac-panel h3 .ic { width: 28px; height: 28px; display: grid; place-items: center; border-radius: 8px; color: var(--ac-accent);
        background: color-mix(in srgb, var(--ac-accent) 14%, transparent); }
      .ac-panel .sub { margin: 4px 0 12px 37px; font-size: 11px; color: var(--ac-muted); }
      .ac-g1 { display: grid; grid-template-columns: minmax(0, 1.55fr) minmax(0, 1fr); gap: 16px; }
      .ac-col { display: flex; flex-direction: column; gap: 16px; min-width: 0; }
      .ac-g2 { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 16px; }
      /* hero */
      .ac-hero { position: relative; overflow: hidden; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 10px; padding-bottom: 14px; }
      .ac-hero-top { width: 100%; display: flex; justify-content: center; position: relative; }
      .ac-unit {
        position: relative; width: min(330px, 78%); height: 74px; border-radius: 16px 16px 24px 24px;
        background: linear-gradient(180deg, #f6f9ff 0%, #d5deee 70%, #b8c5dc 100%);
        box-shadow: 0 14px 30px rgba(0, 0, 0, 0.35), inset 0 -3px 6px rgba(0, 0, 0, 0.12);
      }
      .ac-unit::before { content: ""; position: absolute; left: 6%; right: 6%; bottom: 8px; height: 9px; border-radius: 6px; background: linear-gradient(#202a3c, #0c1220); }
      .ac-unit span { position: absolute; top: 14px; left: 50%; transform: translateX(-50%); font-size: 8px; font-weight: 800; letter-spacing: 2px; color: #3556a8; }
      .ac-unit i { position: absolute; top: 12px; right: 7%; width: 6px; height: 6px; border-radius: 50%; background: #94a3b8; }
      .ac-hero.on .ac-unit i { background: var(--ac-good); box-shadow: 0 0 8px var(--ac-good); }
      .ac-air { position: absolute; left: 50%; top: 66px; width: min(300px, 70%); height: 150px; transform: translateX(-50%); pointer-events: none; opacity: 0; transition: opacity .5s;
        background: linear-gradient(180deg, color-mix(in srgb, var(--ac-accent) 55%, transparent), transparent 85%);
        clip-path: polygon(8% 0, 92% 0, 100% 100%, 0 100%); filter: blur(7px); }
      .ac-hero.on .ac-air { opacity: .75; animation: acAir 3.2s ease-in-out infinite; }
      .ac-hero.on.cool-warm .ac-air { background: linear-gradient(180deg, color-mix(in srgb, var(--ac-warm) 50%, transparent), transparent 85%); }
      @keyframes acAir { 0%, 100% { opacity: .5; } 50% { opacity: .85; } }
      .ac-pill-state {
        position: absolute; right: 0; top: 4px; display: flex; flex-direction: column; gap: 5px; padding: 9px 13px; border-radius: 12px;
        background: var(--ac-tile); border: 1px solid var(--ac-line); font-size: 12px; font-weight: 700; text-align: left;
      }
      .ac-pill-state em { font-style: normal; font-size: 11px; font-weight: 600; color: var(--ac-muted); }
      .ac-pill-state .dot { display: inline-block; width: 8px; height: 8px; margin-right: 7px; border-radius: 50%; background: #64748b; }
      .ac-hero.on .ac-pill-state .dot { background: var(--ac-good); box-shadow: 0 0 7px var(--ac-good); }
      .ac-hero-mid { position: relative; width: 100%; display: grid; grid-template-columns: minmax(92px, 130px) minmax(0, 250px) minmax(92px, 130px); justify-content: center; align-items: center; gap: 12px; margin-top: 4px; }
      .ac-mini { padding: 12px; border-radius: 14px; background: var(--ac-tile); border: 1px solid var(--ac-line); min-width: 0; }
      .ac-mini small { display: block; font-size: 11px; color: var(--ac-muted); }
      .ac-mini b { display: block; margin: 3px 0; font-size: 24px; font-weight: 700; }
      .ac-mini span { font-size: 11px; color: var(--ac-good); }
      .ac-mini span.warn { color: var(--ac-warm); }
      .ac-dial { position: relative; width: 100%; aspect-ratio: 1; }
      .ac-dial svg { width: 100%; height: 100%; display: block; }
      .ac-dial .trk { stroke: var(--ac-track); }
      .ac-dial .val { stroke: url(#acGrad); transition: stroke-dasharray .45s ease; filter: drop-shadow(0 0 7px var(--ac-glow)); }
      .ac-dial .tick { stroke: var(--ac-muted); opacity: .4; }
      .ac-app.is-off .ac-dial .val { stroke: var(--ac-muted); filter: none; opacity: .45; }
      .ac-center { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; text-align: center; }
      .ac-center .snow { color: var(--ac-accent-2); margin-bottom: 2px; }
      .ac-center .tgt { font-family: 'Orbitron', 'JetBrains Mono', monospace; font-size: clamp(40px, 6vw, 56px); line-height: 1.05; font-variant-numeric: tabular-nums; }
      .ac-center .tgt sup { font-size: 18px; color: var(--ac-accent-2); }
      .ac-center .lbl { margin-top: 3px; font-size: 12px; color: var(--ac-muted); }
      .ac-center .rng { margin-top: 2px; font-size: 10px; color: var(--ac-accent-2); }
      .ac-step {
        position: absolute; bottom: -6px; width: 42px; height: 42px; cursor: pointer; display: grid; place-items: center;
        font: inherit; font-size: 22px; font-weight: 700; color: var(--ac-text); background: var(--ac-panel);
        border: 1px solid var(--ac-line); border-radius: 50%; box-shadow: 0 6px 16px rgba(0, 0, 0, .25);
      }
      .ac-step.l { left: 8%; } .ac-step.r { right: 8%; }
      .ac-step:hover:not(:disabled) { border-color: var(--ac-accent); color: var(--ac-accent); }
      .ac-step:disabled { opacity: .35; cursor: not-allowed; }
      .ac-quick { width: 100%; display: grid; grid-template-columns: repeat(5, minmax(0, 1fr)); gap: 8px; margin-top: 18px; padding: 10px; border-radius: 16px; background: var(--ac-tile); border: 1px solid var(--ac-line); }
      .ac-qb { display: flex; flex-direction: column; align-items: center; gap: 5px; padding: 6px 2px; cursor: pointer; font: inherit; color: var(--ac-text); background: transparent; border: 0; border-radius: 12px; min-width: 0; }
      .ac-qb:hover:not(:disabled) { background: var(--ac-tile); }
      .ac-qb:disabled { opacity: .45; cursor: not-allowed; }
      .ac-qb .ring { width: 48px; height: 48px; display: grid; place-items: center; border-radius: 50%; font-size: 20px; color: var(--ac-accent); background: color-mix(in srgb, var(--ac-accent) 12%, transparent); }
      .ac-qb.pw .ring { color: #fff; background: linear-gradient(135deg, #1d4ed8, #3b9bff); box-shadow: 0 0 18px var(--ac-glow); }
      .ac-app.is-off .ac-qb.pw .ring { color: var(--ac-muted); background: var(--ac-tile); box-shadow: none; }
      .ac-qb b { font-size: 12px; font-weight: 600; }
      .ac-qb small { font-size: 10px; color: var(--ac-accent); text-transform: capitalize; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; }
      /* control tabs */
      .ac-tabs { display: flex; gap: 3px; padding: 3px; margin: 2px 0 12px; border-radius: 12px; background: var(--ac-tile); border: 1px solid var(--ac-line); }
      .ac-tabs button { flex: 1; padding: 9px 4px; cursor: pointer; font: inherit; font-size: 12px; font-weight: 600; color: var(--ac-muted); background: transparent; border: 0; border-radius: 9px; }
      .ac-tabs button[aria-selected="true"] { color: #fff; background: linear-gradient(135deg, #1d4ed8, #2f7fe8); }
      .ac-tiles { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
      .ac-tiles.n3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
      .ac-tile {
        display: flex; flex-direction: column; align-items: center; gap: 6px; padding: 13px 4px 11px; cursor: pointer; text-align: center;
        font: inherit; color: var(--ac-text); background: var(--ac-tile); border: 1px solid var(--ac-line); border-radius: 14px; position: relative; min-width: 0;
        transition: border-color .15s, background .15s;
      }
      .ac-tile .ic { font-size: 22px; line-height: 1; color: var(--ac-accent); }
      .ac-tile b { font-size: 13px; }
      .ac-tile small { font-size: 9.5px; line-height: 1.25; color: var(--ac-muted); }
      .ac-tile:hover:not(:disabled) { border-color: color-mix(in srgb, var(--ac-accent) 60%, transparent); }
      .ac-tile[aria-pressed="true"] { border-color: var(--ac-accent); background: color-mix(in srgb, var(--ac-accent) 14%, transparent); box-shadow: 0 0 0 1px var(--ac-accent) inset; }
      .ac-tile[aria-pressed="true"]::after { content: "✓"; position: absolute; top: 5px; right: 6px; width: 15px; height: 15px; display: grid; place-items: center; font-size: 9px; font-weight: 800; color: #fff; background: var(--ac-accent); border-radius: 50%; }
      .ac-tile:disabled { opacity: .45; cursor: not-allowed; }
      /* device info */
      .ac-dev { display: grid; grid-template-columns: minmax(0, 1fr) 150px; gap: 14px; }
      .ac-dev dl { margin: 0; display: grid; gap: 10px; }
      .ac-dev dl div { display: grid; grid-template-columns: 96px minmax(0, 1fr); gap: 8px; font-size: 12px; align-items: center; }
      .ac-dev dt { color: var(--ac-muted); }
      .ac-dev dd { margin: 0; font-weight: 600; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
      .ac-health { display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 4px; padding: 12px 8px; text-align: center; border-radius: 14px; background: var(--ac-tile); border: 1px solid var(--ac-line); }
      .ac-health .shield { width: 44px; height: 44px; display: grid; place-items: center; border-radius: 50%; color: var(--ac-good); background: color-mix(in srgb, var(--ac-good) 14%, transparent); }
      .ac-health.bad .shield { color: var(--ac-bad); background: color-mix(in srgb, var(--ac-bad) 14%, transparent); }
      .ac-health b { font-size: 12px; color: var(--ac-good); }
      .ac-health.bad b { color: var(--ac-bad); }
      .ac-health small { font-size: 10px; color: var(--ac-muted); }
      /* energy / history / schedule */
      .ac-range { display: flex; gap: 4px; margin: 0 0 12px; }
      .ac-range button { padding: 6px 12px; cursor: pointer; font: inherit; font-size: 11px; font-weight: 600; color: var(--ac-muted); background: var(--ac-tile); border: 1px solid var(--ac-line); border-radius: 8px; }
      .ac-range button[aria-pressed="true"] { color: #fff; background: #1d4ed8; border-color: #1d4ed8; }
      .ac-energy { display: grid; grid-template-columns: 112px minmax(0, 1fr); gap: 12px; align-items: center; }
      .ac-ring { position: relative; width: 112px; height: 112px; }
      .ac-ring svg { width: 100%; height: 100%; display: block; }
      .ac-ring .trk { stroke: var(--ac-track); }
      .ac-ring .val { stroke: var(--ac-accent-2); transition: stroke-dasharray .5s; filter: drop-shadow(0 0 5px var(--ac-glow)); }
      .ac-ring div { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; }
      .ac-ring b { font-size: 21px; } .ac-ring small { font-size: 10px; color: var(--ac-muted); }
      .ac-kv { display: grid; gap: 9px; }
      .ac-kv div { display: flex; flex-direction: column; font-size: 10.5px; color: var(--ac-muted); }
      .ac-kv b { font-size: 15px; color: var(--ac-text); }
      .ac-note { margin: 10px 0 0; font-size: 10px; line-height: 1.4; color: var(--ac-muted); }
      .ac-chart { width: 100%; height: 150px; display: block; }
      .ac-chart text { fill: var(--ac-muted); font-size: 9px; font-family: inherit; }
      .ac-chart .grid { stroke: var(--ac-track); stroke-width: 1; }
      .ac-chart .room { fill: none; stroke: var(--ac-accent); stroke-width: 2; stroke-linejoin: round; }
      .ac-chart .tgtl { fill: none; stroke: var(--ac-accent-2); stroke-width: 1.4; stroke-dasharray: 4 3; opacity: .8; }
      .ac-chart .area { fill: color-mix(in srgb, var(--ac-accent) 14%, transparent); stroke: none; }
      .ac-empty { padding: 26px 10px; text-align: center; font-size: 12px; color: var(--ac-muted); }
      .ac-sum { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 6px; margin-top: 10px; }
      .ac-sum div { padding: 8px; border-radius: 10px; background: var(--ac-tile); border: 1px solid var(--ac-line); min-width: 0; }
      .ac-sum small { display: block; font-size: 9.5px; color: var(--ac-muted); }
      .ac-sum b { font-size: 13px; }
      .ac-rules { list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; }
      .ac-rule { display: flex; align-items: center; gap: 10px; padding: 9px 10px; border-radius: 12px; background: var(--ac-tile); border: 1px solid var(--ac-line); }
      .ac-rule .ri { flex: none; width: 32px; height: 32px; display: grid; place-items: center; font-size: 16px; border-radius: 50%; background: color-mix(in srgb, var(--ac-warm) 16%, transparent); }
      .ac-rule div { flex: 1; min-width: 0; }
      .ac-rule b { display: block; font-size: 12.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .ac-rule small { font-size: 10.5px; color: var(--ac-muted); }
      .ac-rule .del { flex: none; padding: 4px 6px; cursor: pointer; font: inherit; font-size: 12px; color: var(--ac-muted); background: transparent; border: 0; border-radius: 6px; }
      .ac-rule .del:hover { color: var(--ac-bad); }
      .ac-sw { position: relative; width: 38px; height: 22px; flex: none; cursor: pointer; }
      .ac-sw input { position: absolute; opacity: 0; inset: 0; margin: 0; cursor: pointer; }
      .ac-sw span { position: absolute; inset: 0; border-radius: 99px; background: var(--ac-track); transition: background .2s; }
      .ac-sw span::after { content: ""; position: absolute; top: 3px; left: 3px; width: 16px; height: 16px; border-radius: 50%; background: #fff; transition: transform .2s; }
      .ac-sw input:checked + span { background: #2563eb; }
      .ac-sw input:checked + span::after { transform: translateX(16px); }
      .ac-sw input:focus-visible + span { outline: 2px solid var(--ac-accent-2); outline-offset: 2px; }
      .ac-add { width: 100%; margin-top: 10px; padding: 10px; cursor: pointer; font: inherit; font-size: 12px; font-weight: 700; color: var(--ac-accent); background: color-mix(in srgb, var(--ac-accent) 10%, transparent); border: 1px solid var(--ac-line); border-radius: 12px; }
      .ac-add:hover { border-color: var(--ac-accent); }
      .ac-form { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; margin-top: 10px; padding: 10px; border-radius: 12px; background: var(--ac-tile); border: 1px solid var(--ac-line); }
      .ac-form[hidden] { display: none; }
      .ac-form label { display: flex; flex-direction: column; gap: 3px; font-size: 10px; color: var(--ac-muted); }
      .ac-form label.wide { grid-column: 1 / -1; }
      .ac-form input, .ac-form select { font: inherit; font-size: 12px; padding: 7px 8px; color: var(--ac-text); background: var(--ac-panel); border: 1px solid var(--ac-line); border-radius: 8px; min-width: 0; }
      .ac-form .row { grid-column: 1 / -1; display: flex; gap: 8px; justify-content: flex-end; }
      .ac-form .row button { padding: 7px 14px; cursor: pointer; font: inherit; font-size: 11px; font-weight: 700; color: var(--ac-text); background: var(--ac-tile); border: 1px solid var(--ac-line); border-radius: 8px; }
      .ac-form .row button.go { color: #fff; background: #1d4ed8; border-color: #1d4ed8; }
      /* assistant */
      .ac-chat { display: flex; flex-direction: column; gap: 8px; height: 100%; }
      .ac-log { flex: 1; min-height: 130px; max-height: 220px; overflow: auto; display: flex; flex-direction: column; gap: 7px; }
      .ac-b { max-width: 92%; padding: 8px 11px; font-size: 12px; line-height: 1.45; border-radius: 12px; background: var(--ac-tile); border: 1px solid var(--ac-line); }
      .ac-b.me { align-self: flex-end; color: #fff; background: #1d4ed8; border-color: #1d4ed8; }
      .ac-b.err { color: var(--ac-bad); }
      .ac-chips { display: flex; flex-direction: column; gap: 5px; }
      .ac-chips button { text-align: left; padding: 7px 10px; cursor: pointer; font: inherit; font-size: 11px; color: var(--ac-text); background: var(--ac-tile); border: 1px solid var(--ac-line); border-radius: 9px; }
      .ac-chips button:hover { border-color: var(--ac-accent); }
      .ac-ask { display: flex; gap: 6px; }
      .ac-ask input { flex: 1; min-width: 0; font: inherit; font-size: 12px; padding: 9px 11px; color: var(--ac-text); background: var(--ac-panel); border: 1px solid var(--ac-line); border-radius: 99px; }
      .ac-ask button { flex: none; width: 38px; cursor: pointer; font-size: 15px; color: #fff; background: #1d4ed8; border: 0; border-radius: 50%; }
      .ac-msg { margin: 0; min-height: 1.3em; font-size: 11.5px; color: var(--ac-muted); }
      .ac-msg.err { color: var(--ac-bad); }
      .ac-setup { max-width: 640px; padding: 8px 4px; font-size: 13px; line-height: 1.6; }
      .ac-setup h4 { margin: 0 0 6px; font-size: 18px; }
      .ac-setup ol { margin: 10px 0; padding-left: 20px; }
      .ac-setup pre { margin: 8px 0; padding: 12px; border-radius: 10px; background: var(--ac-tile); border: 1px solid var(--ac-line); font-size: 12px; white-space: pre-wrap; min-height: 0; }
      .ac-setup button { padding: 9px 16px; cursor: pointer; font: inherit; font-weight: 700; color: #fff; background: #1d4ed8; border: 0; border-radius: 10px; }
      .ac-setup .note { color: var(--ac-muted); font-size: 12px; }
      .ac-login { display: grid; gap: 12px; margin: 14px 0 10px; padding: 18px; border-radius: 16px; border: 1px solid var(--ac-line); background: var(--ac-panel); }
      .ac-login label { display: grid; gap: 6px; font-size: 11px; font-weight: 600; letter-spacing: .5px; color: var(--ac-muted); }
      .ac-login input { font: inherit; font-size: 14px; padding: 11px 12px; color: var(--ac-text); background: var(--ac-tile); border: 1px solid var(--ac-line); border-radius: 10px; min-width: 0; width: 100%; box-sizing: border-box; }
      .ac-login input:focus { outline: 2px solid var(--ac-accent); outline-offset: 1px; }
      .ac-pw { position: relative; display: flex; }
      .ac-pw input { padding-right: 62px; }
      .ac-pw button { position: absolute; right: 6px; top: 50%; transform: translateY(-50%); padding: 5px 9px; font-size: 11px; color: var(--ac-accent); background: transparent; border: 0; border-radius: 6px; cursor: pointer; }
      .ac-login .go:disabled { opacity: .6; cursor: progress; }
      .ac-login .err { margin: 0; min-height: 1.2em; font-size: 12px; color: var(--ac-bad); }
      .ac-screen { color-scheme: dark; scrollbar-width: thin; scrollbar-color: var(--ac-track) transparent; }
      :root[data-theme="light"] .ac-screen { color-scheme: light; }
      .ac-log { scrollbar-width: thin; scrollbar-color: var(--ac-track) transparent; max-height: 280px; }
      .ac-log::-webkit-scrollbar, .ac-screen::-webkit-scrollbar { width: 8px; }
      .ac-log::-webkit-scrollbar-thumb, .ac-screen::-webkit-scrollbar-thumb { background: var(--ac-track); border-radius: 8px; }
      /* sidebar pages: Dashboard shows everything, the others show just their section */
      #acMain[data-view="ctl"] #acSecDev, #acMain[data-view="ctl"] .ac-g2 { display: none; }
      #acMain:not([data-view="all"]):not([data-view="ctl"]) .ac-panel { display: none; }
      #acMain[data-view="sch"] #acSecSch, #acMain[data-view="en"] #acSecEn, #acMain[data-view="hist"] #acSecHist,
      #acMain[data-view="dev"] #acSecDev, #acMain[data-view="ai"] #acSecAi { display: block; }
      #acMain:not([data-view="all"]):not([data-view="ctl"]) .ac-g1, #acMain:not([data-view="all"]):not([data-view="ctl"]) .ac-g2 { grid-template-columns: minmax(0, 780px); margin-top: 0 !important; }
      #acMain[data-view="hist"] .ac-chart { height: 300px; }
      #acMain[data-view="ai"] .ac-log { max-height: 52vh; }
      #acMain[data-view="en"] .ac-energy { grid-template-columns: 150px minmax(0, 1fr); }
      #acMain[data-view="en"] .ac-ring { width: 150px; height: 150px; }
      .ac-ask .mic { flex: none; width: 38px; cursor: pointer; font-size: 16px; color: var(--ac-text); background: var(--ac-tile); border: 1px solid var(--ac-line); border-radius: 50%; }
      .ac-ask .mic.rec { color: #fff; background: var(--ac-bad); border-color: var(--ac-bad); animation: blink 1s infinite; }
      /* larger, easier-to-read text */
      .ac-main { font-size: 15px; }
      .ac-top h2 { font-size: 30px; } .ac-top p { font-size: 15px; }
      .ac-nav button { font-size: 15px; padding: 13px 14px; }
      .ac-brand b { font-size: 18px; } .ac-brand small { font-size: 10.5px; }
      .ac-side-ai b { font-size: 14px; } .ac-side-ai small { font-size: 12.5px; } .ac-side-ai button { font-size: 13px; padding: 10px; }
      .ac-live { font-size: 13.5px; } .ac-live small { font-size: 11.5px; }
      .ac-panel h3 { font-size: 18px; } .ac-panel .sub { font-size: 13.5px; }
      .ac-pill-state { font-size: 14.5px; } .ac-pill-state em { font-size: 13px; }
      .ac-mini small { font-size: 13.5px; } .ac-mini b { font-size: 28px; } .ac-mini span { font-size: 13px; }
      .ac-center .lbl { font-size: 14px; } .ac-center .rng { font-size: 12px; }
      .ac-qb b { font-size: 14px; } .ac-qb small { font-size: 12.5px; }
      .ac-tabs button { font-size: 14px; padding: 10px 4px; }
      .ac-tile b { font-size: 15.5px; } .ac-tile small { font-size: 12px; } .ac-tile .ic { font-size: 24px; }
      .ac-dev dl div { font-size: 14.5px; grid-template-columns: 118px minmax(0, 1fr); }
      .ac-health b { font-size: 14.5px; } .ac-health small { font-size: 12.5px; }
      .ac-range button { font-size: 13.5px; padding: 7px 13px; }
      .ac-ring b { font-size: 25px; } .ac-ring small { font-size: 12px; }
      .ac-kv div { font-size: 13px; } .ac-kv b { font-size: 18px; }
      .ac-note { font-size: 12.5px; }
      .ac-chart text { font-size: 12px; }
      .ac-sum small { font-size: 11.5px; } .ac-sum b { font-size: 15.5px; }
      .ac-rule b { font-size: 15px; } .ac-rule small { font-size: 13px; }
      .ac-add { font-size: 14.5px; padding: 12px; }
      .ac-form label { font-size: 12.5px; } .ac-form input, .ac-form select { font-size: 14.5px; }
      .ac-form .row button { font-size: 13px; }
      .ac-b { font-size: 14.5px; } .ac-chips button { font-size: 13.5px; padding: 9px 11px; }
      .ac-ask input { font-size: 14.5px; } .ac-ask .mic, .ac-ask button { width: 42px; height: 42px; }
      .ac-msg { font-size: 13.5px; } .ac-setup { font-size: 15px; } .ac-empty { font-size: 14px; }
      .ac-login label { font-size: 13px; } .ac-login input { font-size: 15px; } .ac-login .err { font-size: 13.5px; }
      .ac-brand b { font-size: 16px; white-space: nowrap; } .ac-brand small { font-size: 9.5px; letter-spacing: .6px; white-space: nowrap; }
      .ac-brand > div { min-width: 0; }
      .ac-dev { grid-template-columns: 1fr; }
      .ac-health { flex-direction: row; justify-content: flex-start; gap: 4px 14px; flex-wrap: wrap; text-align: left; padding: 12px 14px; }
      .ac-health > * { margin: 0; }
      .ac-health b, .ac-health small { flex: 1 1 140px; }
      .ac-dev dd { white-space: normal; overflow-wrap: anywhere; }
      .ac-tabs button { white-space: nowrap; }
      .ac-wide { margin-top: 16px; }
      .ac-rep-head { display: flex; gap: 10px; align-items: center; justify-content: space-between; flex-wrap: wrap; margin-bottom: 10px; }
      .ac-rep-head .ac-range { margin: 0; }
      .ac-dl { width: auto; margin: 0; padding: 9px 16px; }
      .ac-chart.rep { height: auto; max-height: 340px; }
      .ac-chart .bar { fill: var(--ac-accent); }
      .ac-chart .bar.today { fill: var(--ac-accent-2); }
      .ac-chart .bval { fill: var(--ac-text); font-size: 12px; text-anchor: middle; }
      #acRepSum { grid-template-columns: repeat(4, minmax(0, 1fr)); margin: 12px 0 0; }
      .ac-tablewrap { overflow-x: auto; margin-top: 14px; }
      .ac-table { width: 100%; border-collapse: collapse; font-size: 14px; }
      .ac-table th { text-align: left; font-weight: 600; font-size: 12px; color: var(--ac-muted); padding: 8px 12px; border-bottom: 1px solid var(--ac-line); white-space: nowrap; }
      .ac-table td { padding: 10px 12px; border-bottom: 1px solid var(--ac-line); white-space: nowrap; }
      .ac-table tr.today td { color: var(--ac-accent-2); font-weight: 700; }
      .ac-table td.zero { color: var(--ac-muted); }
      .ac-b { white-space: pre-line; }
      #acMain[data-view="ctl"] #acSecRep { display: none; }
      #acMain[data-view="rep"] #acSecRep { display: block; margin-top: 0; }
      @media (max-width: 640px) { #acRepSum { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
      .ac-head-row { display: flex; justify-content: space-between; align-items: flex-start; gap: 10px; }
      .ac-head-row > div { flex: 1; min-width: 0; }
      .ac-head-row .ac-sel { flex: none; width: auto; min-width: 118px; max-width: 160px; margin: 0; }
      .ac-sel {
        flex: none; font: inherit; font-size: 14px; font-weight: 600; color: var(--ac-text); cursor: pointer;
        padding: 8px 32px 8px 16px; border-radius: 99px; border: 1px solid var(--ac-line); appearance: none;
        background: var(--ac-tile) url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='8' viewBox='0 0 12 8'%3E%3Cpath d='M1 1.5l5 5 5-5' fill='none' stroke='%238a9bbd' stroke-width='1.8' stroke-linecap='round'/%3E%3C/svg%3E") no-repeat right 13px center;
      }
      .ac-sel:focus-visible { outline: 2px solid var(--ac-accent); outline-offset: 2px; }
      #acMain .ac-chart.hist { height: auto; }
      .ac-chart .hline { fill: none; stroke: var(--ac-accent); stroke-width: 2.2; stroke-linecap: round; stroke-linejoin: round; filter: drop-shadow(0 0 3px var(--ac-glow)); }
      .ac-chart .hdot { fill: var(--ac-accent-2); filter: drop-shadow(0 0 4px var(--ac-accent-2)); }
      .ac-chart .hnote { text-anchor: middle; font-size: 13px; }
      .ac-sum.icons { margin-top: 12px; }
      .ac-sum.icons div { display: flex; align-items: center; gap: 10px; padding: 10px 11px; }
      .ac-sum.icons .ico { flex: none; width: 36px; height: 36px; display: grid; place-items: center; border-radius: 50%; color: var(--ac-accent); background: color-mix(in srgb, var(--ac-accent) 14%, transparent); border: 1px solid var(--ac-line); }
      .ac-sum.icons span:last-child { min-width: 0; }
      .ac-sum.icons b { display: block; white-space: nowrap; }
      @media (max-width: 1600px) { .ac-g2 { grid-template-columns: repeat(2, minmax(0, 1fr)); } }
      @media (max-width: 980px) {
        .ac-app { grid-template-columns: 1fr; }
        .ac-side { position: static; height: auto; flex-direction: row; align-items: center; padding: 10px 12px; overflow-x: auto; }
        .ac-brand { padding: 0 8px 0 0; } .ac-brand small, .ac-side-ai { display: none; }
        .ac-nav { flex-direction: row; } .ac-nav button { white-space: nowrap; padding: 9px 11px; }
        .ac-g1 { grid-template-columns: 1fr; }
      }
      @media (max-width: 640px) {
        .ac-main { padding: 14px 12px 24px; }
        .ac-g2 { grid-template-columns: 1fr; }
        .ac-hero-mid { grid-template-columns: 1fr 1fr; }
        .ac-hero-mid .ac-dial-wrap { grid-column: 1 / -1; grid-row: 1; justify-self: center; width: min(250px, 100%); }
        .ac-pill-state { position: static; margin-top: 8px; flex-direction: row; gap: 10px; }
        .ac-hero-top { flex-direction: column; align-items: center; }
        .ac-dev { grid-template-columns: 1fr; }
        .ac-tiles { grid-template-columns: repeat(2, minmax(0, 1fr)); }
        .ac-tiles.n3 { grid-template-columns: repeat(3, minmax(0, 1fr)); }
        .ac-top h2 { font-size: 20px; }
      }
      @media (prefers-reduced-motion: reduce) {
        .ac-screen { animation: none; }
        .ac-dial .val, .ac-ring .val, .ac-tile, .ac-sw span, .ac-sw span::after { transition: none; }
        .ac-live.on i, .ac-hero.on .ac-air { animation: none; }
      }

      /* Full screen (voice "full screen" or the ⛶ button) shows the whole dashboard. */
      #maxBtn[aria-pressed="true"] { color: #04121a; background: var(--neon-green); }

      /* --- Feed HUD: animated frame layered over the camera / AI visual --- */
      .video-wrap { --hud: var(--neon-green); animation: feedGlow 4s ease-in-out infinite; }
      .video-wrap.is-live { --hud: #22d3ee; }
      @keyframes feedGlow {
        0%, 100% { box-shadow: 0 0 0 rgba(16, 185, 129, 0); }
        50% { box-shadow: 0 0 22px rgba(16, 185, 129, 0.18), inset 0 0 30px rgba(16, 185, 129, 0.06); }
      }
      .feed-hud {
        position: absolute; inset: 0; z-index: 3;
        pointer-events: none;
        color: var(--hud);
        font-size: 10px; letter-spacing: 2px; text-transform: uppercase;
      }
      /* Corner brackets that breathe inward. */
      .hud-corner {
        position: absolute; width: 34px; height: 34px;
        border: 2px solid var(--hud);
        filter: drop-shadow(0 0 4px var(--hud));
        opacity: 0.85;
        animation: cornerBreathe 3s ease-in-out infinite;
      }
      .hud-corner.tl { top: 12px; left: 12px; border-right: 0; border-bottom: 0; --dx: 1; --dy: 1; }
      .hud-corner.tr { top: 12px; right: 12px; border-left: 0; border-bottom: 0; --dx: -1; --dy: 1; }
      .hud-corner.bl { bottom: 12px; left: 12px; border-right: 0; border-top: 0; --dx: 1; --dy: -1; }
      .hud-corner.br { bottom: 12px; right: 12px; border-left: 0; border-top: 0; --dx: -1; --dy: -1; }
      @keyframes cornerBreathe {
        0%, 100% { transform: translate(0, 0); }
        50% { transform: translate(calc(var(--dx) * 5px), calc(var(--dy) * 5px)); }
      }
      /* Scan beam sweeping the panel. */
      .hud-scan {
        position: absolute; left: 0; right: 0; top: 0; height: 90px;
        background: linear-gradient(to bottom, transparent, rgba(16, 185, 129, 0.10) 85%, var(--hud) 100%);
        opacity: 0.55;
        mix-blend-mode: screen;
        animation: hudScan 5s cubic-bezier(.45, 0, .55, 1) infinite;
      }
      /* The sweeping beam is only for standby; it would cut across faces on camera. */
      .video-wrap.is-live .hud-scan { display: none; }
      .hud-scan::after {
        content: ""; position: absolute; left: 0; right: 0; bottom: 0; height: 1px;
        background: var(--hud); box-shadow: 0 0 12px 2px var(--hud);
      }
      @keyframes hudScan {
        0% { transform: translateY(-100%); }
        100% { transform: translateY(calc(var(--feed-h, 600px) + 10px)); }
      }
      /* Center reticle: shown while the camera is live. */
      .hud-reticle {
        position: absolute; left: 50%; top: 50%;
        width: min(46%, 320px); aspect-ratio: 1;
        transform: translate(-50%, -50%) scale(0.85);
        opacity: 0;
        transition: opacity .5s ease, transform .6s cubic-bezier(.2, .8, .2, 1);
      }
      .video-wrap.is-live .hud-reticle { opacity: 1; transform: translate(-50%, -50%) scale(1); }
      /* Once a face is locked, the tracking boxes take over from the reticle. */
      .video-wrap.is-live.tracking .hud-reticle { opacity: 0; transform: translate(-50%, -50%) scale(1.25); }
      .face-canvas { position: absolute; inset: 0; width: 100%; height: 100%; }
      /* Portrait-scan look while live: the feed sits in a glowing circle on a
         deep violet backdrop; the canvas draws the frame, mesh and gauges. */
      .video-wrap.is-live:not(.staged) {
        background:
          radial-gradient(circle at 50% 48%, rgba(99, 102, 241, 0.35), transparent 55%),
          radial-gradient(circle at 85% 90%, rgba(217, 70, 239, 0.18), transparent 45%),
          linear-gradient(160deg, #1e1b4b, #0b1026 60%, #160f33);
      }
      .video-wrap.is-live:not(.staged) video {
        object-fit: cover;
        background: transparent;
        clip-path: circle(var(--scan-r, 36%) at 50% 50%);
      }
      .video-wrap.is-live:not(.staged) .hud-reticle { display: none; }
      /* Full photo inside the HUD frame (JS sets --fx/--fy/--fw/--fh). */
      .video-wrap.is-live:not(.staged) video#video {
        position: absolute !important;
        left: var(--fx, 15%); top: var(--fy, 10%);
        width: var(--fw, 70%) !important; height: var(--fh, 80%) !important;
        object-fit: contain !important;
        clip-path: inset(0 round 10px) !important;
        border-radius: 10px;
        background: #000 !important;
        z-index: 1 !important;
      }
      #videoBlur { display: none; }
      .video-wrap.is-live:not(.staged) video#videoBlur {
        display: block !important;
        position: absolute !important; z-index: 0;
        left: calc(var(--cx, 50%) - var(--cr, 30%)) !important; top: calc(var(--cy, 50%) - var(--cr, 30%)) !important;
        width: calc(var(--cr, 30%) * 2) !important; height: calc(var(--cr, 30%) * 2) !important;
        object-fit: cover !important; border-radius: 50%;
        clip-path: circle(50% at 50% 50%) !important;
        filter: blur(16px) brightness(0.45) saturate(1.2);
        transform: translateX(var(--scan-shift, 0px)) !important;
        background: transparent !important;
        pointer-events: none;
      }
      .hud-reticle svg { width: 100%; height: 100%; overflow: visible; }
      .hud-reticle .ring-a { transform-origin: 50% 50%; animation: spin 14s linear infinite; }
      .hud-reticle .ring-b { transform-origin: 50% 50%; animation: spin 9s linear infinite reverse; }
      .hud-reticle .ticks { transform-origin: 50% 50%; animation: reticlePulse 2.4s ease-in-out infinite; }
      @keyframes spin { to { transform: rotate(360deg); } }
      @keyframes reticlePulse { 50% { transform: scale(0.94); opacity: 0.6; } }
      /* Telemetry text. */
      .hud-tag { position: absolute; display: flex; flex-direction: column; gap: 3px; text-shadow: 0 0 6px var(--hud); }
      .hud-tag.top-left { top: 18px; left: 56px; }
      .hud-tag.bottom-right { bottom: 18px; right: 56px; text-align: right; opacity: 0.8; }
      .hud-tag.top-right { top: 38px; right: 56px; text-align: right; align-items: flex-end; }
      /* IP + geotag stamp: only while the camera is live. */
      .hud-geo { display: none; }
      .video-wrap.is-live .hud-geo { display: flex; }
      /* Red stamp, with a dark outline so it stays readable on bright video. */
      .hud-tag.hud-geo, .hud-tag.hud-geo b {
        color: #ff3b3b;
        text-shadow: 0 0 2px #000, 0 0 4px #000, 0 0 8px rgba(255, 59, 59, 0.6);
      }
      .hud-tag b { font-weight: 700; color: #fff; text-shadow: 0 0 8px var(--hud); }
      .hud-live-dot {
        display: inline-block; width: 6px; height: 6px; border-radius: 50%;
        background: var(--hud); margin-right: 6px; vertical-align: middle;
        box-shadow: 0 0 6px var(--hud); animation: blink 1.2s infinite;
      }
      /* Signal meter bars. */
      .hud-bars { display: inline-flex; gap: 2px; align-items: flex-end; height: 10px; margin-left: 6px; vertical-align: middle; }
      .hud-bars i { width: 2px; background: var(--hud); animation: barJitter 1.1s ease-in-out infinite; }
      .hud-bars i:nth-child(1) { height: 30%; animation-delay: -.2s; }
      .hud-bars i:nth-child(2) { height: 55%; animation-delay: -.5s; }
      .hud-bars i:nth-child(3) { height: 80%; animation-delay: -.8s; }
      .hud-bars i:nth-child(4) { height: 100%; animation-delay: -.3s; }
      @keyframes barJitter { 50% { transform: scaleY(0.4); } }
      .hud-bars i { transform-origin: bottom; }
      /* Boot flash when the camera comes online. */
      .hud-boot {
        position: absolute; inset: 0; opacity: 0;
        background: radial-gradient(circle at center, rgba(34, 211, 238, 0.35), transparent 65%);
      }
      .video-wrap.booting .hud-boot { animation: hudBoot .9s ease-out; }
      .video-wrap.booting video { animation: feedReveal .9s cubic-bezier(.2, .8, .2, 1); }
      @keyframes hudBoot { 0% { opacity: 1; } 100% { opacity: 0; } }
      @keyframes feedReveal {
        0% { clip-path: inset(50% 0 50% 0); filter: brightness(2.2) saturate(0); }
        60% { clip-path: inset(0 0 0 0); filter: brightness(1.3) saturate(0.6); }
        100% { clip-path: inset(0 0 0 0); filter: none; }
      }
      /* Faster REC blink while actually live. */
      .video-wrap.is-live::before { animation-duration: 1s; }

      video { width: 100%; height: 100%; object-fit: contain; background: #000; }
      .no-signal { color: var(--no-signal-color); letter-spacing: 4px; font-size: 18px; }

      /* System Ready Tag */
      .sys-ready {
        position: absolute;
        bottom: 20px;
        left: 20px;
        font-size: 10px;
        color: rgba(255,255,255,0.3);
        letter-spacing: 1px;
      }

      /* Voice listening overlay + animated sound wave */
      .voice-overlay {
        position: fixed;
        inset: 0;
        z-index: 1000;
        display: none;
        align-items: center;
        justify-content: center;
        background: radial-gradient(circle at center, rgba(5,11,20,0.7), rgba(5,11,20,0.94));
        backdrop-filter: blur(8px);
        -webkit-backdrop-filter: blur(8px);
      }
      .voice-overlay.active { display: flex; }

      .voice-card {
        position: relative;
        width: min(400px, calc(100vw - 32px));
        padding: 36px 32px 24px;
        border-radius: 18px;
        background: linear-gradient(180deg, rgba(16, 185, 129, 0.06), transparent 45%), var(--panel-bg);
        border: 1px solid var(--panel-border);
        box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55), 0 0 50px rgba(16, 185, 129, 0.18);
        text-align: center;
        overflow: hidden;
        animation: onboardIn 0.35s cubic-bezier(.2, .9, .3, 1.2);
      }
      .voice-card::before {
        content: "";
        position: absolute;
        top: 0; left: 0; right: 0;
        height: 2px;
        background: linear-gradient(90deg, transparent, var(--neon-green), transparent);
      }

      .voice-mic {
        position: relative;
        width: 76px; height: 76px;
        margin: 0 auto 22px;
        border-radius: 50%;
        display: grid; place-items: center;
        background: radial-gradient(circle at 35% 30%, #34d399, var(--neon-green) 55%, #047857);
        color: #04110c;
        box-shadow: 0 0 30px var(--neon-glow);
      }
      .voice-mic svg { width: 32px; height: 32px; }
      .voice-mic::before, .voice-mic::after {
        content: "";
        position: absolute;
        inset: 0;
        border-radius: 50%;
        border: 2px solid var(--neon-green);
        animation: voiceRipple 2s ease-out infinite;
      }
      .voice-mic::after { animation-delay: 1s; }
      @keyframes voiceRipple {
        from { transform: scale(1); opacity: 0.7; }
        to   { transform: scale(1.9); opacity: 0; }
      }

      .voice-wave {
        display: flex;
        align-items: center;
        justify-content: center;
        gap: 5px;
        height: 48px;
        margin-bottom: 18px;
      }
      .voice-wave span {
        display: block;
        width: 4px;
        height: 8px;
        border-radius: 4px;
        background: linear-gradient(180deg, #34d399, var(--neon-green));
        box-shadow: 0 0 8px var(--neon-glow);
        animation: voiceBar 1.1s ease-in-out infinite;
      }
      .voice-wave span:nth-child(1)  { animation-delay: 0.00s; }
      .voice-wave span:nth-child(2)  { animation-delay: 0.10s; }
      .voice-wave span:nth-child(3)  { animation-delay: 0.20s; }
      .voice-wave span:nth-child(4)  { animation-delay: 0.30s; }
      .voice-wave span:nth-child(5)  { animation-delay: 0.40s; }
      .voice-wave span:nth-child(6)  { animation-delay: 0.50s; }
      .voice-wave span:nth-child(7)  { animation-delay: 0.40s; }
      .voice-wave span:nth-child(8)  { animation-delay: 0.30s; }
      .voice-wave span:nth-child(9)  { animation-delay: 0.20s; }
      .voice-wave span:nth-child(10) { animation-delay: 0.10s; }
      .voice-wave span:nth-child(11) { animation-delay: 0.00s; }

      @keyframes voiceBar {
        0%, 100% { height: 8px; opacity: 0.5; }
        50%      { height: 44px; opacity: 1; }
      }

      .voice-label {
        font-size: 20px;
        font-weight: 700;
        letter-spacing: 0.5px;
        color: var(--header-text);
        margin-bottom: 6px;
      }
      @keyframes voiceDots { 0%,20%{opacity:0} 50%{opacity:1} 100%{opacity:0} }
      .voice-dots { color: var(--neon-green); animation: voiceDots 1.4s steps(1) infinite; }
      .voice-hint {
        font-size: 12px;
        line-height: 1.6;
        color: var(--text-secondary);
        margin-bottom: 14px;
      }
      .voice-lang {
        display: inline-flex;
        align-items: center;
        gap: 6px;
        padding: 4px 10px;
        border-radius: 999px;
        border: 1px solid var(--panel-border);
        background: rgba(16, 185, 129, 0.08);
        font-size: 10px;
        letter-spacing: 1.5px;
        text-transform: uppercase;
        color: var(--neon-green);
        margin-bottom: 22px;
      }
      .voice-lang::before {
        content: "";
        width: 6px; height: 6px;
        border-radius: 50%;
        background: var(--alert-red);
        box-shadow: 0 0 8px var(--alert-red);
        animation: voiceDots 1.4s ease-in-out infinite;
      }
      /* Countdown bar that matches the 8s mic timeout. */
      .voice-timer {
        height: 3px;
        border-radius: 3px;
        background: var(--input-border);
        overflow: hidden;
        margin-bottom: 18px;
      }
      .voice-timer i {
        display: block;
        height: 100%;
        background: linear-gradient(90deg, #34d399, var(--neon-green));
        transform-origin: left;
      }
      .voice-overlay.active .voice-timer i { animation: voiceTimer 8s linear forwards; }
      @keyframes voiceTimer { from { transform: scaleX(1); } to { transform: scaleX(0); } }

      #voiceStopBtn.btn {
        width: 100%;
        padding: 13px 20px;
        border-radius: 10px;
        font-size: 12px;
        letter-spacing: 2px;
      }
      #voiceStopBtn.btn:hover {
        background: rgba(239, 68, 68, 0.12);
        border-color: var(--alert-red);
        color: var(--alert-red);
        box-shadow: 0 0 18px rgba(239, 68, 68, 0.3);
      }
      #voiceStopBtn .stop-sq {
        width: 10px; height: 10px;
        border-radius: 2px;
        background: currentColor;
      }
      .voice-foot {
        margin-top: 14px;
        font-size: 10px;
        letter-spacing: 1px;
        color: var(--text-secondary);
        opacity: 0.7;
      }
      .voice-foot kbd {
        font-family: inherit;
        padding: 1px 6px;
        border: 1px solid var(--input-border);
        border-radius: 4px;
      }

      /* Onboarding (ask name + gender on first load) */
      .onboard-overlay {
        position: fixed;
        inset: 0;
        z-index: 1100;
        display: none;
        align-items: center;
        justify-content: center;
        background: radial-gradient(circle at center, rgba(5,11,20,0.8), rgba(5,11,20,0.96));
        backdrop-filter: blur(8px);
        -webkit-backdrop-filter: blur(8px);
      }
      .onboard-overlay.active { display: flex; }

      .onboard-card {
        position: relative;
        width: min(440px, calc(100vw - 32px));
        background: linear-gradient(180deg, rgba(16, 185, 129, 0.06), transparent 40%), var(--panel-bg);
        border: 1px solid var(--panel-border);
        border-radius: 18px;
        padding: 36px 32px 24px;
        box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55), 0 0 0 1px rgba(16, 185, 129, 0.08), 0 0 50px rgba(16, 185, 129, 0.18);
        text-align: left;
        overflow: hidden;
        animation: onboardIn 0.45s cubic-bezier(.2, .9, .3, 1.2);
      }
      .onboard-card::before {
        content: "";
        position: absolute;
        top: 0; left: 0; right: 0;
        height: 2px;
        background: linear-gradient(90deg, transparent, var(--neon-green), transparent);
      }
      @keyframes onboardIn {
        from { opacity: 0; transform: translateY(14px) scale(0.97); }
        to   { opacity: 1; transform: none; }
      }
      .onboard-head { text-align: center; margin-bottom: 26px; }
      .onboard-logo {
        position: relative;
        width: 58px; height: 58px;
        margin: 0 auto 16px;
        border-radius: 50%;
        display: grid; place-items: center;
        background: radial-gradient(circle at 35% 30%, #34d399, var(--neon-green) 55%, #047857);
        color: #04110c;
        font-size: 24px;
        font-weight: 800;
        box-shadow: 0 0 24px var(--neon-glow);
      }
      .onboard-logo::after {
        content: "";
        position: absolute;
        inset: -7px;
        border-radius: 50%;
        border: 1px solid var(--neon-green);
        opacity: 0.5;
        animation: onboardPulse 2.4s ease-out infinite;
      }
      @keyframes onboardPulse {
        from { transform: scale(0.9); opacity: 0.6; }
        to   { transform: scale(1.35); opacity: 0; }
      }
      .onboard-kicker {
        font-size: 10px;
        letter-spacing: 3px;
        color: var(--text-secondary);
        text-transform: uppercase;
        margin-bottom: 6px;
      }
      .onboard-title {
        font-weight: 700;
        font-size: 22px;
        letter-spacing: 0.5px;
        color: var(--header-text);
        margin-bottom: 8px;
      }
      .onboard-title span { color: var(--neon-green); text-shadow: 0 0 14px var(--neon-glow); }
      .onboard-sub {
        font-size: 12px;
        line-height: 1.6;
        color: var(--text-secondary);
        margin: 0;
      }
      .onboard-field { margin-bottom: 20px; }
      .onboard-label {
        display: flex;
        justify-content: space-between;
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 2px;
        text-transform: uppercase;
        color: var(--text-secondary);
        margin-bottom: 8px;
      }
      .onboard-label em { font-style: normal; font-weight: 400; letter-spacing: 1px; opacity: 0.7; text-transform: none; }
      .onboard-input-wrap { position: relative; }
      .onboard-input-wrap svg {
        position: absolute;
        left: 14px; top: 50%;
        width: 16px; height: 16px;
        transform: translateY(-50%);
        color: var(--text-secondary);
        pointer-events: none;
      }
      .onboard-input-wrap input {
        width: 100%;
        box-sizing: border-box;
        padding: 14px 14px 14px 42px;
        border-radius: 10px;
        font-size: 15px;
      }
      .onboard-gender {
        display: grid;
        grid-template-columns: 1fr 1fr;
        gap: 12px;
      }
      .onboard-gender .btn {
        flex-direction: column;
        align-items: flex-start;
        gap: 4px;
        padding: 14px 16px;
        border-radius: 10px;
        text-align: left;
        text-transform: none;
        letter-spacing: 0;
        position: relative;
      }
      .onboard-gender .btn:active { transform: scale(0.98); }
      .onboard-gender .g-name { font-size: 14px; letter-spacing: 1px; text-transform: uppercase; }
      .onboard-gender .g-name b { font-size: 16px; margin-right: 6px; }
      .onboard-gender .g-hint { font-size: 10px; font-weight: 400; opacity: 0.65; }
      .onboard-gender .btn::after {
        content: "";
        position: absolute;
        top: 12px; right: 12px;
        width: 14px; height: 14px;
        border-radius: 50%;
        border: 1px solid var(--input-border);
        transition: all 0.2s ease;
      }
      .onboard-gender .btn.selected {
        background: rgba(16, 185, 129, 0.14);
        border-color: var(--neon-green);
        color: var(--neon-green);
        box-shadow: 0 0 18px rgba(16, 185, 129, 0.25), inset 0 0 0 1px var(--neon-green);
      }
      .onboard-gender .btn.selected::after {
        border-color: var(--neon-green);
        background: var(--neon-green);
        box-shadow: inset 0 0 0 3px var(--bg-color);
      }
      .onboard-err {
        min-height: 18px;
        margin: 4px 0 8px;
        font-size: 11px;
        letter-spacing: 0.5px;
        color: var(--alert-red);
      }
      .onboard-err:not(:empty)::before { content: "⚠ "; }
      #onboardStart.btn {
        width: 100%;
        padding: 15px 20px;
        border-radius: 10px;
        border: none;
        background: linear-gradient(135deg, #34d399, var(--neon-green) 50%, #059669);
        color: #04110c;
        font-size: 13px;
        letter-spacing: 2px;
        box-shadow: 0 8px 24px rgba(16, 185, 129, 0.35);
      }
      #onboardStart.btn:hover {
        filter: brightness(1.08);
        box-shadow: 0 10px 30px rgba(16, 185, 129, 0.5);
        color: #04110c;
      }
      #onboardStart.btn.is-disabled { opacity: 0.45; box-shadow: none; filter: grayscale(0.4); }
      #onboardStart .arrow { transition: transform 0.2s ease; }
      #onboardStart:hover .arrow { transform: translateX(4px); }
      .onboard-foot {
        margin-top: 16px;
        text-align: center;
        font-size: 10px;
        letter-spacing: 1px;
        color: var(--text-secondary);
        opacity: 0.7;
      }
      .onboard-foot kbd {
        font-family: inherit;
        padding: 1px 6px;
        border: 1px solid var(--input-border);
        border-radius: 4px;
      }

      /* Welcome toast shown to every user on load */
      .welcome-toast {
        position: fixed;
        top: -140px;
        left: 50%;
        transform: translateX(-50%);
        z-index: 1050;
        background: var(--panel-bg);
        border: 1px solid var(--neon-green);
        border-radius: 12px;
        padding: 14px 28px;
        box-shadow: 0 0 30px var(--neon-glow);
        color: var(--text-primary);
        text-align: center;
        max-width: 90vw;
        backdrop-filter: var(--glass-blur);
        -webkit-backdrop-filter: var(--glass-blur);
        opacity: 0;
        transition: top 0.5s cubic-bezier(.2,.8,.2,1), opacity 0.5s ease;
        pointer-events: none;
      }
      .welcome-toast.show { top: 24px; opacity: 1; }
      .welcome-toast .wt-title {
        font-weight: 700;
        font-size: 17px;
        letter-spacing: 1px;
        color: var(--neon-green);
        text-shadow: 0 0 12px var(--neon-glow);
      }
      .welcome-toast .wt-sub {
        display: block;
        font-size: 10px;
        color: var(--text-secondary);
        margin-top: 5px;
        letter-spacing: 2px;
        text-transform: uppercase;
      }

      /* Live detections box (face / person) inside the AI_Brain_Output panel */
      .detect-box {
        flex-shrink: 0;
        margin-top: 12px;
        border: 1px solid var(--input-border);
        border-radius: 8px;
        background: var(--pre-bg);
        overflow: hidden;
      }
      .detect-box-head {
        display: flex;
        align-items: center;
        gap: 8px;
        padding: 9px 12px;
        border-bottom: 1px solid var(--input-border);
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 2px;
        text-transform: uppercase;
        color: #60a5fa;
      }
      .detect-box-title { display: inline-flex; align-items: center; gap: 8px; flex: 1; }
      .detect-dot {
        width: 7px; height: 7px; border-radius: 50%;
        background: var(--text-secondary);
      }
      .detect-box.live .detect-dot {
        background: #ef4444;
        box-shadow: 0 0 8px #ef4444;
        animation: blink 1.2s infinite;
      }
      .detect-count {
        min-width: 20px;
        padding: 1px 7px;
        border-radius: 999px;
        text-align: center;
        letter-spacing: 0;
        color: var(--header-text);
        background: rgba(96, 165, 250, 0.15);
        border: 1px solid rgba(96, 165, 250, 0.35);
      }
      .detect-clear {
        background: none;
        border: 1px solid var(--input-border);
        border-radius: 5px;
        padding: 2px 8px;
        font: inherit;
        font-size: 9px;
        letter-spacing: 1px;
        color: var(--text-secondary);
        cursor: pointer;
      }
      .detect-clear:hover { color: var(--header-text); border-color: #60a5fa; }
      .detect-list {
        list-style: none;
        margin: 0;
        padding: 6px;
        display: flex;
        flex-direction: column;
        gap: 6px;
        max-height: 196px;
        overflow-y: auto;
      }
      .detect-empty {
        padding: 14px 8px;
        text-align: center;
        font-size: 11px;
        color: var(--text-secondary);
        opacity: 0.8;
      }
      .detect-toast {
        --dt-color: #22d3ee;
        position: relative;
        display: grid;
        grid-template-columns: auto 1fr auto;
        align-items: center;
        gap: 10px;
        padding: 8px 10px;
        border-radius: 7px;
        background: rgba(255, 255, 255, 0.02);
        border: 1px solid var(--input-border);
        border-left: 3px solid var(--dt-color);
        animation: dtIn 0.35s cubic-bezier(.2, .9, .3, 1.2);
      }
      .detect-toast.person { --dt-color: #4ade80; }
      .detect-toast.object { --dt-color: #fbbf24; }
      .detect-toast.fresh { background: color-mix(in srgb, var(--dt-color) 9%, transparent); }
      .detect-toast.leaving { animation: dtOut 0.25s ease forwards; }
      @keyframes dtIn  { from { opacity: 0; transform: translateY(-8px); } to { opacity: 1; transform: none; } }
      @keyframes dtOut { to { opacity: 0; transform: translateX(20px); } }
      .detect-toast .dt-icon {
        width: 30px; height: 30px;
        border-radius: 8px;
        display: grid; place-items: center;
        color: var(--dt-color);
        background: color-mix(in srgb, var(--dt-color) 14%, transparent);
        border: 1px solid color-mix(in srgb, var(--dt-color) 40%, transparent);
      }
      .detect-toast .dt-icon svg { width: 16px; height: 16px; }
      /* Face snapshot in place of the icon. */
      .detect-toast .dt-icon.has-thumb {
        width: 42px; height: 42px;
        padding: 0;
        overflow: hidden;
        border: 1px solid var(--dt-color);
        box-shadow: 0 0 10px color-mix(in srgb, var(--dt-color) 35%, transparent);
      }
      .detect-toast .dt-icon.has-thumb img { width: 100%; height: 100%; object-fit: cover; display: block; }
      .detect-toast .dt-main { min-width: 0; }
      .detect-toast .dt-title {
        display: flex;
        align-items: baseline;
        justify-content: space-between;
        gap: 8px;
        font-size: 12px;
        font-weight: 700;
        color: var(--header-text);
        margin-bottom: 2px;
      }
      .detect-toast .dt-time { font-size: 10px; font-weight: 400; color: var(--text-secondary); white-space: nowrap; }
      .detect-toast .dt-meta {
        display: flex;
        align-items: center;
        gap: 8px;
        font-size: 10px;
        letter-spacing: 0.5px;
        color: var(--text-secondary);
        white-space: nowrap;
        overflow: hidden;
        text-overflow: ellipsis;
      }
      .detect-toast .dt-conf {
        flex: 0 0 48px;
        height: 4px;
        border-radius: 2px;
        background: var(--input-border);
        overflow: hidden;
      }
      .detect-toast .dt-conf i { display: block; height: 100%; background: var(--dt-color); }
      .detect-toast .dt-close {
        background: none;
        border: none;
        color: var(--text-secondary);
        font-size: 14px;
        line-height: 1;
        cursor: pointer;
        padding: 2px 4px;
        opacity: 0.6;
      }
      .detect-toast .dt-close:hover { opacity: 1; color: var(--header-text); }

      /* ---------- Processing / thinking animation ---------- */
      .thinking { display: inline-flex; align-items: center; gap: 10px; }
      .dots-bounce { display: inline-flex; gap: 5px; }
      .dots-bounce i {
        width: 7px; height: 7px; border-radius: 50%;
        background: currentColor; box-shadow: 0 0 8px currentColor;
        animation: dotBounce 1.2s infinite ease-in-out both;
      }
      .dots-bounce i:nth-child(1) { animation-delay: -0.32s; }
      .dots-bounce i:nth-child(2) { animation-delay: -0.16s; }
      @keyframes dotBounce {
        0%, 80%, 100% { transform: scale(0.5); opacity: 0.4; }
        40% { transform: scale(1); opacity: 1; }
      }
      .thinking .label { letter-spacing: 1px; opacity: 0.85; }

      /* Blinking caret shown while text is typing out */
      .type-caret::after {
        content: "▋";
        margin-left: 1px;
        color: var(--ai-blue);
        animation: caretBlink 1s steps(1) infinite;
      }
      @keyframes caretBlink { 50% { opacity: 0; } }

      /* Indeterminate progress bar */
      .proc-bar {
        position: relative; height: 2px; margin-bottom: 10px;
        background: rgba(59, 130, 246, 0.15); border-radius: 2px;
        overflow: hidden; display: none;
      }
      .proc-bar.active { display: block; }
      .proc-bar::before {
        content: ""; position: absolute; left: -40%; width: 40%; height: 100%;
        background: var(--ai-blue); box-shadow: 0 0 10px var(--ai-blue);
        animation: procSlide 1.1s infinite ease-in-out;
      }
      @keyframes procSlide { 0% { left: -40%; } 100% { left: 100%; } }

      /* ---------- Responsive: tablets & phones ---------- */
      /* Stack the video feed above the log/AI panels on narrower screens. */
      @media (max-width: 1100px) {
        .main-area { grid-template-columns: 1fr; }
        .video-wrap { min-height: 260px; }
      }

      /* Single-column dashboard; allow the page to scroll vertically. */
      @media (max-width: 860px) {
        html, body { overflow-y: auto; height: auto; }
        .dashboard {
          grid-template-columns: 1fr;
          grid-template-rows: auto;
          height: auto;
          min-height: 100vh;
          gap: 14px;
          padding: 14px;
        }
        .header { grid-column: 1; }
        .controls-area { grid-column: 1; grid-row: auto; }
        .main-area { grid-column: 1; grid-row: auto; }
        pre { min-height: 150px; }
        .scanline-overlay { display: none; } /* avoids jank while scrolling */
      }

      /* Phones: let the header wrap and tighten spacing. */
      @media (max-width: 480px) {
        .header {
          flex-wrap: wrap;
          gap: 10px;
          padding: 14px;
        }
        .header-title { font-size: 17px; letter-spacing: 2px; }
        .control-group { margin-bottom: 18px; }
        .welcome-toast { padding: 12px 18px; max-width: 94vw; }
        .welcome-toast .wt-title { font-size: 15px; }
        input, select, .btn { padding: 12px; }
      }

      /* Respect users who prefer reduced motion. */
      @media (prefers-reduced-motion: reduce) {
        .scanline-overlay, .dot, .video-wrap, .video-wrap::before, .feed-hud *,
        .video-wrap.booting video, .video-wrap.booting .hud-boot,
        .dots-bounce i, .proc-bar::before, .type-caret::after,
        .media-player, .media-eq i { animation: none; }
        .media-item, .news-item a, .nb-card { animation: none; opacity: 1; }
        .stage, .video-wrap.staged video, .nb-run, .reader, .bt-screen { animation: none; }
        .bt-progress i, .bt-switch span, .bt-switch span::after { transition: none; }
        .news-live, .news-refresh.spin { animation: none; }
      }

    
      /* ================================================================
         Professional polish layer: one consistent look for every panel.
         Kept last so it refines the base styles above without rewriting them.
         ================================================================ */
      :root {
        --ui-radius: 14px;
        --ui-radius-sm: 9px;
        --ui-line: rgba(148, 163, 184, 0.12);
        --ui-surface: rgba(12, 20, 34, 0.78);
        --ui-surface-2: rgba(255, 255, 255, 0.025);
        --ui-muted: #64748b;
        --ui-strong: #e2e8f0;
        --ui-accent-2: #60a5fa;
      }
      :root[data-theme="light"] {
        --ui-line: rgba(15, 23, 42, 0.10);
        --ui-surface: rgba(255, 255, 255, 0.92);
        --ui-surface-2: rgba(15, 23, 42, 0.03);
        --ui-muted: #64748b;
        --ui-strong: #0f172a;
      }

      /* Page backdrop: deep navy with a faint technical grid. */
      body {
        background:
          radial-gradient(1200px 600px at 15% -10%, rgba(16, 185, 129, 0.08), transparent 60%),
          radial-gradient(1000px 700px at 110% 110%, rgba(59, 130, 246, 0.10), transparent 60%),
          linear-gradient(rgba(148, 163, 184, 0.035) 1px, transparent 1px) 0 0 / 32px 32px,
          linear-gradient(90deg, rgba(148, 163, 184, 0.035) 1px, transparent 1px) 0 0 / 32px 32px,
          var(--bg-color);
      }
      :root[data-theme="light"] body { background: var(--bg-color); }
      .scanline-overlay { opacity: 0.35; }
      /* No sweeping green beam across the feed / AI globe. */
      .hud-scan { display: none !important; }

      /* --- Auto Mic switch in the header ------------------------------------ */
      #autoMicToggle { display: inline-flex !important; align-items: center; gap: 7px; color: #94a3b8 !important;
        letter-spacing: .5px !important; text-transform: none; font-size: 11px !important; }
      #autoMicToggle .am-label { font-weight: 700; }
      #autoMicToggle .am-switch { position: relative; width: 30px; height: 16px; border-radius: 999px;
        background: rgba(148, 163, 184, 0.3); transition: background .2s; flex: none; }
      #autoMicToggle .am-switch i { position: absolute; top: 2px; left: 2px; width: 12px; height: 12px; border-radius: 50%;
        background: #e2e8f0; transition: transform .2s; }
      #autoMicToggle .am-switch.on { background: #10b981; box-shadow: 0 0 8px rgba(16, 185, 129, 0.6); }
      #autoMicToggle .am-switch.on i { transform: translateX(14px); }
      #autoMicToggle .am-state { min-width: 22px; font-weight: 800; font-size: 10px; }
      #autoMicToggle.am-on { color: #a7f3d0 !important; }
      #autoMicToggle.am-on .am-state { color: #34d399; }

      /* Hover explanations for the header icons (floating, not clipped). */
      .hdr-tip {
        position: fixed; z-index: 2000; max-width: 280px;
        padding: 9px 12px; border-radius: 9px;
        background: #0f172a; border: 1px solid rgba(125, 211, 252, 0.35);
        box-shadow: 0 12px 30px rgba(0, 0, 0, 0.5);
        color: #e2e8f0; font-size: 11.5px; line-height: 1.5; letter-spacing: .2px; text-transform: none;
        pointer-events: none; opacity: 0; transform: translateY(-4px);
        transition: opacity .15s, transform .15s;
      }
      .hdr-tip.show { opacity: 1; transform: none; }
      .hdr-tip::before { content: ""; position: absolute; top: -5px; left: var(--arrow, 50%); width: 8px; height: 8px;
        background: #0f172a; border-left: 1px solid rgba(125, 211, 252, 0.35); border-top: 1px solid rgba(125, 211, 252, 0.35);
        transform: translateX(-50%) rotate(45deg); }

      /* --- Floating tool windows (Notebook, Calculator) --------------------- */
      .tool-win {
        position: fixed; z-index: 1060;
        display: flex; flex-direction: column;
        border-radius: 14px;
        border: 1px solid rgba(125, 211, 252, 0.28);
        background: linear-gradient(180deg, rgba(34, 211, 238, 0.05), transparent 30%), rgba(10, 16, 32, 0.94);
        backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
        box-shadow: 0 24px 60px rgba(0, 0, 0, 0.55);
        color: #cbd5e1;
        animation: pcardIn .3s cubic-bezier(.2, .9, .3, 1.1);
      }
      .tool-win[hidden] { display: none; }
      .tw-head {
        display: flex; align-items: center; gap: 10px;
        padding: 10px 12px 10px 14px;
        border-bottom: 1px solid rgba(148, 163, 184, 0.14);
        cursor: move; user-select: none;
      }
      .tw-title { font-size: 12px; font-weight: 700; letter-spacing: 1.5px; color: #f1f5f9; }
      .tw-status { flex: 1; text-align: right; font-size: 10px; letter-spacing: .5px; color: #64748b; }
      .tw-status.ok { color: #34d399; }
      .tw-status.err { color: #f87171; }
      .tw-x { margin-left: auto; background: none; border: 0; color: #94a3b8; font-size: 18px; line-height: 1; cursor: pointer; padding: 0 4px; }
      .tw-status + .tw-x { margin-left: 0; }
      .tw-x:hover { color: #fff; }

      .note-win { width: min(720px, calc(100vw - 32px)); height: min(480px, calc(100vh - 120px)); top: 90px; left: calc(50% - min(360px, 50vw - 16px)); }
      .note-body { flex: 1; min-height: 0; display: grid; grid-template-columns: 200px 1fr; }
      .note-side { border-right: 1px solid rgba(148, 163, 184, 0.12); display: flex; flex-direction: column; min-height: 0; padding: 10px; gap: 8px; }
      .note-new {
        height: 34px; border-radius: 8px; border: 0; cursor: pointer;
        background: linear-gradient(135deg, #22d3ee, #0ea5e9); color: #04121a;
        font: inherit; font-size: 11px; font-weight: 700; letter-spacing: 1px;
      }
      .note-list { list-style: none; margin: 0; padding: 0; overflow-y: auto; display: flex; flex-direction: column; gap: 4px; scrollbar-width: thin; }
      .note-list li button {
        width: 100%; text-align: left; padding: 8px 10px; border-radius: 7px; cursor: pointer;
        border: 1px solid transparent; background: transparent; color: #cbd5e1; font: inherit;
      }
      .note-list li button:hover { background: rgba(255, 255, 255, 0.04); }
      .note-list li button.active { border-color: rgba(34, 211, 238, 0.45); background: rgba(34, 211, 238, 0.08); }
      .note-list .nl-name { display: block; font-size: 12px; font-weight: 700; color: #f1f5f9; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .note-list .nl-date { display: block; margin-top: 2px; font-size: 9.5px; color: #64748b; }
      .note-list .nl-empty { font-size: 11px; color: #64748b; padding: 6px 2px; }
      .note-main { display: flex; flex-direction: column; min-width: 0; min-height: 0; padding: 10px 12px 8px; gap: 8px; }
      .note-top { display: flex; gap: 8px; }
      .note-name {
        flex: 1; height: 38px !important; padding: 0 12px !important;
        font-size: 14px !important; font-weight: 700; color: #f8fafc !important;
      }
      .note-del {
        width: 38px; height: 38px; border-radius: 9px; cursor: pointer; font-size: 14px;
        display: grid; place-items: center;
        border: 1px solid rgba(148, 163, 184, 0.22); background: rgba(255, 255, 255, 0.03);
      }
      .note-del:hover { border-color: #f87171; background: rgba(248, 113, 113, 0.1); }
      .note-main .note-name { flex: none; }
      .note-label { font-size: 9.5px; font-weight: 700; letter-spacing: 1.5px; text-transform: uppercase; color: #64748b; margin-bottom: -4px; }
      .note-tools { display: flex; gap: 8px; }
      .note-tools button { display: inline-flex; align-items: center; justify-content: center; gap: 7px; width: auto !important; padding: 0 14px; font: inherit; font-size: 12px; font-weight: 700; }
      .note-tools .note-mic { flex: 1; color: #e2e8f0; }
      .note-tools .note-del { color: #fca5a5; }
      .note-guide {
        padding: 12px 14px; border-radius: 10px;
        border: 1px dashed rgba(34, 211, 238, 0.45); background: rgba(34, 211, 238, 0.05);
        font-size: 11.5px; line-height: 1.6; color: #cbd5e1;
      }
      .note-guide[hidden] { display: none; }
      .ng-title { font-size: 12.5px; font-weight: 700; color: #f1f5f9; margin-bottom: 4px; }
      .ng-steps { margin: 0 0 6px 18px; padding: 0; }
      .ng-steps b { color: #7dd3fc; }
      .ng-steps em { font-style: normal; color: #fff; background: rgba(255, 255, 255, 0.08); padding: 0 5px; border-radius: 4px; }
      .ng-say { font-size: 10.5px; color: #94a3b8; }
      .ng-say q { color: #a7f3d0; }
      .ng-start {
        margin-top: 10px; height: 36px; padding: 0 16px; border-radius: 9px; border: 0; cursor: pointer;
        display: inline-flex; align-items: center; gap: 8px;
        background: linear-gradient(135deg, #22d3ee, #0ea5e9); color: #04121a; font: inherit; font-size: 12px; font-weight: 700;
      }
      .ng-start:hover { filter: brightness(1.08); }
      .tw-undo {
        margin-left: 6px; padding: 1px 8px; border-radius: 5px; cursor: pointer;
        border: 1px solid #22d3ee; background: rgba(34, 211, 238, 0.12); color: #22d3ee;
        font: inherit; font-size: 10px; font-weight: 700;
      }
      .tw-undo:hover { background: #22d3ee; color: #04121a; }
      .note-send { display: inline-flex; align-items: center; gap: 6px; }
      .note-mic {
        width: 38px; height: 38px; border-radius: 9px; cursor: pointer; font-size: 16px;
        display: grid; place-items: center; color: #cbd5e1;
        border: 1px solid rgba(148, 163, 184, 0.22); background: rgba(255, 255, 255, 0.03);
      }
      .note-mic:hover { border-color: #22d3ee; }
      .note-mic.on {
        color: #fca5a5; border-color: #ef4444; background: rgba(239, 68, 68, 0.15);
        box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.5); animation: noteMicPulse 1.4s infinite;
      }
      @keyframes noteMicPulse { 70% { box-shadow: 0 0 0 9px rgba(239, 68, 68, 0); } 100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0); } }
      .note-interim { color: #7dd3fc; font-style: italic; }
      .note-send {
        height: 38px; padding: 0 14px; border-radius: 9px; cursor: pointer; border: 0;
        background: linear-gradient(135deg, #34d399, #10b981); color: #04121a;
        font: inherit; font-size: 12px; font-weight: 700; letter-spacing: .5px; white-space: nowrap;
      }
      .note-send:hover { filter: brightness(1.08); }
      .note-send:disabled { opacity: .5; cursor: progress; }
      .note-text {
        flex: 1; min-height: 0; resize: none;
        padding: 12px 14px; border-radius: 9px;
        border: 1px solid rgba(148, 163, 184, 0.18); background: rgba(0, 0, 0, 0.28);
        color: #e2e8f0; font-family: inherit; font-size: 13px; line-height: 1.7; outline: none;
      }
      .note-text:focus { border-color: #22d3ee; box-shadow: 0 0 0 3px rgba(34, 211, 238, 0.12); }
      .note-foot { font-size: 9.5px; letter-spacing: .5px; color: #64748b; display: flex; justify-content: space-between; }
      .note-sched {
        display: flex; align-items: center; gap: 8px;
        padding: 7px 10px; border-radius: 8px;
        border: 1px solid rgba(52, 211, 153, 0.35); background: rgba(52, 211, 153, 0.07);
        font-size: 10.5px; color: #a7f3d0;
      }
      .note-sched[hidden] { display: none; }
      .note-sched span { flex: 1; }
      .note-sched button {
        border: 1px solid rgba(148, 163, 184, 0.3); background: transparent; color: #94a3b8;
        border-radius: 6px; padding: 3px 8px; font: inherit; font-size: 10px; cursor: pointer;
      }
      .note-sched button:hover { color: #f87171; border-color: #f87171; }

      .phone-win { width: min(560px, calc(100vw - 32px)); top: 90px; left: calc(50% - min(280px, 50vw - 16px)); max-height: calc(100vh - 110px); }
      .ph-body { padding: 12px 16px 16px; overflow-y: auto; font-size: 12px; line-height: 1.6; }
      .ph-conn { display: flex; align-items: center; gap: 8px; padding: 9px 12px; border-radius: 9px;
        border: 1px solid rgba(148, 163, 184, 0.2); background: rgba(255, 255, 255, 0.03); font-weight: 700; color: #94a3b8; }
      .ph-conn i { width: 9px; height: 9px; border-radius: 50%; background: #64748b; flex: none; }
      .ph-conn.on { color: #a7f3d0; border-color: rgba(52, 211, 153, 0.45); background: rgba(52, 211, 153, 0.07); }
      .ph-conn.on i { background: #34d399; box-shadow: 0 0 8px #34d399; animation: blink 1.6s infinite; }
      .ph-intro { margin: 10px 0; color: #cbd5e1; }
      .ph-tabs { display: flex; gap: 6px; margin-bottom: 10px; }
      .ph-tabs button { flex: 1; height: 34px; border-radius: 8px; cursor: pointer; font: inherit; font-size: 11.5px; font-weight: 700;
        border: 1px solid rgba(148, 163, 184, 0.22); background: transparent; color: #94a3b8; }
      .ph-tabs button.on { background: rgba(34, 211, 238, 0.12); border-color: #22d3ee; color: #e0f2fe; }
      .ph-pane[hidden] { display: none; }
      .ph-steps { margin: 0 0 10px 18px; padding: 0; color: #cbd5e1; }
      .ph-steps li { margin-bottom: 6px; }
      .ph-steps b { color: #f1f5f9; }
      .ph-steps code, .ph-link code { padding: 1px 6px; border-radius: 4px; background: rgba(0, 0, 0, 0.35); color: #7dd3fc; }
      .ph-steps pre { margin: 6px 0; padding: 8px 10px; border-radius: 7px; background: rgba(0, 0, 0, 0.4); color: #a7f3d0; font-size: 12px; }
      .ph-steps a { color: #7dd3fc; }
      .ph-steps li.warn { color: #fde68a; }
      .ph-qr-row { display: flex; gap: 14px; align-items: center; }
      .ph-qr { width: 156px; height: 156px; flex: none; border-radius: 10px; background: #fff; padding: 8px; display: grid; place-items: center; color: #0f172a; font-size: 10px; text-align: center; }
      .ph-qr img, .ph-qr canvas { width: 100%; height: 100%; image-rendering: pixelated; }
      .ph-link { display: flex; flex-direction: column; gap: 8px; min-width: 0; }
      .ph-link code { font-size: 13px; word-break: break-all; }
      .ph-link button { align-self: flex-start; height: 30px; padding: 0 12px; border-radius: 7px; cursor: pointer; border: 0;
        background: linear-gradient(135deg, #22d3ee, #0ea5e9); color: #04121a; font: inherit; font-size: 11px; font-weight: 700; }
      .ph-link small { color: #94a3b8; font-size: 10.5px; }
      .ph-last { margin-top: 10px; padding: 8px 10px; border-radius: 8px; background: rgba(34, 211, 238, 0.06);
        border: 1px solid rgba(34, 211, 238, 0.25); color: #e0f2fe; }
      /* --- FM Radio window ---------------------------------------------------- */
      .radio-win {
        width: min(460px, calc(100vw - 32px)); top: 84px; right: 40px; max-height: calc(100vh - 100px);
        border-color: rgba(244, 114, 182, 0.4);
        background: linear-gradient(180deg, rgba(244, 114, 182, 0.08), transparent 35%), rgba(10, 16, 32, 0.96);
      }
      .radio-win .tw-title { color: #fbcfe8; }
      .rd-now { display: flex; align-items: center; gap: 12px; margin: 12px 14px 8px; padding: 12px;
        border-radius: 12px; border: 1px solid rgba(244, 114, 182, 0.3); background: rgba(244, 114, 182, 0.06); }
      .rd-logo { width: 54px; height: 54px; flex: none; border-radius: 12px; overflow: hidden; display: grid; place-items: center;
        font-size: 26px; background: linear-gradient(135deg, #f472b6, #8b5cf6); }
      .rd-logo img { width: 100%; height: 100%; object-fit: cover; background: #fff; }
      .rd-info { flex: 1; min-width: 0; display: flex; flex-direction: column; line-height: 1.35; }
      .rd-info small { font-size: 9px; font-weight: 700; letter-spacing: 2px; color: #f472b6; }
      .rd-info b { font-size: 15px; color: #f8fafc; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .rd-info span { font-size: 11px; color: #94a3b8; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .rd-eq { display: flex; align-items: flex-end; gap: 3px; height: 26px; opacity: .25; }
      .rd-eq i { width: 4px; height: 30%; border-radius: 2px; background: #f472b6; }
      .radio-win.live .rd-eq { opacity: 1; }
      .radio-win.live .rd-eq i { animation: rdEq 0.9s ease-in-out infinite; }
      .rd-eq i:nth-child(2) { animation-delay: -.3s !important; } .rd-eq i:nth-child(3) { animation-delay: -.6s !important; }
      .rd-eq i:nth-child(4) { animation-delay: -.15s !important; } .rd-eq i:nth-child(5) { animation-delay: -.45s !important; }
      @keyframes rdEq { 0%, 100% { height: 25%; } 50% { height: 100%; } }
      .rd-play { width: 46px; height: 46px; flex: none; border-radius: 50%; border: 0; cursor: pointer; font-size: 17px;
        background: linear-gradient(135deg, #f472b6, #db2777); color: #fff; box-shadow: 0 6px 18px rgba(219, 39, 119, 0.4); }
      .rd-play:hover { filter: brightness(1.1); }
      .rd-vol { display: flex; align-items: center; gap: 10px; margin: 0 16px 10px; font-size: 11px; color: #94a3b8; }
      .rd-vol input { flex: 1; height: auto !important; padding: 0 !important; accent-color: #f472b6; border: 0 !important; background: none !important; }
      .rd-search { display: flex; gap: 8px; margin: 0 14px 8px; }
      .rd-search input { flex: 1; height: 38px !important; font-size: 12px !important; }
      .rd-search button { height: 38px; padding: 0 14px; border-radius: 9px; border: 0; cursor: pointer;
        background: linear-gradient(135deg, #f472b6, #db2777); color: #fff; font: inherit; font-size: 11px; font-weight: 700; }
      .rd-quick { display: flex; flex-wrap: wrap; gap: 6px; margin: 0 14px 10px; }
      .rd-quick button { padding: 4px 10px; border-radius: 999px; cursor: pointer; font: inherit; font-size: 10.5px;
        border: 1px solid rgba(244, 114, 182, 0.35); background: transparent; color: #fbcfe8; }
      .rd-quick button:hover, .rd-quick button.on { background: rgba(244, 114, 182, 0.18); }
      .rd-list { list-style: none; margin: 0; padding: 0 14px 14px; overflow-y: auto; display: flex; flex-direction: column; gap: 6px;
        max-height: 330px; scrollbar-width: thin; }
      .rd-empty { font-size: 11.5px; color: #94a3b8; padding: 8px 2px; }
      .rd-item { width: 100%; display: flex; align-items: center; gap: 10px; padding: 7px 9px; border-radius: 9px; cursor: pointer;
        text-align: left; font: inherit; color: #e2e8f0; border: 1px solid rgba(148, 163, 184, 0.14); background: rgba(255, 255, 255, 0.02); }
      .rd-item:hover { border-color: rgba(244, 114, 182, 0.5); background: rgba(244, 114, 182, 0.05); }
      .rd-item.on { border-color: #f472b6; background: rgba(244, 114, 182, 0.12); }
      .rd-fav { width: 34px; height: 34px; flex: none; border-radius: 8px; overflow: hidden; display: grid; place-items: center;
        font-size: 16px; background: rgba(244, 114, 182, 0.15); }
      .rd-fav img { width: 100%; height: 100%; object-fit: cover; background: #fff; }
      .rd-item b { display: block; font-size: 12.5px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .rd-item span.rd-sub { display: block; font-size: 10px; color: #94a3b8; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .rd-item .rd-txt { flex: 1; min-width: 0; }

      /* --- Skills window ------------------------------------------------------- */
      .skills-btn { display: inline-flex; align-items: center; gap: 5px; padding: 5px 11px !important; border-radius: 999px !important;
        font-size: 11px !important; font-weight: 700; letter-spacing: 1px; cursor: pointer;
        color: #67e8f9 !important; background: rgba(34, 211, 238, 0.08) !important; border: 1px solid rgba(34, 211, 238, 0.35) !important; }
      .skills-btn:hover { background: rgba(34, 211, 238, 0.18) !important; }
      .skills-win { width: min(1040px, calc(100vw - 32px)); top: 70px; left: calc(50% - min(520px, 50vw - 16px));
        max-height: calc(100vh - 86px); display: flex; flex-direction: column;
        border-color: rgba(34, 211, 238, 0.35);
        background: radial-gradient(120% 60% at 100% 0%, rgba(34, 211, 238, 0.08), transparent 55%), rgba(8, 13, 26, 0.97); }
      .skills-win[hidden] { display: none; }
      .skills-win .tw-title { display: inline-flex; align-items: center; gap: 10px; }
      .sk-bolt { width: 30px; height: 30px; display: grid; place-items: center; border-radius: 9px; font-size: 16px;
        background: linear-gradient(135deg, rgba(34, 211, 238, 0.25), rgba(99, 102, 241, 0.25)); border: 1px solid rgba(34, 211, 238, 0.4); }
      .sk-title-txt { display: flex; flex-direction: column; line-height: 1.2; }
      .sk-title-txt b { font-size: 13px; letter-spacing: 1.5px; color: #e0f2fe; }
      .sk-title-txt small { font-size: 10.5px; color: #7dd3fc; letter-spacing: .3px; }
      .sk-body { display: flex; flex-direction: column; gap: 12px; padding: 14px 16px 12px; min-height: 0; flex: 1; }
      .sk-tools { display: flex; flex-direction: column; gap: 10px; }
      .sk-search { width: 100%; height: 40px !important; padding: 0 14px !important; border-radius: 10px !important; font-size: 13px !important;
        color: #f1f5f9 !important; background: rgba(255, 255, 255, 0.03) !important; border: 1px solid rgba(34, 211, 238, 0.25) !important; }
      .sk-search:focus { outline: none; border-color: #22d3ee !important; box-shadow: 0 0 0 3px rgba(34, 211, 238, 0.15); }
      .sk-cats { display: flex; gap: 6px; flex-wrap: wrap; }
      .sk-cat { height: 30px; padding: 0 11px; border-radius: 999px; cursor: pointer; font: inherit; font-size: 11.5px; white-space: nowrap;
        color: #94a3b8; background: rgba(255, 255, 255, 0.03); border: 1px solid rgba(148, 163, 184, 0.18); }
      .sk-cat:hover { color: #e2e8f0; border-color: rgba(34, 211, 238, 0.4); }
      .sk-cat.on { color: #082f49; background: #67e8f9; border-color: #67e8f9; font-weight: 700; }
      .sk-cat i { font-style: normal; opacity: .7; margin-left: 4px; font-size: 10px; }
      .sk-grid { overflow-y: auto; min-height: 0; flex: 1; display: grid; grid-template-columns: repeat(auto-fill, minmax(300px, 1fr));
        gap: 10px; align-content: start; padding-right: 4px; scrollbar-width: thin; scrollbar-color: rgba(34, 211, 238, 0.3) transparent; }
      .sk-grid::-webkit-scrollbar { width: 6px; } .sk-grid::-webkit-scrollbar-button { display: none; height: 0; }
      .sk-grid::-webkit-scrollbar-thumb { background: rgba(34, 211, 238, 0.3); border-radius: 99px; }
      .sk-sec { grid-column: 1 / -1; display: flex; align-items: center; gap: 8px; margin: 6px 0 -2px;
        font-size: 11px; font-weight: 700; letter-spacing: 1.6px; color: #7dd3fc; text-transform: uppercase; }
      .sk-sec::after { content: ""; flex: 1; height: 1px; background: linear-gradient(90deg, rgba(34, 211, 238, 0.35), transparent); }
      .sk-sec span { font-size: 15px; letter-spacing: 0; }
      .sk-card { padding: 12px 13px; border-radius: 12px; background: rgba(255, 255, 255, 0.025);
        border: 1px solid rgba(148, 163, 184, 0.14); display: flex; flex-direction: column; gap: 8px; transition: border-color .15s, background .15s; }
      .sk-card:hover { border-color: rgba(34, 211, 238, 0.35); background: rgba(34, 211, 238, 0.04); }
      .sk-card h5 { margin: 0; font-size: 13.5px; color: #f1f5f9; letter-spacing: .2px; }
      .sk-card p { margin: 0; font-size: 11.5px; line-height: 1.5; color: #94a3b8; }
      .sk-ex { display: flex; flex-wrap: wrap; gap: 6px; }
      .sk-ex button { display: inline-flex; align-items: center; gap: 6px; max-width: 100%; padding: 5px 10px; border-radius: 8px; cursor: pointer;
        font: 11.5px/1.35 "JetBrains Mono", ui-monospace, monospace; text-align: left; color: #cffafe;
        background: rgba(34, 211, 238, 0.07); border: 1px solid rgba(34, 211, 238, 0.22); }
      .sk-ex button:hover { background: rgba(34, 211, 238, 0.18); border-color: #22d3ee; }
      .sk-ex button.chk { color: #fde68a; background: rgba(251, 191, 36, 0.06); border-color: rgba(251, 191, 36, 0.25); }
      .sk-ex button.chk:hover { background: rgba(251, 191, 36, 0.16); border-color: #fbbf24; }
      .sk-ex button.edt { color: #ddd6fe; background: rgba(167, 139, 250, 0.07); border-color: rgba(167, 139, 250, 0.28); }
      .sk-ex button.edt:hover { background: rgba(167, 139, 250, 0.18); border-color: #a78bfa; }
      .sk-ex button i { font-style: normal; font-size: 10px; opacity: .8; flex: none; }
      .sk-ex button span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
      .sk-ex em { font-size: 11px; color: #64748b; font-style: normal; }
      .sk-empty { grid-column: 1 / -1; text-align: center; padding: 30px 10px; color: #64748b; font-size: 12.5px; }
      .sk-foot { display: flex; flex-wrap: wrap; gap: 6px 16px; font-size: 10.5px; color: #64748b; padding-top: 8px; border-top: 1px solid rgba(148, 163, 184, 0.12); }
      .sk-k { display: inline-grid; place-items: center; width: 16px; height: 16px; border-radius: 4px; font-style: normal; font-size: 9px; margin-right: 3px; }
      .sk-k.run { color: #67e8f9; border: 1px solid rgba(34, 211, 238, 0.5); }
      .sk-k.chk { color: #fde68a; border: 1px solid rgba(251, 191, 36, 0.5); }
      .sk-k.edt { color: #ddd6fe; border: 1px solid rgba(167, 139, 250, 0.5); }
      .sk-tip { margin-left: auto; color: #7dd3fc; }
      .sk-flash { animation: skFlash 1.2s ease-out; }
      @keyframes skFlash { 0% { box-shadow: 0 0 0 3px rgba(34, 211, 238, 0.7); } 100% { box-shadow: 0 0 0 0 rgba(34, 211, 238, 0); } }
      @media (max-width: 700px) { .sk-grid { grid-template-columns: 1fr; } .sk-tip { margin-left: 0; } }

      /* --- Quran window: audio player (mp3quran.net) + 114 surahs --------------- */
      .quran-win {
        width: min(960px, calc(100vw - 32px)); top: 76px; left: calc(50% - min(480px, 50vw - 16px));
        max-height: calc(100vh - 92px);
        border-color: rgba(212, 175, 55, 0.45);
        background:
          radial-gradient(120% 60% at 0% 0%, rgba(212, 175, 55, 0.10), transparent 60%),
          linear-gradient(180deg, rgba(9, 14, 28, 0.98), rgba(6, 10, 22, 0.98));
        box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6), 0 0 0 1px rgba(212, 175, 55, 0.08) inset;
      }
      .quran-win .tw-head { border-bottom: 1px solid rgba(212, 175, 55, 0.18); }
      .quran-win .tw-status { font-size: 10.5px; letter-spacing: .6px; }
      .quran-win .tw-status.ok { flex: 0 0 auto; margin-left: auto; margin-right: 6px; display: inline-flex; align-items: center; gap: 7px; padding: 4px 10px; border-radius: 999px;
        color: #f3e3b3; background: rgba(212, 175, 55, 0.1); border: 1px solid rgba(212, 175, 55, 0.35); }
      .quran-win .tw-status.ok::before { content: ""; width: 7px; height: 7px; border-radius: 50%; background: #34d399;
        box-shadow: 0 0 0 0 rgba(52, 211, 153, 0.6); animation: qrDot 1.6s infinite; }
      @keyframes qrDot { 70% { box-shadow: 0 0 0 7px rgba(52, 211, 153, 0); } 100% { box-shadow: 0 0 0 0 rgba(52, 211, 153, 0); } }
      .quran-win .tw-title { color: #f3e3b3; display: inline-flex; align-items: center; gap: 12px; }
      .quran-win .tw-title .qr-bsm { font-size: 22px; }
      .qr-bsm { font-family: "Amiri", "Traditional Arabic", "Arabic Typesetting", "Segoe UI Historic", serif;
        font-size: 34px; line-height: 1; color: #d4af37; text-shadow: 0 0 14px rgba(212, 175, 55, 0.4); letter-spacing: 0; }
      .qr-title-txt { display: flex; flex-direction: column; line-height: 1.15; }
      .qr-title-txt b { font-size: 13px; letter-spacing: 1.5px; color: #f8ecc9; font-weight: 700; }
      .qr-title-txt small { font-family: "Amiri", "Traditional Arabic", serif; font-size: 13px; color: #b9a26a; letter-spacing: 0; }
      .tw-btn { width: 28px; height: 26px; border-radius: 7px; cursor: pointer; font-size: 13px; line-height: 1;
        border: 1px solid rgba(212, 175, 55, 0.3); background: rgba(212, 175, 55, 0.06); color: #f3e3b3; }
      .tw-btn:hover { background: #d4af37; color: #1c1405; }
      .tw-status + .tw-btn { margin-left: 0; }

      .qr-body { display: grid; grid-template-columns: minmax(0, 1fr) 330px; gap: 16px; padding: 16px; min-height: 0; overflow: hidden; }
      .qr-stage { display: flex; flex-direction: column; gap: 12px; min-width: 0; }
      .qr-stage:fullscreen { justify-content: center; padding: 6vh 8vw; background: #060a16; }
      .qr-stage:fullscreen .qr-hero { flex: 1; }
      .qr-stage:fullscreen .qr-arabic { font-size: clamp(64px, 11vw, 150px); }

      .qr-hero {
        position: relative; overflow: hidden; border-radius: 16px; min-height: 290px;
        display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 6px; padding: 26px 20px 22px;
        text-align: center; border: 1px solid rgba(212, 175, 55, 0.28);
        flex: 1;
        background:
          radial-gradient(55% 65% at 50% 42%, rgba(212, 175, 55, 0.15), transparent 70%),
          linear-gradient(180deg, #0e1528, #080d1b);
      }
      .qr-hero::before, .qr-hero::after { content: ""; position: absolute; left: 18px; right: 18px; height: 1px;
        background: linear-gradient(90deg, transparent, rgba(212, 175, 55, 0.55), transparent); }
      .qr-hero::before { top: 12px; } .qr-hero::after { bottom: 12px; }
      .qr-medal { position: relative; width: 64px; height: 64px; display: grid; place-items: center; margin-bottom: 6px; }
      .qr-medal svg { position: absolute; inset: 0; width: 100%; height: 100%; overflow: visible; }
      .qr-medal polygon { fill: rgba(212, 175, 55, 0.14); stroke: #d4af37; stroke-width: 2.2; stroke-linejoin: round; }
      .qr-medal circle { fill: #0b1222; stroke: rgba(212, 175, 55, 0.7); stroke-width: 1.4; }
      .qr-medal span { position: relative; font: 700 16px "JetBrains Mono", monospace; color: #f3e3b3; }
      .qr-hero.playing .qr-medal svg { filter: drop-shadow(0 0 10px rgba(212, 175, 55, 0.55)); animation: qrGlow 3s ease-in-out infinite; }
      @keyframes qrGlow { 50% { filter: drop-shadow(0 0 3px rgba(212, 175, 55, 0.25)); } }
      .qr-watermark { position: absolute; width: 360px; height: 360px; left: 50%; top: 50%; transform: translate(-50%, -50%);
        pointer-events: none; opacity: .07; }
      .qr-watermark polygon, .qr-watermark circle { fill: none; stroke: #d4af37; stroke-width: .6; }
      .qr-hero > :not(.qr-watermark) { position: relative; }
      .qr-emblem { position: relative; width: 30px; height: 30px; flex: none; display: grid; place-items: center; }
      .qr-emblem svg { position: absolute; inset: 0; width: 100%; height: 100%; }
      .qr-emblem polygon { fill: rgba(212, 175, 55, 0.16); stroke: #d4af37; stroke-width: 3.5; stroke-linejoin: round; }
      .qr-emblem circle { fill: #0b1222; stroke: #d4af37; stroke-width: 2.5; }
      .qr-emblem i { position: relative; font-style: normal; font-size: 12px; line-height: 1; color: #f3e3b3; }
      .qr-arabic { font-family: "Amiri", "Traditional Arabic", "Arabic Typesetting", serif; direction: rtl;
        font-size: clamp(44px, 6.4vw, 76px); line-height: 1.35; color: #f3e3b3;
        text-shadow: 0 0 26px rgba(212, 175, 55, 0.35), 0 2px 0 rgba(0, 0, 0, 0.4); }
      .qr-arabic.long { font-size: clamp(26px, 3.6vw, 40px); }
      .qr-name { font-size: 18px; font-weight: 700; color: #f8fafc; letter-spacing: .3px; }
      .qr-meta { font-size: 11.5px; color: #9aa6bd; letter-spacing: .4px; }
      .qr-meta a { color: #d4af37; text-decoration: none; margin-left: 6px; }
      .qr-meta a:hover { text-decoration: underline; }
      .qr-eq { display: flex; align-items: flex-end; gap: 3px; height: 18px; margin-top: 8px; opacity: 0; transition: opacity .3s; }
      .qr-eq i { width: 3px; height: 4px; border-radius: 2px; background: #d4af37; }
      .qr-hero.playing .qr-eq { opacity: 1; }
      .qr-hero.playing .qr-eq i { animation: qrEq 1.1s ease-in-out infinite; }
      .qr-eq i:nth-child(2) { animation-delay: -.9s !important; } .qr-eq i:nth-child(3) { animation-delay: -.3s !important; }
      .qr-eq i:nth-child(4) { animation-delay: -.6s !important; } .qr-eq i:nth-child(5) { animation-delay: -.15s !important; }
      .qr-eq i:nth-child(6) { animation-delay: -.75s !important; } .qr-eq i:nth-child(7) { animation-delay: -.45s !important; }
      @keyframes qrEq { 0%, 100% { height: 4px; } 50% { height: 18px; } }
      .qr-msg { margin-top: 8px; padding: 7px 12px; border-radius: 8px; font-size: 12px; color: #fecaca;
        background: rgba(239, 68, 68, 0.12); border: 1px solid rgba(239, 68, 68, 0.35); }
      .qr-msg button { margin-left: 8px; border: 0; background: none; color: #fde68a; font-weight: 700; cursor: pointer; text-decoration: underline; }
      .qr-resume { margin-top: 10px; padding: 7px 14px; border-radius: 999px; cursor: pointer; font: inherit; font-size: 12px;
        border: 1px solid rgba(212, 175, 55, 0.45); background: rgba(212, 175, 55, 0.08); color: #f3e3b3; }
      .qr-resume:hover { background: #d4af37; color: #1c1405; }
      .qr-resume[hidden], .qr-msg[hidden] { display: none; }

      .qr-seek { display: grid; grid-template-columns: 44px 1fr 44px; align-items: center; gap: 10px;
        font: 600 11px "JetBrains Mono", monospace; color: #9aa6bd; }
      .qr-seek span:last-child { text-align: right; }
      .qr-range { -webkit-appearance: none; appearance: none; width: 100% !important; height: 5px !important; padding: 0 !important;
        border-radius: 99px; border: 0 !important; cursor: pointer; margin: 0;
        background: linear-gradient(90deg, #d4af37 var(--p, 0%), rgba(148, 163, 184, 0.22) var(--p, 0%)) !important; }
      .qr-range::-webkit-slider-thumb { -webkit-appearance: none; width: 14px; height: 14px; border-radius: 50%;
        background: #f3e3b3; border: 2px solid #d4af37; box-shadow: 0 0 10px rgba(212, 175, 55, 0.6); }
      .qr-range::-moz-range-thumb { width: 12px; height: 12px; border-radius: 50%; background: #f3e3b3; border: 2px solid #d4af37; }

      .qr-bar { display: grid; grid-template-columns: 1fr auto 1fr; align-items: center; gap: 12px; }
      .qr-reciter { justify-self: start; max-width: 100%; min-width: 0; height: 36px !important; padding: 0 30px 0 10px !important;
        border-radius: 9px !important; font-size: 12px !important; color: #f3e3b3 !important; cursor: pointer;
        border: 1px solid rgba(212, 175, 55, 0.3) !important; background-color: rgba(212, 175, 55, 0.06) !important; }
      .qr-reciter option { background: #0d1426; color: #e2e8f0; }
      .qr-ctrls { display: flex; align-items: center; gap: 10px; }
      .qr-ctrls button, .qr-tog { display: grid; place-items: center; cursor: pointer; border-radius: 50%; padding: 0;
        border: 1px solid rgba(212, 175, 55, 0.35); background: rgba(212, 175, 55, 0.06); color: #f3e3b3; transition: transform .12s, background .15s; }
      .qr-ctrls button { width: 40px; height: 40px; }
      .qr-ctrls button svg, .qr-tog svg { width: 17px; height: 17px; fill: currentColor; }
      .qr-ctrls .qr-play { width: 56px; height: 56px; border: 0; color: #1c1405;
        background: linear-gradient(180deg, #f1d47a, #c9a02c); box-shadow: 0 8px 24px rgba(212, 175, 55, 0.35); }
      .qr-ctrls .qr-play svg { width: 22px; height: 22px; }
      .qr-ctrls button:hover, .qr-tog:hover { transform: scale(1.06); }
      .qr-ctrls button:not(.qr-play):hover, .qr-tog:hover { background: rgba(212, 175, 55, 0.2); }
      .qr-ctrls button:disabled { opacity: .4; cursor: default; transform: none; }
      .qr-right { justify-self: end; display: flex; align-items: center; gap: 8px; }
      .qr-tog { width: 32px; height: 32px; opacity: .55; }
      .qr-vol-wrap { display: inline-flex; align-items: center; gap: 6px; color: #b9a26a; }
      .qr-vol-wrap svg { width: 16px; height: 16px; fill: currentColor; flex: none; }
      .qr-tog svg { width: 15px; height: 15px; }
      .qr-tog[aria-pressed="true"] { opacity: 1; background: rgba(212, 175, 55, 0.22); border-color: #d4af37; }
      .qr-vol { width: 78px !important; }

      .qr-side { display: flex; flex-direction: column; gap: 10px; min-height: 0; }
      .qr-search { width: 100%; height: 38px !important; padding: 0 12px !important; border-radius: 10px !important; font-size: 13px !important;
        border: 1px solid rgba(212, 175, 55, 0.25) !important; background: rgba(255, 255, 255, 0.03) !important; color: #f1f5f9 !important; }
      .qr-search:focus { outline: none; border-color: #d4af37 !important; box-shadow: 0 0 0 3px rgba(212, 175, 55, 0.15); }
      .qr-tabs { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; padding: 3px; border-radius: 10px; background: rgba(255, 255, 255, 0.04); }
      .qr-tabs button { height: 30px; border: 0; border-radius: 8px; cursor: pointer; font: inherit; font-size: 12px; font-weight: 700;
        letter-spacing: .5px; background: transparent; color: #9aa6bd; }
      .qr-tabs button.on { background: rgba(212, 175, 55, 0.18); color: #f3e3b3; }
      .qr-list { list-style: none; margin: 0; padding: 0 4px 0 0; overflow-y: auto; display: flex; flex-direction: column; gap: 4px;
        max-height: 430px; scrollbar-width: thin; scrollbar-color: rgba(212, 175, 55, 0.35) transparent; }
      .qr-list::-webkit-scrollbar { width: 6px; }
      .qr-list::-webkit-scrollbar-button { display: none; height: 0; }
      .qr-list::-webkit-scrollbar-track { background: transparent; }
      .qr-list::-webkit-scrollbar-thumb { background: rgba(212, 175, 55, 0.3); border-radius: 99px; }
      .qr-list::-webkit-scrollbar-thumb:hover { background: rgba(212, 175, 55, 0.55); }
      .qr-item { width: 100%; display: grid; grid-template-columns: 34px 1fr auto 26px; gap: 10px; align-items: center; text-align: left;
        padding: 8px 6px 8px 8px; border-radius: 10px; cursor: pointer; font: inherit; color: #e2e8f0;
        border: 1px solid transparent; background: transparent; transition: background .15s, border-color .15s; }
      .qr-item:hover { background: rgba(212, 175, 55, 0.06); border-color: rgba(212, 175, 55, 0.2); }
      .qr-item.on { background: rgba(212, 175, 55, 0.12); border-color: rgba(212, 175, 55, 0.55); }
      .qr-n { position: relative; width: 32px; height: 32px; display: grid; place-items: center;
        font: 700 11px "JetBrains Mono", monospace; color: #f3e3b3; }
      .qr-n svg { position: absolute; inset: 0; width: 100%; height: 100%; }
      .qr-n polygon { fill: rgba(212, 175, 55, 0.07); stroke: rgba(212, 175, 55, 0.65); stroke-width: 3; stroke-linejoin: round; }
      .qr-n circle { fill: none; stroke: none; }
      .qr-item.on .qr-n { color: #1c1405; }
      .qr-item.on .qr-n polygon { fill: #d4af37; stroke: #d4af37; }
      .qr-n b { position: relative; z-index: 1; font-size: 10.5px; }
      .qr-it { min-width: 0; }
      .qr-it b { display: block; font-size: 13px; color: #f1f5f9; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .qr-it span { display: block; font-size: 10.5px; color: #8b97ad; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .qr-ar { font-family: "Amiri", "Traditional Arabic", serif; font-size: 19px; color: #d4af37; direction: rtl; }
      .qr-star { width: 26px; height: 26px; border: 0; background: none; cursor: pointer; padding: 0; font-size: 15px; line-height: 1;
        color: rgba(148, 163, 184, 0.45); border-radius: 6px; }
      .qr-star:hover { color: #f3e3b3; background: rgba(212, 175, 55, 0.12); }
      .qr-star.on { color: #d4af37; }
      .qr-empty-list { padding: 18px 8px; text-align: center; font-size: 12px; color: #8b97ad; }
      .qr-foot { font-size: 10px; color: #64708a; letter-spacing: .4px; text-align: right; }
      @media (max-width: 820px) {
        .qr-body { grid-template-columns: 1fr; overflow-y: auto; }
        .qr-list { max-height: 320px; }
        .qr-bar { grid-template-columns: 1fr; justify-items: center; }
        .qr-reciter, .qr-right { justify-self: center; }
      }

      .qr-mini {
        position: fixed; z-index: 1065; left: 20px; bottom: 20px; overflow: hidden;
        display: flex; align-items: center; gap: 10px; padding: 8px 10px 10px 14px; border-radius: 16px;
        border: 1px solid rgba(212, 175, 55, 0.5);
        background: linear-gradient(135deg, rgba(212, 175, 55, 0.14), rgba(9, 14, 28, 0.96));
        box-shadow: 0 12px 30px rgba(0, 0, 0, 0.5), 0 0 18px rgba(212, 175, 55, 0.15);
        backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
        animation: pcardIn .3s cubic-bezier(.2, .9, .3, 1.1);
      }
      .qr-mini[hidden] { display: none; }
      .qr-mini .qr-emblem { width: 34px; height: 34px; }
      .qr-mini-text { display: flex; flex-direction: column; line-height: 1.25; width: 190px; }
      .qr-mini-text small { font-size: 8.5px; font-weight: 700; letter-spacing: 1.8px; color: #d4af37; }
      .qr-mini-text b { font-size: 12.5px; color: #f8fafc; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .qr-mini button { width: 32px; height: 32px; border-radius: 50%; cursor: pointer; display: grid; place-items: center; padding: 0;
        border: 1px solid rgba(212, 175, 55, 0.45); background: rgba(212, 175, 55, 0.1); color: #f3e3b3; }
      .qr-mini button svg { width: 14px; height: 14px; fill: currentColor; }
      .qr-mini button:hover { background: #d4af37; color: #1c1405; }
      .qr-mini-bar { position: absolute; left: 0; bottom: 0; height: 2px; width: var(--p, 0%); background: #d4af37; transition: width .4s linear; }
      /* --- Smart Maps & Navigation window ------------------------------------ */
      .maps-win { width: min(860px, calc(100vw - 32px)); height: min(700px, calc(100vh - 90px)); top: 70px; right: 24px; overflow: hidden; }
      .maps-win .tw-head { flex: 0 0 auto; }
      .mp-status { font-size: 11px; color: #94a3b8; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; min-width: 0; flex: 1; }
      .mp-status.ok { color: #6ee7b7; } .mp-status.warn { color: #fcd34d; } .mp-status.err { color: #fca5a5; }
      .mp-icon { background: none; border: 1px solid rgba(148, 163, 184, 0.25); color: #cbd5e1; border-radius: 8px; min-width: 34px; height: 30px; cursor: pointer; font-size: 14px; }
      .mp-icon:hover { color: #fff; border-color: #22d3ee; }
      .mp-form { flex: 0 0 auto; display: grid; grid-template-columns: minmax(0, 1fr) minmax(0, 1fr) auto; gap: 8px; padding: 10px 12px 6px; }
      .mp-field { display: flex; align-items: center; gap: 6px; min-width: 0; background: rgba(0, 0, 0, 0.3); border: 1px solid rgba(148, 163, 184, 0.22); border-radius: 10px; padding: 0 6px 0 10px; }
      .mp-field:focus-within { border-color: #22d3ee; }
      .mp-field b { font-size: 10px; letter-spacing: 1px; color: #64748b; }
      .mp-field input { flex: 1; min-width: 0; height: 38px; background: transparent; border: 0; outline: none; color: #e2e8f0; font: inherit; font-size: 14px; }
      .mp-field .mp-icon { border: 0; min-width: 30px; }
      .mp-go { height: 40px; padding: 0 18px; border-radius: 10px; border: 0; cursor: pointer; font-weight: 700; letter-spacing: 1px; background: linear-gradient(135deg, #22d3ee, #10b981); color: #04121a; }
      .mp-go[disabled] { opacity: 0.6; cursor: progress; }
      .mp-row { flex: 0 0 auto; display: flex; gap: 6px; padding: 0 12px 8px; overflow-x: auto; scrollbar-width: none; -webkit-overflow-scrolling: touch; }
      .mp-row::-webkit-scrollbar { display: none; }
      .mp-chip { flex: 0 0 auto; height: 32px; padding: 0 12px; border-radius: 999px; border: 1px solid rgba(148, 163, 184, 0.25); background: rgba(15, 23, 42, 0.7); color: #cbd5e1; font: inherit; font-size: 12.5px; cursor: pointer; white-space: nowrap; }
      .mp-chip:hover { border-color: #22d3ee; color: #fff; }
      .mp-chip.on { background: rgba(34, 211, 238, 0.18); border-color: #22d3ee; color: #a5f3fc; font-weight: 700; }
      .mp-sep { flex: 0 0 1px; background: rgba(148, 163, 184, 0.2); margin: 4px 2px; }
      .mp-body { flex: 1 1 auto; position: relative; min-height: 160px; border-top: 1px solid rgba(148, 163, 184, 0.12); }
      #mpMap { position: absolute; inset: 0; background: #0b1220; }
      .mp-info { flex: 0 0 auto; max-height: 38%; overflow-y: auto; padding: 10px 12px 12px; border-top: 1px solid rgba(148, 163, 184, 0.14); background: rgba(8, 13, 26, 0.96); }
      .mp-trip { font-size: 13.5px; color: #e2e8f0; font-weight: 600; overflow-wrap: anywhere; }
      .mp-trip small { display: block; margin-top: 2px; font-weight: 400; font-size: 11.5px; color: #94a3b8; }
      .mp-routes { display: flex; flex-direction: column; gap: 6px; margin: 8px 0; }
      .mp-route { display: flex; justify-content: space-between; gap: 10px; align-items: center; text-align: left; padding: 8px 10px; border-radius: 10px; border: 1px solid rgba(148, 163, 184, 0.2); background: rgba(15, 23, 42, 0.6); color: #cbd5e1; font: inherit; font-size: 13px; cursor: pointer; }
      .mp-route.on { border-color: #22d3ee; background: rgba(34, 211, 238, 0.1); color: #fff; }
      .mp-route b { font-size: 14px; color: #a5f3fc; white-space: nowrap; }
      .mp-note { font-size: 11px; color: #94a3b8; line-height: 1.45; margin: 6px 0 0; }
      .mp-note.warn { color: #fcd34d; } .mp-note.err { color: #fca5a5; }
      .mp-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 10px; }
      .mp-actions button { flex: 1 1 140px; min-height: 42px; border-radius: 10px; font: inherit; font-size: 13px; font-weight: 700; cursor: pointer; border: 1px solid rgba(148, 163, 184, 0.3); background: rgba(15, 23, 42, 0.8); color: #e2e8f0; }
      .mp-actions button:disabled { opacity: 0.45; cursor: not-allowed; }
      .mp-actions .mp-primary { border: 0; background: linear-gradient(135deg, #10b981, #22d3ee); color: #04121a; }
      .mp-actions .attn { animation: mpPulse 1.2s ease-in-out 4; }
      @keyframes mpPulse { 50% { box-shadow: 0 0 0 6px rgba(34, 211, 238, 0.35); } }
      .mp-pin { width: 18px; height: 18px; border-radius: 50%; border: 3px solid #fff; box-shadow: 0 2px 8px rgba(0, 0, 0, 0.5); }
      .mp-pin.src { background: #10b981; } .mp-pin.dst { background: #ef4444; } .mp-pin.here { background: #3b82f6; }
      .maps-win .leaflet-container { font: inherit; }
      .maps-win .leaflet-control-attribution { font-size: 10px; }
      .maps-win.mp-full, .maps-win:fullscreen { inset: 0 !important; width: 100vw !important; height: 100vh !important; height: 100dvh !important; border-radius: 0; }
      @media (max-width: 700px) {
        .maps-win { inset: 0 !important; width: 100vw !important; height: 100vh !important; height: 100dvh !important; border-radius: 0; animation: none; }
        .maps-win .tw-head { padding-top: max(10px, env(safe-area-inset-top)); }
        .mp-form { grid-template-columns: minmax(0, 1fr) auto; }
        .mp-form .mp-field:nth-child(2) { grid-column: 1 / 2; }
        .mp-form .mp-go { grid-row: 1 / 3; grid-column: 2; height: auto; padding: 0 14px; }
        .mp-info { max-height: 42%; padding-bottom: max(12px, env(safe-area-inset-bottom)); }
        .mp-actions button { flex: 1 1 30%; min-height: 46px; }
      }
      .calc-win { width: 300px; top: 100px; right: 40px; }
      .calc-screen { padding: 14px 16px 10px; text-align: right; border-bottom: 1px solid rgba(148, 163, 184, 0.12); }
      .calc-expr { min-height: 18px; font-size: 12px; color: #64748b; word-break: break-all; }
      .calc-out { margin-top: 4px; font-size: 30px; font-weight: 700; color: #f8fafc; word-break: break-all; font-variant-numeric: tabular-nums; }
      .calc-out.err { font-size: 16px; color: #f87171; }
      .calc-keys { display: grid; grid-template-columns: repeat(4, 1fr); gap: 7px; padding: 12px; }
      .calc-keys button {
        height: 46px; border-radius: 10px; cursor: pointer;
        border: 1px solid rgba(148, 163, 184, 0.16); background: rgba(255, 255, 255, 0.04);
        color: #f1f5f9; font: inherit; font-size: 16px; font-weight: 600;
        transition: background .15s, transform .08s;
      }
      .calc-keys button:hover { background: rgba(255, 255, 255, 0.09); }
      .calc-keys button:active { transform: scale(0.95); }
      .calc-keys .fn { color: #7dd3fc; }
      .calc-keys .op { color: #22d3ee; background: rgba(34, 211, 238, 0.08); }
      .calc-keys .eq { background: linear-gradient(135deg, #22d3ee, #0ea5e9); color: #04121a; border-color: transparent; }
      .calc-keys .wide { grid-column: 1 / -1; height: 36px; font-size: 12px; }
      .calc-hist { max-height: 84px; overflow-y: auto; padding: 0 16px 12px; font-size: 11px; color: #64748b; text-align: right; scrollbar-width: thin; }
      .calc-hist div { padding: 2px 0; cursor: pointer; }
      .calc-hist div:hover { color: #cbd5e1; }
      @media (max-width: 640px) { .note-body { grid-template-columns: 1fr; } .note-side { display: none; } }

      /* --- Globe screen: date / time / location + map box ------------------ */
      .globe-info {
        position: absolute;
        z-index: 2;
        top: 64px; left: 56px;
        display: flex; flex-direction: column; gap: 6px;
        padding: 10px 12px;
        border-radius: 12px;
        border: 1px solid rgba(125, 211, 252, 0.22);
        background: rgba(8, 16, 34, 0.55);
        backdrop-filter: blur(8px);
        -webkit-backdrop-filter: blur(8px);
        color: #cbd5e1;
        font-size: 11px;
        letter-spacing: 1px;
        pointer-events: auto;
      }
      .gi-row { display: flex; align-items: center; gap: 8px; white-space: nowrap; }
      .gi-when { color: #7dd3fc; font-weight: 600; }
      .gi-when b { color: #f8fafc; font-size: 13px; letter-spacing: 1.5px; font-variant-numeric: tabular-nums; }
      .gi-sep { width: 4px; height: 4px; border-radius: 50%; background: #7dd3fc; opacity: .6; }
      .gi-where svg { width: 13px; height: 13px; color: #f472b6; flex: none; }
      .gi-where span { color: #e2e8f0; text-transform: uppercase; letter-spacing: 1.5px; max-width: 200px; overflow: hidden; text-overflow: ellipsis; }
      .gi-btn {
        width: 26px; height: 26px;
        display: grid; place-items: center;
        padding: 0;
        border-radius: 7px;
        border: 1px solid rgba(125, 211, 252, 0.25);
        background: rgba(255, 255, 255, 0.04);
        font-size: 13px; line-height: 1;
        cursor: pointer;
        transition: border-color .2s, background .2s;
      }
      .gi-btn:hover, .gi-btn[aria-expanded="true"] { border-color: #7dd3fc; background: rgba(125, 211, 252, 0.12); }
      .gi-btn:focus-visible { outline: 2px solid #7dd3fc; outline-offset: 2px; }
      .gi-btn.off { opacity: .55; }
      .gi-map {
        width: min(320px, 60vw);
        margin-top: 4px;
        border-radius: 10px;
        overflow: hidden;
        border: 1px solid rgba(125, 211, 252, 0.3);
        background: #0b1220;
        box-shadow: 0 14px 34px rgba(0, 0, 0, 0.5);
        animation: pcardIn .3s cubic-bezier(.2, .9, .3, 1.1);
      }
      .gi-map-head {
        display: flex; align-items: center; gap: 8px;
        padding: 7px 10px;
        font-size: 9px; font-weight: 700; letter-spacing: 1.8px; color: #94a3b8;
        border-bottom: 1px solid rgba(125, 211, 252, 0.15);
      }
      .gi-map-head span { flex: 1; }
      .gi-map-head a, .gi-map-head button {
        background: none; border: 0; color: #94a3b8; font-size: 14px; line-height: 1;
        cursor: pointer; text-decoration: none; padding: 0 2px;
      }
      .gi-map-head a:hover, .gi-map-head button:hover { color: #fff; }
      .gi-bt svg { width: 13px; height: 13px; color: #60a5fa; flex: none; }
      .gi-bt span { color: #94a3b8; text-transform: uppercase; letter-spacing: 1.2px; max-width: 260px; overflow: hidden; text-overflow: ellipsis; }
      .gi-bt-dot { width: 6px; height: 6px; border-radius: 50%; background: #475569; flex: none; }
      .gi-bt.on span { color: #e2e8f0; }
      .gi-bt.on .gi-bt-dot { background: #34d399; box-shadow: 0 0 8px #34d399; animation: blink 1.6s infinite; }
      .gi-bt.flash { animation: btFlash 1.2s ease-out; border-radius: 6px; }
      @keyframes btFlash { 0% { background: rgba(52, 211, 153, 0.35); } 100% { background: transparent; } }

      /* On-screen Bluetooth alert, bottom-centre of the video panel. */
      .bt-toast {
        position: absolute; z-index: 5;
        left: 50%; bottom: 64px;
        display: flex; align-items: center; gap: 12px;
        min-width: 280px; max-width: min(440px, 80%);
        padding: 10px 16px 10px 12px;
        border-radius: 12px;
        border: 1px solid rgba(52, 211, 153, 0.45);
        background: rgba(8, 16, 34, 0.82);
        backdrop-filter: blur(10px); -webkit-backdrop-filter: blur(10px);
        box-shadow: 0 14px 34px rgba(0, 0, 0, 0.45), 0 0 24px rgba(52, 211, 153, 0.15);
        color: #e2e8f0;
        opacity: 0; pointer-events: none;
        transform: translate(-50%, 16px);
        transition: opacity .35s ease, transform .45s cubic-bezier(.2, .9, .3, 1.15);
      }
      .bt-toast.show { opacity: 1; transform: translate(-50%, 0); }
      .bt-toast.off { border-color: rgba(148, 163, 184, 0.4); box-shadow: 0 14px 34px rgba(0, 0, 0, 0.45); }
      .bt-toast .bt-t-ico {
        width: 36px; height: 36px; flex: none;
        display: grid; place-items: center; font-size: 18px;
        border-radius: 10px;
        background: rgba(52, 211, 153, 0.14); border: 1px solid rgba(52, 211, 153, 0.4);
      }
      .bt-toast.off .bt-t-ico { background: rgba(148, 163, 184, 0.1); border-color: rgba(148, 163, 184, 0.35); }
      .bt-toast .bt-t-name { font-size: 13px; font-weight: 700; color: #f8fafc; }
      .bt-toast .bt-t-sub { margin-top: 2px; font-size: 9.5px; letter-spacing: 1.5px; text-transform: uppercase; color: #34d399; }
      .bt-toast.off .bt-t-sub { color: #94a3b8; }
      .bt-toast .bt-t-time { margin-left: auto; font-size: 10px; color: #64748b; }

      .gi-map-view { height: 190px; overflow: hidden; }
      .gi-map iframe {
        display: block; width: 100%; height: 236px; border: 0;
        /* Dark map to match the HUD. */
        filter: invert(0.92) hue-rotate(180deg) saturate(0.8) brightness(0.95);
      }
      .gi-map-foot { padding: 6px 10px; font-size: 9.5px; letter-spacing: 1px; color: #7dd3fc; }
      .gi-map-foot small { display: block; margin-top: 3px; font-size: 8px; letter-spacing: .5px; color: #64748b; text-transform: none; }

      /* --- Info card beside the face circle ------------------------------ */
      .video-wrap.is-live:not(.staged) video { transform: translateX(var(--scan-shift, 0px)); transition: transform .45s cubic-bezier(.2, .8, .2, 1); }
      .video-wrap.staged .pcard-wrap { display: none; }
      .pcard-wrap {
        position: absolute;
        z-index: 4;
        top: 118px; right: 18px; bottom: 64px;
        width: min(310px, 42%);
        display: flex;
        flex-direction: column;
        gap: 10px;
        pointer-events: none;
      }
      .pcard-wrap > * { pointer-events: auto; }
      .pcard-search {
        display: flex;
        align-items: center;
        gap: 8px;
        height: 40px;
        padding: 0 4px 0 12px;
        border-radius: 10px;
        border: 1px solid rgba(148, 163, 184, 0.22);
        background: rgba(10, 16, 32, 0.78);
        backdrop-filter: blur(10px);
        -webkit-backdrop-filter: blur(10px);
        box-shadow: 0 10px 28px rgba(0, 0, 0, 0.35);
      }
      .pcard-search:focus-within { border-color: #22d3ee; box-shadow: 0 0 0 3px rgba(34, 211, 238, 0.15); }
      .pcard-search {
        align-self: flex-end;
        width: 100%;
        overflow: hidden;
        transition: width .35s cubic-bezier(.2, .8, .2, 1), padding .35s ease, border-radius .35s ease;
      }
      .pcard-search .pcard-toggle {
        flex: none;
        width: 26px; height: 26px;
        display: grid; place-items: center;
        padding: 0; border: 0; border-radius: 50%; background: none;
        font-size: 15px; line-height: 1; cursor: pointer;
      }
      /* Collapsed: just the round 🔍 button. */
      .pcard-search.collapsed {
        width: 44px; height: 44px;
        padding: 0;
        justify-content: center;
        border-radius: 50%;
        border-color: rgba(34, 211, 238, 0.45);
        animation: pcPing 2.6s ease-out infinite;
      }
      .pcard-search.collapsed input, .pcard-search.collapsed button[type="submit"] { display: none; }
      .pcard-search.collapsed .pcard-toggle { width: 44px; height: 44px; font-size: 18px; }
      .pcard-search .pcard-toggle:focus-visible { outline: 2px solid #22d3ee; outline-offset: 2px; }
      .pcard-search.collapsed:hover { border-color: #22d3ee; }
      @keyframes pcPing {
        0% { box-shadow: 0 0 0 0 rgba(34, 211, 238, 0.35); }
        70%, 100% { box-shadow: 0 0 0 10px rgba(34, 211, 238, 0); }
      }
      .pcard-search input {
        flex: 1; min-width: 0;
        height: 100%; padding: 0;
        border: 0 !important; background: transparent !important; box-shadow: none !important;
        color: #e2e8f0; font-size: 12px;
      }
      .pcard-search button {
        height: 30px; padding: 0 12px;
        border: 0; border-radius: 7px;
        background: linear-gradient(135deg, #22d3ee, #0ea5e9);
        color: #04121a; font: inherit; font-size: 11px; font-weight: 700; letter-spacing: 1px;
        cursor: pointer;
      }
      .pcard {
        flex: 0 1 auto;
        min-height: 120px;
        overflow-x: hidden;
        overflow-y: auto;
        scrollbar-width: thin;
        border-radius: 14px;
        border: 1px solid rgba(148, 163, 184, 0.2);
        background: linear-gradient(180deg, rgba(34, 211, 238, 0.06), transparent 30%), rgba(10, 16, 32, 0.86);
        backdrop-filter: blur(12px);
        -webkit-backdrop-filter: blur(12px);
        box-shadow: 0 18px 44px rgba(0, 0, 0, 0.45);
        color: #cbd5e1;
        animation: pcardIn .4s cubic-bezier(.2, .9, .3, 1.1);
      }
      @keyframes pcardIn { from { opacity: 0; transform: translateX(16px); } to { opacity: 1; transform: none; } }
      .pc-head {
        display: flex; align-items: center; gap: 8px;
        padding: 10px 12px;
        border-bottom: 1px solid rgba(148, 163, 184, 0.14);
        font-size: 9px; font-weight: 700; letter-spacing: 1.8px; text-transform: uppercase; color: #94a3b8;
      }
      .pc-chip { flex: none; white-space: nowrap; padding: 2px 8px; border-radius: 999px; color: #04121a; background: #22d3ee; letter-spacing: 1px; }
      .pc-chip.LinkedIn { background: #0a66c2; color: #fff; }
      .pc-chip.GitHub { background: #e2e8f0; }
      .pc-chip.Instagram { background: linear-gradient(135deg, #f58529, #dd2a7b, #8134af); color: #fff; }
      .pc-chip.answer { background: #a78bfa; }
      .pc-head .pc-src { flex: 1; min-width: 0; overflow: hidden; white-space: nowrap; text-overflow: ellipsis;
        text-align: right; font-weight: 500; letter-spacing: 1px; text-transform: none; }
      .pc-x { background: none; border: 0; color: #94a3b8; font-size: 15px; line-height: 1; cursor: pointer; padding: 0 2px; }
      .pc-x:hover { color: #fff; }
      .pc-id { display: flex; gap: 12px; align-items: center; padding: 14px 14px 10px; }
      .pc-avatar {
        width: 54px; height: 54px; flex: none;
        border-radius: 50%;
        object-fit: cover;
        display: grid; place-items: center;
        background: linear-gradient(135deg, #22d3ee, #6366f1);
        color: #fff; font-size: 18px; font-weight: 700;
        box-shadow: 0 0 0 2px rgba(10, 16, 32, 1), 0 0 0 3px rgba(34, 211, 238, 0.6);
      }
      .pc-name { font-size: 15px; font-weight: 700; color: #f8fafc; line-height: 1.3; word-break: break-word; }
      .pc-headline { margin-top: 3px; font-size: 11px; line-height: 1.5; color: #94a3b8; }
      .pc-handle { margin-top: 3px; font-size: 10px; color: #22d3ee; }
      .pc-summary { padding: 0 14px 10px; font-size: 11px; line-height: 1.65; color: #cbd5e1; white-space: pre-wrap; }
      .pc-facts { display: grid; grid-template-columns: auto 1fr; gap: 6px 12px; margin: 0 14px 12px; padding: 10px 12px;
        border-radius: 9px; background: rgba(255, 255, 255, 0.03); border: 1px solid rgba(148, 163, 184, 0.12); font-size: 11px; }
      .pc-facts dt { color: #64748b; font-size: 9px; letter-spacing: 1.2px; text-transform: uppercase; align-self: center; }
      .pc-facts dd { color: #e2e8f0; margin: 0; word-break: break-word; }
      .pc-notice { margin: 0 14px 12px; padding: 9px 11px; border-radius: 8px; font-size: 10.5px; line-height: 1.55;
        color: #fde68a; background: rgba(251, 191, 36, 0.08); border: 1px solid rgba(251, 191, 36, 0.25); }
      .pc-actions { display: flex; flex-wrap: wrap; gap: 6px; padding: 0 14px 12px; }
      .pc-actions a, .pc-actions button {
        flex: 1 1 auto;
        display: inline-flex; align-items: center; justify-content: center; gap: 6px;
        height: 32px; padding: 0 10px;
        border-radius: 8px; border: 1px solid rgba(148, 163, 184, 0.22);
        background: rgba(255, 255, 255, 0.03); color: #e2e8f0;
        font: inherit; font-size: 10.5px; font-weight: 700; letter-spacing: .5px; text-decoration: none; cursor: pointer;
      }
      .pc-actions a:hover, .pc-actions button:hover { border-color: #22d3ee; color: #22d3ee; }
      .pc-actions .primary { background: linear-gradient(135deg, #22d3ee, #0ea5e9); color: #04121a; border-color: transparent; }
      .pc-actions .primary:hover { color: #04121a; filter: brightness(1.08); }
      .pc-form { display: grid; gap: 7px; padding: 0 14px 12px; }
      .pc-form input, .pc-form textarea {
        height: 34px; padding: 0 10px; border-radius: 7px; font-size: 11px;
        border: 1px solid rgba(148, 163, 184, 0.22); background: rgba(0, 0, 0, 0.3); color: #e2e8f0; font-family: inherit;
      }
      .pc-form textarea { height: 60px; padding: 8px 10px; resize: vertical; }
      .pc-foot { padding: 9px 14px; border-top: 1px solid rgba(148, 163, 184, 0.12); font-size: 9px; letter-spacing: .5px; color: #64748b; }
      .pc-skel { height: 10px; margin: 8px 14px; border-radius: 4px;
        background: linear-gradient(90deg, rgba(148,163,184,.08), rgba(148,163,184,.22), rgba(148,163,184,.08)) 0 0 / 200% 100%;
        animation: pcShimmer 1.2s linear infinite; }
      @keyframes pcShimmer { to { background-position: -200% 0; } }

      .dashboard { gap: 16px; padding: 16px; grid-template-rows: 64px 1fr; }
      .main-area { gap: 16px; grid-template-columns: 1fr 380px; }
      .top-view { gap: 16px; }

      /* Panels */
      .glass-panel {
        background: var(--ui-surface);
        border: 1px solid var(--ui-line);
        border-radius: var(--ui-radius);
        box-shadow: 0 1px 0 rgba(255, 255, 255, 0.03) inset, 0 18px 40px rgba(0, 0, 0, 0.35);
      }
      .glass-panel::before { opacity: 0.35; }

      .panel-title {
        font-size: 11px;
        font-weight: 700;
        letter-spacing: 1.8px;
        color: var(--ui-strong);
        padding-bottom: 12px;
        margin-bottom: 14px;
        border-bottom: 1px solid var(--ui-line);
      }
      .panel-title::before {
        width: 6px; height: 6px;
        border-radius: 2px;
        background: var(--neon-green);
        box-shadow: 0 0 8px var(--neon-glow);
      }
      .feed-panel .panel-title { border-bottom: 0; padding-bottom: 0; }

      /* Header */
      .header { padding: 0 18px; border-radius: var(--ui-radius); }
      .header-title { font-size: 20px; letter-spacing: 3px; gap: 12px; text-shadow: none; }
      .header-title svg {
        padding: 7px;
        width: 36px; height: 36px;
        border-radius: 10px;
        background: rgba(16, 185, 129, 0.12);
        border: 1px solid rgba(16, 185, 129, 0.35);
      }
      .brand-sub {
        display: block;
        margin-top: 2px;
        font-size: 9px;
        font-weight: 500;
        letter-spacing: 2px;
        color: var(--ui-muted);
      }
      .header-actions {
        display: flex;
        align-items: center;
        gap: 4px;
        padding: 4px;
        border: 1px solid var(--ui-line);
        border-radius: 12px;
        background: var(--ui-surface-2);
      }
      .header-actions .btn {
        height: 34px;
        min-width: 36px;
        padding: 0 10px !important;
        border: 1px solid transparent !important;
        border-radius: 8px;
        background: transparent !important;
        box-shadow: none;
      }
      .header-actions .btn:hover {
        background: rgba(148, 163, 184, 0.10) !important;
        border-color: var(--ui-line) !important;
        box-shadow: none;
      }
      .header-actions .sep { width: 1px; height: 20px; background: var(--ui-line); margin: 0 4px; }
      .status-indicator {
        height: 26px;
        padding: 0 12px;
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 1.5px;
        border-color: rgba(16, 185, 129, 0.45);
      }

      /* Form controls */
      .control-group { gap: 8px; margin-bottom: 20px; }
      .control-group label {
        font-size: 10px;
        font-weight: 700;
        letter-spacing: 1.5px;
        color: var(--ui-muted);
      }
      input, select {
        height: 44px;
        padding: 0 14px;
        border-radius: var(--ui-radius-sm);
        border-color: var(--ui-line);
        font-size: 13px;
      }
      input[type="checkbox"] { height: auto; }
      select {
        appearance: none;
        -webkit-appearance: none;
        padding-right: 36px;
        background-image: url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 24 24' fill='none' stroke='%2364748b' stroke-width='2.5' stroke-linecap='round' stroke-linejoin='round'%3E%3Cpolyline points='6 9 12 15 18 9'/%3E%3C/svg%3E");
        background-repeat: no-repeat;
        background-position: right 14px center;
        cursor: pointer;
      }
      input:focus, select:focus {
        border-color: var(--neon-green);
        box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.15);
      }
      .input-ai:focus { box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.18); }
      input::placeholder { color: var(--ui-muted); opacity: 0.8; }

      /* Buttons */
      .btn { border-radius: var(--ui-radius-sm); font-size: 12px; letter-spacing: 1.2px; }
      .btn:hover { box-shadow: 0 0 0 3px rgba(16, 185, 129, 0.12); }
      .btn:focus-visible, .detect-clear:focus-visible, .news-tabs button:focus-visible {
        outline: 2px solid var(--neon-green);
        outline-offset: 2px;
      }
      .row-actions .btn { height: 44px; }
      #runBtn {
        background: linear-gradient(135deg, #34d399, var(--neon-green) 55%, #059669);
        border-color: transparent;
        color: #04110c;
      }
      #runBtn:hover { filter: brightness(1.08); color: #04110c; box-shadow: 0 8px 22px rgba(16, 185, 129, 0.35); }
      #aiBtn {
        background: linear-gradient(135deg, #60a5fa, #3b82f6 55%, #2563eb);
        border-color: transparent;
        color: #fff;
      }
      #aiBtn:hover { filter: brightness(1.08); color: #fff; box-shadow: 0 8px 22px rgba(59, 130, 246, 0.35); }

      /* Status line under the terminal input */
      #status {
        display: flex;
        align-items: center;
        gap: 8px;
        padding: 8px 10px;
        margin-top: 8px !important;
        border: 1px solid var(--ui-line);
        border-radius: 8px;
        background: var(--ui-surface-2);
        font-size: 10px !important;
        letter-spacing: 0.5px;
        line-height: 1.4;
      }
      #status::before {
        content: "";
        flex: 0 0 6px; height: 6px;
        border-radius: 50%;
        background: var(--neon-green);
        box-shadow: 0 0 6px var(--neon-green);
      }

      /* Output panes (logs / AI output) */
      pre {
        border-color: var(--ui-line);
        border-radius: 10px;
        font-size: 12px;
        line-height: 1.75;
        scrollbar-width: thin;
      }
      #logs { color: #94a3b8; }
      /* System Logs: ACTIVITY (top) + BACKEND (bottom) */
      .log-panel { display: flex; flex-direction: column; min-height: 0; }
      .log-split { flex: 1; min-height: 0; display: grid; grid-template-rows: 1fr 1fr; gap: 10px; }
      .log-part { min-height: 0; display: flex; flex-direction: column; gap: 6px; }
      .log-part pre, .be-logs { flex: 1; min-height: 90px; margin: 0; }
      .log-head { display: flex; align-items: center; gap: 8px; font-size: 10px; letter-spacing: 1.4px; color: var(--text-secondary); }
      .log-head b { font-weight: 700; color: #cbd5e1; }
      .log-sub { letter-spacing: .3px; color: #64748b; font-size: 10px; }
      .log-dot { width: 7px; height: 7px; border-radius: 50%; flex: none; }
      .log-dot.act { background: #34d399; box-shadow: 0 0 8px rgba(52, 211, 153, .6); }
      .log-dot.be { background: #60a5fa; box-shadow: 0 0 8px rgba(96, 165, 250, .6); }
      .log-btn { margin-left: auto; height: 22px; padding: 0 9px; border-radius: 6px; cursor: pointer; font: inherit; font-size: 10px;
        letter-spacing: .6px; color: #94a3b8; background: transparent; border: 1px solid var(--ui-line, rgba(148,163,184,.2)); }
      .log-btn:hover { color: #e2e8f0; border-color: #64748b; }
      .log-only + .log-btn { margin-left: 0; }
      .log-only { margin-left: auto; display: inline-flex; align-items: center; gap: 5px; cursor: pointer; letter-spacing: .3px; font-size: 10px; }
      .log-only input { width: 12px !important; height: 12px !important; margin: 0; accent-color: #60a5fa; }
      .log-badge { padding: 1px 7px; border-radius: 99px; font-size: 9.5px; font-weight: 700; letter-spacing: .5px; }
      .log-badge.warn { color: #fbbf24; background: rgba(251, 191, 36, .12); border: 1px solid rgba(251, 191, 36, .35); }
      .log-badge.err { color: #f87171; background: rgba(248, 113, 113, .12); border: 1px solid rgba(248, 113, 113, .35); }
      .log-badge[hidden] { display: none; }
      .be-logs { overflow: auto; padding: 10px 12px; border-radius: 10px; background: var(--pre-bg); border: 1px solid var(--ui-line, var(--input-border));
        font: 11.5px/1.7 "JetBrains Mono", ui-monospace, monospace; color: #94a3b8; scrollbar-width: thin; }
      .be-row { display: grid; grid-template-columns: 52px 32px 1fr; gap: 6px; align-items: baseline; white-space: nowrap; }
      .be-row .t { color: #475569; }
      .be-row .lv { font-size: 9.5px; font-weight: 700; letter-spacing: .5px; color: #60a5fa; }
      .be-row .m { overflow: hidden; text-overflow: ellipsis; color: #94a3b8; }
      .be-row .m .ok { color: #34d399; } .be-row .m .w { color: #fbbf24; } .be-row .m .e { color: #f87171; }
      .be-row.warning .lv { color: #fbbf24; } .be-row.warning .m { color: #fde68a; }
      .be-row.error .lv { color: #f87171; } .be-row.error .m { color: #fecaca; white-space: normal; }
      .be-row .src { color: #64748b; }
      .be-empty { color: #475569; }
      :root[data-theme="light"] .be-row .m { color: #334155; }
      :root[data-theme="light"] .log-head b { color: #1e293b; }
      :root[data-theme="light"] #logs { color: #334155; }

      /* News list */
      .news-item a { border-radius: 8px; border-color: var(--ui-line); padding: 8px 10px; }
      .news-title { color: var(--ui-strong); }
      .news-tabs { border-color: var(--ui-line); border-radius: 7px; }

      /* Camera header controls */
      #camOffBtn, #maxBtn { height: 30px; }

      @media (max-width: 1280px) {
        .main-area { grid-template-columns: 1fr 320px; }
      }

      /* ===================================================================== */
      /* Responsive layer. Desktop (> 1280px) is untouched: every rule below   */
      /* is inside a max-width query, and the mobile-only elements are hidden  */
      /* on larger screens.                                                    */
      /* ===================================================================== */
      .m-only, .m-nav, .m-nav-backdrop { display: none; }

      /* Grid items default to min-width:auto, so one wide child pushed the
         right column off-screen (clipped) on tablets. */
      /* "1fr" can't shrink below its content (Safari clipped the log
         buttons even on desktop); minmax(0, 1fr) can. Identical wherever
         the content fits. */
      .log-split { grid-template-columns: minmax(0, 1fr); }
      .log-part, .log-head { min-width: 0; }
      @media (max-width: 1280px) {
        .dashboard > *, .main-area > *, .top-view > * { min-width: 0; }
        .log-head { flex-wrap: wrap; }
      }

      /* --- Tablet & phone header: logo · status · settings · menu ------- */
      @media (max-width: 900px) {
        .header {
          display: grid !important;
          grid-template-columns: minmax(0, 1fr) auto auto auto;
          align-items: center; gap: 8px;
          padding: 8px 10px 8px 12px !important;
          padding-top: max(8px, env(safe-area-inset-top)) !important;
          min-height: 60px;
          backdrop-filter: none; -webkit-backdrop-filter: none;
        }
        .header > div:last-child { display: contents !important; }
        .header .header-actions { display: none; }
        .header-title { min-width: 0; font-size: 17px !important; letter-spacing: 2px !important; gap: 10px !important; }
        .header-title span { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .header-title svg { flex: 0 0 auto; }
        .header .status-indicator { height: 30px; padding: 0 10px; }
        .m-only { display: inline-flex; }
        .m-hbtn {
          align-items: center; justify-content: center;
          width: 44px; height: 44px; flex: 0 0 44px;
          border-radius: 12px; border: 1px solid var(--ui-line, rgba(148,163,184,.25));
          background: var(--ui-surface-2, rgba(15,23,42,.6)); color: var(--text-primary);
          font-size: 20px; line-height: 1; cursor: pointer;
          -webkit-tap-highlight-color: transparent; touch-action: manipulation;
        }
        .m-hbtn:active { transform: scale(0.96); }

        /* Slide-out menu */
        .m-nav-backdrop:not([hidden]) {
          display: block; position: fixed; inset: 0; z-index: 100000;   /* above the cloud notice */
          background: rgba(2, 6, 15, 0.6); backdrop-filter: blur(2px); -webkit-backdrop-filter: blur(2px);
        }
        .m-nav:not([hidden]) {
          display: flex; flex-direction: column;
          position: fixed; top: 0; right: 0; bottom: 0; z-index: 100001;
          width: min(340px, 88vw); height: 100vh; height: 100dvh;
          padding: max(12px, env(safe-area-inset-top)) max(12px, env(safe-area-inset-right)) max(16px, env(safe-area-inset-bottom)) 14px;
          background: var(--panel-bg, #0b1220); border-left: 1px solid var(--ui-line, rgba(148,163,184,.25));
          box-shadow: -20px 0 50px rgba(0, 0, 0, 0.5);
          overflow-y: auto; overscroll-behavior: contain; -webkit-overflow-scrolling: touch;
          animation: mNavIn .22s ease-out;
        }
        @keyframes mNavIn { from { transform: translateX(100%); } to { transform: none; } }
        .m-nav-head { display: flex; align-items: center; justify-content: space-between; margin-bottom: 10px; }
        .m-nav-head b { font-size: 13px; letter-spacing: 2px; color: var(--text-secondary); }
        .m-nav-list { display: grid; grid-template-columns: 1fr 1fr; gap: 8px; }
        .m-nav-list button {
          display: flex; align-items: center; gap: 10px; min-height: 52px; padding: 0 12px;
          border-radius: 12px; border: 1px solid var(--ui-line, rgba(148,163,184,.25));
          background: var(--ui-surface-2, rgba(15,23,42,.6)); color: var(--text-primary);
          font: inherit; font-size: 14px; text-align: left; cursor: pointer;
          -webkit-tap-highlight-color: transparent; touch-action: manipulation;
        }
        .m-nav-list button span:first-child { font-size: 20px; }
        .m-nav-list button:active { border-color: var(--neon-green); }
        .m-nav-sec { margin-top: 16px; }
        .m-nav-sec h5 { font-size: 11px; letter-spacing: 2px; color: var(--text-secondary); margin: 0 0 8px; }
        .m-nav .header-actions {
          display: flex !important; flex-wrap: wrap; gap: 6px; padding: 6px;
          border-radius: 12px; border: 1px solid var(--ui-line, rgba(148,163,184,.25));
        }
        .m-nav .header-actions { display: grid !important; grid-template-columns: 1fr 1fr; }
        .m-nav .header-actions .btn {
          display: flex !important; align-items: center; justify-content: flex-start; gap: 8px;
          min-height: 48px; height: auto !important; padding: 6px 10px !important; font-size: 16px;
          text-align: left; white-space: normal;
        }
        .m-nav .header-actions .btn[data-mlabel]::after {
          content: attr(data-mlabel); font-size: 12px; letter-spacing: 0.5px; color: var(--text-secondary);
        }
        .m-nav .header-actions #autoMicToggle { grid-column: 1 / -1; justify-content: center; }
        .m-nav .control-group { margin-bottom: 12px; }
        html.m-nav-open, html.m-nav-open body { overflow: hidden !important; }
      }

      /* --- Phones ------------------------------------------------------- */
      @media (max-width: 767px) {
        html, body { overflow-x: hidden; }
        .dashboard {
          display: grid; grid-template-columns: minmax(0, 1fr) !important;
          gap: 12px !important; height: auto !important; min-height: 100vh; min-height: 100dvh;
          padding: 10px !important;
          padding-left: max(10px, env(safe-area-inset-left)) !important;
          padding-right: max(10px, env(safe-area-inset-right)) !important;
          padding-bottom: max(16px, env(safe-area-inset-bottom)) !important;
        }
        /* Order: header, compact SARA view, command bar, widgets. */
        .main-area { display: contents !important; }
        .header { order: 0; position: sticky; top: 0; z-index: 50; }
        .feed-panel { order: 1; }
        .controls-area { order: 2; }
        .top-view { order: 3; }
        .glass-panel { padding: 14px !important; }
        .feed-panel .video-wrap { min-height: 0 !important; height: min(56vw, 300px); flex: 0 0 auto; }
        /* Date / location HUD over the SARA animation: keep it inside the box. */
        .globe-info { left: 8px !important; right: auto; top: 44px !important; max-width: calc(100% - 16px); }
        .globe-info .gi-row { flex-wrap: wrap; min-width: 0; }
        .feed-panel > div:first-child { flex-wrap: wrap; gap: 8px; }
        .controls-area .panel-title { margin-bottom: 10px; }
        /* iOS zooms into inputs below 16px; keep forms steady. */
        input, select, textarea { font-size: 16px !important; }
        .row-actions .btn, #runBtn, #voiceBtn, #aiBtn { min-height: 48px; }
        .news-tabs button, .news-refresh, .log-btn { min-height: 40px; min-width: 44px; }
        pre, #aiBrain, #logs { overflow-wrap: anywhere; word-break: break-word; white-space: pre-wrap; }
        #aiBrain { max-height: 60vh; overflow-y: auto; }
        .top-view .glass-panel { min-height: 220px; }
        /* Transient banners stay clear of the header and controls. */
        .welcome-toast { max-width: calc(100vw - 24px) !important; }
        .welcome-toast.show { top: calc(env(safe-area-inset-top) + 72px) !important; }
        #saraCloudNote {
          left: 10px !important; right: 10px !important; transform: none !important;
          max-width: none !important; bottom: max(10px, env(safe-area-inset-bottom)) !important;
          font-size: 12px !important;
        }
        /* Tool windows: full width, inside the screen, scroll if tall. */
        .tool-win:not(.maps-win) {
          left: 8px !important; right: 8px !important; width: auto !important; max-width: none !important;
          top: max(8px, env(safe-area-inset-top)) !important;
          max-height: calc(100dvh - 16px); overflow-y: auto;
        }
        .tw-x { min-width: 44px; min-height: 44px; font-size: 22px; }
        .scanline-overlay { display: none; }
      }

      /* --- Maps window on phones: bigger touch controls ------------------- */
      @media (max-width: 700px) {
        .mp-chip { height: 44px; padding: 0 14px; font-size: 14px; }
        .mp-icon { min-width: 44px; height: 44px; }
        .mp-field input { height: 44px; }
        .maps-win .leaflet-touch .leaflet-bar a { width: 40px; height: 40px; line-height: 40px; font-size: 20px; }
      }
      /* Phone in landscape: controls on the left, map on the right. */
      @media (max-height: 500px) and (orientation: landscape) and (max-width: 1000px) {
        /* :not([hidden]) — "display: grid !important" used to beat [hidden], so the
           closed map window stayed on screen on every landscape phone. */
        .maps-win:not([hidden]) {
          inset: 0 !important; width: 100vw !important; height: 100vh !important; height: 100dvh !important;
          border-radius: 0; display: grid !important;
          animation: none;   /* as in portrait: rotating must not replay the desktop slide-in */
          grid-template-columns: minmax(250px, 42%) minmax(0, 1fr);
          grid-template-rows: auto auto auto minmax(0, 1fr);
        }
        .maps-win .tw-head { grid-column: 1 / -1; padding-top: 6px; padding-bottom: 6px; }
        .maps-win .mp-form { grid-column: 1; grid-template-columns: minmax(0, 1fr) auto; padding-left: max(12px, env(safe-area-inset-left)); }
        .maps-win .mp-form .mp-go { grid-row: 1 / 3; grid-column: 2; height: auto; }
        .maps-win .mp-row { grid-column: 1; padding-left: max(12px, env(safe-area-inset-left)); }
        .maps-win .mp-info { grid-column: 1; grid-row: 4; max-height: none; min-height: 0; }
        .maps-win .mp-body { grid-column: 2; grid-row: 2 / 5; min-height: 0; }
        .maps-win .mp-field input, .maps-win .mp-chip { height: 40px; }
        .maps-win .mp-info { overflow-y: auto; padding-bottom: 0; }
        .maps-win .mp-note { font-size: 10px; }
        /* Keep the three actions visible at the bottom of the panel. */
        .maps-win .mp-actions {
          position: sticky; bottom: 0; margin: 6px -12px 0; padding: 8px 12px max(8px, env(safe-area-inset-bottom));
          background: rgba(8, 13, 26, 0.98); border-top: 1px solid rgba(148, 163, 184, 0.14); flex-wrap: nowrap; gap: 6px;
        }
        .maps-win .mp-actions button { min-height: 44px; flex: 1 1 0; font-size: 11.5px; padding: 0 4px; }
        .maps-win .mp-routes { margin: 6px 0; } .maps-win .mp-route { padding: 6px 10px; }
      }
      .mp-canvas { position: absolute; inset: 0; }

      /* ===================================================================== */
      /* Phone app shell (v2). Phones in portrait (<= 767px) and phones in     */
      /* landscape (short screens) get a native-app layout: Home / Chat / Maps */
      /* / Apps with a bottom tab bar. Tablets and desktop never match these   */
      /* queries, and every shell element is display:none outside them.        */
      /* ===================================================================== */

      /* --- Map inputs (v2): From / To, swap, clear, current location, voice --- */
      #mpForm { display: flex; flex-direction: column; gap: 6px; container-type: inline-size; }
      #mpForm .mp-stack { display: grid; grid-template-columns: minmax(0, 1fr) 36px minmax(0, 1fr); align-items: center; gap: 6px; }
      #mpForm .mp-field { min-height: 42px; padding: 0 3px 0 12px; gap: 4px; }
      #mpForm .mp-field input { height: 40px; font-size: 14px; }
      #mpForm .mp-field input.is-here { color: #93c5fd; }
      #mpForm .mp-field.bad { border-color: #f87171; box-shadow: 0 0 0 3px rgba(248, 113, 113, 0.18); }
      .mp-dot { flex: 0 0 10px; width: 10px; height: 10px; border-radius: 50%; border: 2px solid #fff; box-shadow: 0 0 0 1px rgba(0, 0, 0, 0.35); box-sizing: border-box; }
      .mp-dot.src { background: #10b981; } .mp-dot.dst { background: #ef4444; }
      .mp-x, .mp-fbtn { flex: 0 0 auto; display: grid; place-items: center; width: 34px; height: 34px; padding: 0; border: 0; border-radius: 9px; background: none; color: #94a3b8; cursor: pointer; }
      .mp-x:hover, .mp-fbtn:hover { color: #fff; background: rgba(148, 163, 184, 0.14); }
      .mp-x[hidden], .mp-fbtn[hidden] { display: none; }
      .mp-x svg { width: 14px; height: 14px; } .mp-fbtn svg { width: 19px; height: 19px; }
      #mpLocate { color: #60a5fa; }
      .mp-fbtn.busy svg { animation: mpSpin 1s linear infinite; }
      .mp-fbtn.on { background: #22d3ee; color: #04121a; animation: mpMicPulse 1.2s ease-out infinite; }
      @keyframes mpSpin { to { transform: rotate(360deg); } }
      @keyframes mpMicPulse { 0% { box-shadow: 0 0 0 0 rgba(34, 211, 238, 0.5); } 100% { box-shadow: 0 0 0 10px rgba(34, 211, 238, 0); } }
      .mp-swap { width: 36px; height: 36px; display: grid; place-items: center; padding: 0; border-radius: 50%; cursor: pointer;
        border: 1px solid rgba(148, 163, 184, 0.28); background: rgba(15, 23, 42, 0.85); color: #cbd5e1; }
      .mp-swap:hover { border-color: #22d3ee; color: #fff; }
      .mp-swap svg { width: 18px; height: 18px; transform: rotate(90deg); }
      .mp-swap.spin svg { animation: mpSwapSpin .35s ease-out; }
      @keyframes mpSwapSpin { from { transform: rotate(-90deg); } to { transform: rotate(90deg); } }
      .mp-locbar { display: flex; align-items: center; gap: 8px; min-height: 32px; padding: 2px 3px 2px 10px; border-radius: 10px; font-size: 12px; line-height: 1.35;
        color: #93c5fd; background: rgba(59, 130, 246, 0.08); border: 1px solid rgba(59, 130, 246, 0.22); }
      .mp-locbar[hidden] { display: none; }
      .mp-loctxt { flex: 1; min-width: 0; overflow-wrap: anywhere; }
      .mp-locbar.ok .mp-loctxt, .mp-locbar.busy .mp-loctxt { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .mp-locbar.warn { color: #fcd34d; background: rgba(250, 204, 21, 0.08); border-color: rgba(250, 204, 21, 0.25); }
      .mp-locbar.err, .mp-locbar.denied { color: #fca5a5; background: rgba(239, 68, 68, 0.08); border-color: rgba(239, 68, 68, 0.25); }
      .mp-locspin { display: none; flex: 0 0 14px; width: 14px; height: 14px; border-radius: 50%; border: 2px solid currentColor; border-right-color: transparent; animation: mpSpin .8s linear infinite; box-sizing: border-box; }
      .mp-locbar.busy .mp-locspin { display: block; }
      #mpModes { align-items: center; container-type: inline-size; }
      #mpModes .mp-chip { display: inline-flex; align-items: center; gap: 6px; }
      #mpNearby:empty { display: none; }
      /* Go stays pinned at the right edge while the chips row scrolls. */
      #mpGo { position: sticky; right: 0; z-index: 2; box-shadow: -14px 0 12px 2px rgba(10, 16, 32, 0.95); }
      #mpGo { margin-left: auto; flex: 0 0 auto; display: inline-flex; align-items: center; justify-content: center; gap: 8px; height: 36px; padding: 0 16px; letter-spacing: 0.3px; }
      #mpGo svg { width: 16px; height: 16px; }
      #mpGo .mp-go-short { display: none; }
      .mp-go-spin { display: none; width: 16px; height: 16px; border-radius: 50%; border: 2px solid currentColor; border-right-color: transparent; animation: mpSpin .8s linear infinite; box-sizing: border-box; }
      #mpGo.busy .mp-go-spin { display: block; } #mpGo.busy svg { display: none; }
      /* Narrow (phone, landscape side panel): stacked fields, swap on the right. */
      @container (max-width: 560px) {
        #mpForm .mp-stack { grid-template-columns: minmax(0, 1fr) 40px; }
        #mpForm .mp-from { grid-area: 1 / 1; } #mpForm .mp-to { grid-area: 2 / 1; }
        #mpForm .mp-swap { grid-area: 1 / 2 / 3 / 3; width: 40px; height: 40px; }
      }
      @container (max-width: 470px) {
        #mpModes .mp-chip-t { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
        #mpGo .mp-go-long { display: none; } #mpGo .mp-go-short { display: inline; }
      }
      /* Touch screens: 44px targets, 16px text (no iOS zoom). */
      @media (pointer: coarse) {
        #mpForm .mp-field { min-height: 48px; }
        #mpForm .mp-field input { height: 46px; font-size: 16px; }
        .mp-x, .mp-fbtn { width: 44px; height: 44px; }
        .mp-swap, #mpForm .mp-swap { width: 44px; height: 44px; }
        #mpGo { height: 44px; min-width: 64px; }
        @container (max-width: 560px) { #mpForm .mp-stack { grid-template-columns: minmax(0, 1fr) 44px; } }
      }
      #mApp, .m-sheet, .m-toast, .mp-back, .mp-locfab { display: none; }

      @media (max-width: 767px), (orientation: landscape) and (max-width: 1000px) and (max-height: 500px) {
        :root {
          --m-bg: #050b14; --m-bg2: #08121f;
          --m-surface: rgba(17, 27, 46, 0.78); --m-surface-2: rgba(24, 37, 61, 0.9);
          --m-line: rgba(148, 163, 184, 0.16); --m-line-2: rgba(148, 163, 184, 0.28);
          --m-text: #e8eef7; --m-muted: #93a3b8; --m-dim: #64748b;
          --m-accent: #10b981; --m-accent-2: #22d3ee;
          --m-grad: linear-gradient(135deg, #10b981 0%, #22d3ee 100%);
          --m-font: -apple-system, BlinkMacSystemFont, "SF Pro Text", "Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif;
          --m-top-h: 56px; --m-tab-h: 60px;
          --m-sat: env(safe-area-inset-top, 0px); --m-sab: env(safe-area-inset-bottom, 0px);
          --m-sal: env(safe-area-inset-left, 0px); --m-sar: env(safe-area-inset-right, 0px);
        }
        :root[data-theme="light"] {
          --m-bg: #eef3f9; --m-bg2: #e3ebf5;
          --m-surface: rgba(255, 255, 255, 0.86); --m-surface-2: #ffffff;
          --m-line: rgba(15, 23, 42, 0.1); --m-line-2: rgba(15, 23, 42, 0.18);
          --m-text: #0f172a; --m-muted: #475569; --m-dim: #64748b;
        }
        html, body { height: 100%; overflow: hidden !important; overscroll-behavior: none; }
        body { background: var(--m-bg) !important; }
        .dashboard, .scanline-overlay, .m-nav, .m-nav-backdrop { display: none !important; }

        /* --- Shell frame -------------------------------------------------- */
        #mApp {
          display: flex; flex-direction: column;
          position: fixed; left: 0; right: 0; top: var(--m-vvt, 0px); z-index: 40;
          height: 100vh; height: 100dvh; height: var(--m-vvh, 100dvh);
          background:
            radial-gradient(120% 60% at 50% -10%, rgba(16, 185, 129, 0.14), transparent 60%),
            radial-gradient(90% 50% at 100% 100%, rgba(34, 211, 238, 0.08), transparent 60%),
            var(--m-bg);
          color: var(--m-text); font-family: var(--m-font); font-size: 15px; line-height: 1.45;
          -webkit-font-smoothing: antialiased; -webkit-text-size-adjust: 100%;
        }
        #mApp button, .m-sheet button { font-family: var(--m-font); -webkit-tap-highlight-color: transparent; touch-action: manipulation; }
        #mApp :focus-visible, .m-sheet :focus-visible, .maps-win :focus-visible { outline: 2px solid var(--m-accent-2); outline-offset: 2px; }

        .m-top {
          flex: 0 0 auto; display: flex; align-items: center; gap: 8px;
          min-height: var(--m-top-h);
          padding: var(--m-sat) max(12px, var(--m-sar)) 0 max(14px, var(--m-sal));
          box-sizing: content-box;
          border-bottom: 1px solid var(--m-line);
          background: rgba(5, 11, 20, 0.72);
          backdrop-filter: blur(16px) saturate(140%); -webkit-backdrop-filter: blur(16px) saturate(140%);
        }
        :root[data-theme="light"] .m-top { background: rgba(255, 255, 255, 0.8); }
        .m-brand { display: flex; align-items: center; gap: 10px; min-width: 0; flex: 1 1 auto; background: none; border: 0; padding: 0; color: inherit; text-align: left; cursor: pointer; min-height: 44px; }
        .m-logo {
          flex: 0 0 auto; width: 36px; height: 36px; border-radius: 11px; display: grid; place-items: center;
          background: linear-gradient(145deg, rgba(16, 185, 129, 0.25), rgba(34, 211, 238, 0.12));
          border: 1px solid rgba(52, 211, 153, 0.35); color: #34d399;
          box-shadow: 0 0 18px rgba(16, 185, 129, 0.25);
        }
        .m-brand-txt { display: flex; flex-direction: column; min-width: 0; }
        .m-brand-txt b { font-family: "Orbitron", var(--m-font); font-size: 16px; letter-spacing: 3px; line-height: 1.1; }
        .m-brand-txt small { font-size: 11px; color: var(--m-muted); letter-spacing: 0.3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
        .m-status {
          flex: 0 0 auto; display: inline-flex; align-items: center; gap: 6px; height: 28px; padding: 0 10px;
          border-radius: 999px; font-size: 11px; font-weight: 700; letter-spacing: 1px;
          color: #6ee7b7; background: rgba(16, 185, 129, 0.12); border: 1px solid rgba(16, 185, 129, 0.3);
        }
        .m-status i { width: 7px; height: 7px; border-radius: 50%; background: #10b981; box-shadow: 0 0 8px #10b981; }
        .m-status.off { color: #fca5a5; background: rgba(239, 68, 68, 0.12); border-color: rgba(239, 68, 68, 0.35); }
        .m-status.off i { background: #ef4444; box-shadow: 0 0 8px #ef4444; }
        .m-icon-btn {
          flex: 0 0 44px; width: 44px; height: 44px; display: grid; place-items: center;
          border-radius: 12px; border: 1px solid var(--m-line); background: var(--m-surface); color: var(--m-text); cursor: pointer;
        }
        .m-icon-btn[hidden] { display: none; }
        .m-icon-btn:active, .m-tab:active, .m-qcard:active, .m-acard:active { transform: scale(0.96); }
        .m-icon-btn svg, .m-tab svg { width: 22px; height: 22px; }

        .m-main { flex: 1 1 auto; min-height: 0; position: relative; }
        .m-screen {
          display: none; position: absolute; inset: 0; flex-direction: column;
          overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; -webkit-overflow-scrolling: touch;
          padding: 0 max(16px, var(--m-sar)) 16px max(16px, var(--m-sal));
        }
        html:not([data-mscreen]) #mScreenHome, html[data-mscreen="home"] #mScreenHome,
        html[data-mscreen="chat"] #mScreenChat, html[data-mscreen="apps"] #mScreenApps { display: flex; }

        /* --- Bottom tab bar ------------------------------------------------ */
        .m-tabbar {
          flex: 0 0 auto; display: grid; grid-template-columns: repeat(5, 1fr);
          min-height: var(--m-tab-h); padding: 0 var(--m-sar) var(--m-sab) var(--m-sal); box-sizing: content-box;
          border-top: 1px solid var(--m-line);
          background: rgba(6, 12, 22, 0.88); backdrop-filter: blur(18px) saturate(140%); -webkit-backdrop-filter: blur(18px) saturate(140%);
        }
        :root[data-theme="light"] .m-tabbar { background: rgba(255, 255, 255, 0.9); }
        html.m-kb .m-tabbar { display: none; }
        .m-tab {
          display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 3px;
          min-height: 44px; border: 0; background: none; color: var(--m-dim); font-size: 11px; font-weight: 600; letter-spacing: 0.2px; cursor: pointer; position: relative;
        }
        .m-tab .m-tab-ic { display: grid; place-items: center; width: 52px; height: 30px; border-radius: 999px; transition: background .2s, color .2s; }
        .m-tab[aria-current="page"] { color: var(--m-text); }
        .m-tab[aria-current="page"] .m-tab-ic { background: rgba(16, 185, 129, 0.16); color: #34d399; }

        /* --- Home ---------------------------------------------------------- */
        .m-home { gap: 14px; padding-top: 10px; }
        .m-hero { display: flex; flex-direction: column; align-items: center; gap: 6px; padding-top: 4px; }
        .m-orb {
          --s: clamp(128px, 42vw, 200px); --c1: #34d399; --c2: #22d3ee;
          position: relative; width: var(--s); height: var(--s); padding: 0; border: 0; border-radius: 50%;
          background: none; cursor: pointer; flex: 0 0 auto;
        }
        .m-orb::before {
          content: ""; position: absolute; inset: -14%; border-radius: 50%;
          background: radial-gradient(circle, rgba(34, 211, 238, 0.28) 0%, rgba(16, 185, 129, 0.12) 40%, transparent 68%);
          animation: mGlow 4s ease-in-out infinite;
        }
        .m-orb-ring { position: absolute; border-radius: 50%; pointer-events: none; }
        .m-orb-ring.r1 { inset: 0; border: 1px dashed rgba(34, 211, 238, 0.35); animation: mSpin 24s linear infinite; }
        .m-orb-ring.r2 { inset: 7%; border: 1.5px solid transparent; border-top-color: rgba(52, 211, 153, 0.85); border-right-color: rgba(52, 211, 153, 0.25); animation: mSpin 6s linear infinite; }
        .m-orb-ring.r3 { inset: 16%; border: 1px solid rgba(34, 211, 238, 0.4); animation: mPing 3.2s ease-out infinite; }
        .m-orb-core {
          position: absolute; inset: 19%; border-radius: 50%; overflow: hidden;
          background: radial-gradient(circle at 34% 28%, #d1fae5 0%, #6ee7b7 10%, #10b981 28%, #0891b2 55%, #0c2d4d 80%, #071426 100%);
          box-shadow: 0 0 32px rgba(34, 211, 238, 0.45), 0 0 70px rgba(16, 185, 129, 0.25), inset 0 -12px 28px rgba(0, 0, 0, 0.55), inset 0 6px 16px rgba(255, 255, 255, 0.18);
          animation: mBreath 4s ease-in-out infinite;
        }
        .m-orb-core::before {
          content: ""; position: absolute; inset: -20%;
          background: conic-gradient(from 0deg, transparent 0 60%, rgba(255, 255, 255, 0.28) 75%, transparent 90%);
          animation: mSpin 7s linear infinite; mix-blend-mode: screen;
        }
        .m-orb-core::after {
          content: ""; position: absolute; inset: 0; border-radius: 50%;
          background: repeating-radial-gradient(circle at 50% 50%, transparent 0 9px, rgba(255, 255, 255, 0.06) 10px 11px);
        }
        .m-orb-wave { position: absolute; inset: 0; display: flex; align-items: center; justify-content: center; gap: 4px; opacity: 0; transition: opacity .25s; pointer-events: none; }
        .m-orb-wave i { width: 4px; height: 26%; border-radius: 3px; background: rgba(255, 255, 255, 0.92); box-shadow: 0 0 10px rgba(255, 255, 255, 0.7); animation: mWave 0.9s ease-in-out infinite; }
        .m-orb-wave i:nth-child(2) { animation-delay: -.15s; } .m-orb-wave i:nth-child(3) { animation-delay: -.3s; }
        .m-orb-wave i:nth-child(4) { animation-delay: -.45s; } .m-orb-wave i:nth-child(5) { animation-delay: -.6s; }
        .m-orb[data-state="listening"] .m-orb-wave, .m-orb[data-state="speaking"] .m-orb-wave { opacity: 1; }
        .m-orb[data-state="listening"] .m-orb-ring.r3 { animation-duration: 1.2s; border-color: rgba(34, 211, 238, 0.85); }
        .m-orb[data-state="listening"] .m-orb-core { filter: hue-rotate(-20deg) saturate(1.2); }
        .m-orb[data-state="thinking"] .m-orb-ring.r2 { animation-duration: 1.1s; border-top-color: #a78bfa; }
        .m-orb[data-state="thinking"] .m-orb-core { filter: hue-rotate(60deg); }
        .m-orb[data-state="speaking"] .m-orb-core { animation-duration: 1.2s; }
        .m-orb-state {
          display: inline-flex; align-items: center; gap: 6px; font-size: 11px; font-weight: 700; letter-spacing: 1.6px; text-transform: uppercase; color: var(--m-muted);
        }
        .m-orb-state::before { content: ""; width: 6px; height: 6px; border-radius: 50%; background: #10b981; box-shadow: 0 0 8px #10b981; }
        .m-orb-state[data-state="listening"]::before { background: #22d3ee; box-shadow: 0 0 8px #22d3ee; }
        .m-orb-state[data-state="thinking"]::before { background: #a78bfa; box-shadow: 0 0 8px #a78bfa; }
        .m-orb-state[data-state="speaking"]::before { background: #fbbf24; box-shadow: 0 0 8px #fbbf24; }
        @keyframes mSpin { to { transform: rotate(360deg); } }
        @keyframes mPing { 0% { transform: scale(0.92); opacity: 0.9; } 100% { transform: scale(1.32); opacity: 0; } }
        @keyframes mBreath { 50% { transform: scale(1.035); } }
        @keyframes mGlow { 50% { opacity: 0.6; transform: scale(0.96); } }
        @keyframes mWave { 0%, 100% { transform: scaleY(0.45); } 50% { transform: scaleY(1.25); } }

        .m-hello { text-align: center; }
        .m-hello h1 { margin: 0; font-size: 22px; line-height: 1.25; font-weight: 700; letter-spacing: -0.2px; color: var(--m-text); }
        .m-hello h1 span { background: var(--m-grad); -webkit-background-clip: text; background-clip: text; color: transparent; }
        .m-hello p { margin: 2px 0 0; font-size: 14px; color: var(--m-muted); }

        .m-composer { display: flex; gap: 10px; align-items: center; }
        .m-field {
          flex: 1 1 auto; min-width: 0; display: flex; align-items: center; gap: 4px;
          height: 54px; padding: 0 5px 0 16px; border-radius: 18px;
          background: var(--m-surface); border: 1px solid var(--m-line-2);
          box-shadow: 0 8px 24px rgba(0, 0, 0, 0.25);
        }
        .m-field:focus-within { border-color: rgba(34, 211, 238, 0.7); box-shadow: 0 0 0 3px rgba(34, 211, 238, 0.15); }
        .m-field input {
          flex: 1 1 auto; min-width: 0; height: 100%; border: 0; outline: none; background: transparent;
          color: var(--m-text); font-family: var(--m-font); font-size: 16px !important; padding: 0;
        }
        .m-field input::placeholder, .m-chat-bar textarea::placeholder { color: var(--m-dim); }
        .m-send {
          flex: 0 0 44px; width: 44px; height: 44px; display: grid; place-items: center; border: 0; border-radius: 14px; cursor: pointer;
          background: var(--m-grad); color: #04121a; box-shadow: 0 4px 14px rgba(16, 185, 129, 0.35);
        }
        .m-send svg { width: 20px; height: 20px; }
        .m-send:disabled { opacity: 0.4; box-shadow: none; }
        .m-mic {
          flex: 0 0 56px; width: 56px; height: 56px; display: grid; place-items: center; border-radius: 50%; cursor: pointer;
          border: 1px solid rgba(34, 211, 238, 0.45); color: #a5f3fc;
          background: radial-gradient(circle at 50% 35%, rgba(34, 211, 238, 0.28), rgba(8, 47, 73, 0.9));
          box-shadow: 0 6px 22px rgba(34, 211, 238, 0.25);
        }
        .m-mic svg { width: 24px; height: 24px; }
        .m-mic.on, .m-chat-mic.on { background: #22d3ee; color: #04121a; animation: mMicPulse 1.3s ease-out infinite; }
        @keyframes mMicPulse { 0% { box-shadow: 0 0 0 0 rgba(34, 211, 238, 0.55); } 100% { box-shadow: 0 0 0 16px rgba(34, 211, 238, 0); } }

        .m-sec-head { display: flex; align-items: center; justify-content: space-between; margin-top: 2px; }
        .m-sec-head h2 { margin: 0; font-size: 13px; font-weight: 700; letter-spacing: 0.4px; color: var(--m-muted); text-transform: uppercase; }
        .m-link { border: 0; background: none; color: #34d399; font-size: 13px; font-weight: 600; min-height: 44px; padding: 0 2px; cursor: pointer; }
        .m-quick { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 10px; }
        .m-qcard {
          display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 7px;
          min-height: 82px; padding: 10px 4px; border-radius: 16px; cursor: pointer;
          background: var(--m-surface); border: 1px solid var(--m-line); color: var(--m-text);
          font-size: 12px; font-weight: 600; text-align: center;
        }
        .m-qcard > span:last-child { max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
        .m-ic { display: grid; place-items: center; width: 40px; height: 40px; border-radius: 12px; flex: 0 0 auto; }
        .m-ic svg { width: 22px; height: 22px; }
        .ic-weather { background: rgba(56, 189, 248, 0.15); color: #7dd3fc; }
        .ic-news { background: rgba(248, 113, 113, 0.14); color: #fca5a5; }
        .ic-stocks { background: rgba(52, 211, 153, 0.14); color: #6ee7b7; }
        .ic-skills { background: rgba(250, 204, 21, 0.14); color: #fde047; }
        .ic-quran { background: rgba(212, 175, 55, 0.16); color: #f2d27a; }
        .ic-radio { background: rgba(244, 114, 182, 0.14); color: #f9a8d4; }
        .ic-notes { background: rgba(167, 139, 250, 0.15); color: #c4b5fd; }
        .ic-calc { background: rgba(251, 146, 60, 0.14); color: #fdba74; }
        .ic-maps { background: rgba(34, 211, 238, 0.14); color: #67e8f9; }
        .ic-camera { background: rgba(96, 165, 250, 0.15); color: #93c5fd; }
        .ic-logs { background: rgba(148, 163, 184, 0.15); color: #cbd5e1; }
        .ic-settings { background: rgba(148, 163, 184, 0.15); color: #e2e8f0; }
        .ic-friend { background: rgba(244, 114, 182, 0.16); color: #f9a8d4; }
        :root[data-theme="light"] .m-ic { filter: saturate(1.6) brightness(0.75); }

        /* --- Chat ---------------------------------------------------------- */
        .m-chat { padding: 0; overflow: hidden; }
        .m-media-dock { flex: 0 0 auto; padding: 0 max(12px, var(--m-sar)) 0 max(12px, var(--m-sal)); }
        .m-media-dock > :not([hidden]) { margin: 10px 0 0 !important; border-radius: 14px; }
        .m-media-dock #mediaMenu .media-list { max-height: 32vh; overflow-y: auto; }
        .m-media-dock .media-btn { min-height: 40px; min-width: 44px; }
        .m-msgs {
          flex: 1 1 auto; min-height: 0; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; -webkit-overflow-scrolling: touch;
          display: flex; flex-direction: column; gap: 4px;
          padding: 14px max(14px, var(--m-sar)) 10px max(14px, var(--m-sal));
        }
        .m-chat-empty[hidden] { display: none; }
        .m-chat-empty { margin: auto 0; display: flex; flex-direction: column; align-items: center; gap: 12px; text-align: center; padding: 12px 4px; }
        .m-chat-empty .m-mini-orb { width: 64px; height: 64px; border-radius: 50%; background: radial-gradient(circle at 34% 28%, #d1fae5, #10b981 30%, #0891b2 60%, #0c2d4d); box-shadow: 0 0 30px rgba(34, 211, 238, 0.4); }
        .m-chat-empty h2 { margin: 0; font-size: 18px; }
        .m-chat-empty p { margin: 0; color: var(--m-muted); font-size: 14px; max-width: 300px; }
        .m-sugs { display: flex; flex-wrap: wrap; justify-content: center; gap: 8px; margin-top: 4px; }
        .m-sug {
          min-height: 40px; padding: 8px 14px; border-radius: 999px; border: 1px solid var(--m-line-2);
          background: var(--m-surface); color: var(--m-text); font-size: 13.5px; cursor: pointer; text-align: left;
        }
        .m-msg { display: flex; flex-direction: column; max-width: 86%; margin-top: 8px; }
        .m-msg.user { align-self: flex-end; align-items: flex-end; }
        .m-msg.sara { align-self: flex-start; align-items: flex-start; }
        .m-bubble {
          padding: 10px 14px; border-radius: 18px; font-size: 15px; line-height: 1.5;
          overflow-wrap: anywhere; word-break: break-word; max-width: 100%; box-sizing: border-box;
        }
        .m-msg.user .m-bubble { background: linear-gradient(135deg, #0f9f75, #0e8fa8); color: #f0fdfa; border-bottom-right-radius: 6px; }
        .m-msg.sara .m-bubble { background: var(--m-surface-2); border: 1px solid var(--m-line); color: var(--m-text); border-bottom-left-radius: 6px; }
        .m-msg.err .m-bubble { border-color: rgba(239, 68, 68, 0.45); color: #fecaca; }
        .m-meta { font-size: 11px; color: var(--m-dim); margin: 3px 6px 0; }
        .m-bubble p { margin: 0 0 8px; } .m-bubble p:last-child { margin-bottom: 0; }
        .m-bubble h3, .m-bubble h4 { margin: 4px 0 6px; font-size: 15.5px; }
        .m-bubble ul, .m-bubble ol { margin: 4px 0 8px; padding-left: 20px; }
        .m-bubble li { margin: 2px 0; }
        .m-bubble a { color: #67e8f9; text-decoration: underline; text-underline-offset: 2px; }
        .m-msg.user .m-bubble a { color: #fff; }
        .m-bubble code { font-family: "JetBrains Mono", ui-monospace, Menlo, monospace; font-size: 13px; padding: 1px 6px; border-radius: 6px; background: rgba(0, 0, 0, 0.35); }
        .m-bubble pre {
          flex: none; min-height: 0; max-height: 50vh;
          margin: 6px 0 8px; padding: 10px 12px; border-radius: 12px; background: #020617; border: 1px solid var(--m-line);
          overflow-x: auto; max-width: 100%; white-space: pre; -webkit-overflow-scrolling: touch;
        }
        .m-bubble pre code { padding: 0; background: none; font-size: 12.5px; line-height: 1.5; color: #d1fae5; }
        .m-typing { display: inline-flex; gap: 5px; padding: 4px 2px; }
        .m-typing i { width: 7px; height: 7px; border-radius: 50%; background: var(--m-muted); animation: mDot 1.2s ease-in-out infinite; }
        .m-typing i:nth-child(2) { animation-delay: .15s; } .m-typing i:nth-child(3) { animation-delay: .3s; }
        @keyframes mDot { 0%, 80%, 100% { opacity: .3; transform: translateY(0); } 40% { opacity: 1; transform: translateY(-4px); } }

        .m-chat-bar {
          flex: 0 0 auto; display: flex; align-items: flex-end; gap: 8px;
          padding: 8px max(12px, var(--m-sar)) 10px max(12px, var(--m-sal));
          border-top: 1px solid var(--m-line); background: rgba(5, 11, 20, 0.86);
          backdrop-filter: blur(14px); -webkit-backdrop-filter: blur(14px);
        }
        :root[data-theme="light"] .m-chat-bar { background: rgba(255, 255, 255, 0.9); }
        .m-chat-bar textarea {
          flex: 1 1 auto; min-width: 0; min-height: 44px; max-height: 128px; resize: none; box-sizing: border-box;
          padding: 11px 14px; border-radius: 22px; border: 1px solid var(--m-line-2); background: var(--m-surface);
          color: var(--m-text); font-family: var(--m-font); font-size: 16px !important; line-height: 1.35; outline: none;
        }
        .m-chat-bar textarea:focus { border-color: rgba(34, 211, 238, 0.7); }
        .m-chat-mic {
          flex: 0 0 44px; width: 44px; height: 44px; display: grid; place-items: center; border-radius: 50%; cursor: pointer;
          border: 1px solid rgba(34, 211, 238, 0.4); background: rgba(8, 47, 73, 0.7); color: #a5f3fc;
        }
        .m-chat-mic svg { width: 21px; height: 21px; }
        .m-chat-bar .m-send { border-radius: 50%; }

        /* --- Apps ---------------------------------------------------------- */
        .m-apps { padding-top: 16px; gap: 12px; }
        .m-apps-head h2 { margin: 0; font-size: 22px; font-weight: 700; }
        .m-apps-head p { margin: 2px 0 0; color: var(--m-muted); font-size: 14px; }
        .m-apps-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
        .m-acard {
          display: flex; align-items: center; gap: 12px; min-height: 68px; padding: 12px; border-radius: 16px; cursor: pointer; text-align: left;
          background: var(--m-surface); border: 1px solid var(--m-line); color: var(--m-text);
        }
        .m-acard .m-atxt { display: flex; flex-direction: column; min-width: 0; }
        .m-acard b { font-size: 14.5px; font-weight: 650; }
        .m-acard small { font-size: 12px; line-height: 1.3; color: var(--m-muted); display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
        .m-acard b { line-height: 1.25; }

        /* --- Full-screen sheets (Settings, News, Camera, Logs) --------------- */
        .m-sheet:not([hidden]) {
          display: flex; flex-direction: column; position: fixed; left: 0; right: 0; top: var(--m-vvt, 0px); z-index: 1055;
          height: 100vh; height: 100dvh; height: var(--m-vvh, 100dvh);
          background: var(--m-bg); color: var(--m-text); font-family: var(--m-font);
          animation: mSheetIn .22s ease-out;
        }
        @keyframes mSheetIn { from { transform: translateY(16px); opacity: 0; } to { transform: none; opacity: 1; } }
        .m-sheet-head {
          flex: 0 0 auto; display: flex; align-items: center; gap: 8px; min-height: var(--m-top-h); box-sizing: content-box;
          padding: var(--m-sat) max(12px, var(--m-sar)) 0 max(8px, var(--m-sal)); border-bottom: 1px solid var(--m-line);
        }
        .m-sheet-head h2 { margin: 0; font-size: 17px; font-weight: 700; flex: 1; min-width: 0; }
        .m-back {
          flex: 0 0 44px; width: 44px; height: 44px; display: grid; place-items: center; border: 0; border-radius: 12px;
          background: none; color: var(--m-text); cursor: pointer;
        }
        .m-back svg { width: 24px; height: 24px; }
        .m-sheet-body {
          flex: 1 1 auto; min-height: 0; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; -webkit-overflow-scrolling: touch;
          padding: 14px max(16px, var(--m-sar)) calc(20px + var(--m-sab)) max(16px, var(--m-sal));
        }
        .m-sheet-body h3 { margin: 18px 0 8px; font-size: 12px; font-weight: 700; letter-spacing: 0.8px; text-transform: uppercase; color: var(--m-muted); }
        .m-sheet-body h3:first-child { margin-top: 0; }
        .m-set-row {
          display: flex; align-items: center; gap: 12px; width: 100%; min-height: 54px; padding: 0 14px; margin-bottom: 8px; box-sizing: border-box;
          border-radius: 14px; border: 1px solid var(--m-line); background: var(--m-surface); color: var(--m-text);
          font-size: 15px; text-align: left; text-decoration: none; cursor: pointer;
        }
        .m-set-row svg { width: 20px; height: 20px; color: var(--m-muted); flex: 0 0 auto; }
        .m-set-row.danger { color: #fca5a5; }
        /* Desktop toolbar, moved in here: a tidy 2-column list with labels. */
        #mSheetSettings .header-actions {
          display: grid !important; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; padding: 0; border: 0; background: none;
          margin: 0; box-shadow: none; position: static; transform: none;
        }
        #mSheetSettings .header-actions .btn {
          display: flex !important; align-items: center; justify-content: flex-start; gap: 10px;
          min-height: 52px; height: auto !important; padding: 8px 12px !important; margin: 0;
          border-radius: 14px !important; border: 1px solid var(--m-line) !important; background: var(--m-surface) !important;
          font-size: 17px !important; text-align: left; white-space: normal; letter-spacing: 0 !important; text-transform: none !important;
        }
        #mSheetSettings .header-actions .btn[data-mlabel]::after {
          content: attr(data-mlabel); font-family: var(--m-font); font-size: 13.5px; font-weight: 600; letter-spacing: 0; color: var(--m-text);
        }
        #mSheetSettings .header-actions #autoMicToggle, #mSheetSettings .header-actions #skillsBtn { font-size: 13px !important; font-weight: 700; }
        #mSheetSettings .header-actions #autoMicToggle { grid-column: 1 / -1; justify-content: center; }
        #mSheetSettings .control-group { margin: 0 0 12px; }
        #mSheetSettings .control-group label { display: block; font-size: 13px; color: var(--m-muted); margin-bottom: 6px; letter-spacing: 0.2px; text-transform: none; font-family: var(--m-font); }
        #mSheetSettings select {
          width: 100%; min-height: 50px; border-radius: 14px; border: 1px solid var(--m-line-2); background-color: var(--m-surface);
          color: var(--m-text); font-family: var(--m-font); padding: 0 14px;
        }
        /* News sheet */
        #mSheetNews .news-group { margin: 0; display: flex; flex-direction: column; gap: 10px; }
        #mSheetNews .news-head label { font-family: var(--m-font); font-size: 13px; letter-spacing: 0.3px; }
        #mSheetNews .news-list { max-height: none !important; overflow: visible !important; }
        #mSheetNews .news-item a { padding: 12px 14px; border-radius: 14px; background: var(--m-surface); border: 1px solid var(--m-line); }
        #mSheetNews .news-title { font-family: var(--m-font); font-size: 15px; line-height: 1.4; }
        #mSheetNews .news-tabs button { min-height: 40px; min-width: 52px; }
        /* Camera & Vision sheet: the original feed panel fills the screen. */
        #mSheetCamera .m-sheet-body { display: flex; flex-direction: column; gap: 12px; padding-top: 10px; }
        #mSheetCamera .detect-box { order: 2; }
        #mSheetLogs .log-panel > .panel-title { display: none; }
        #mSheetCamera .feed-panel { order: 1; padding: 12px !important; margin: 0; display: flex; flex-direction: column; flex: 1 0 auto; min-height: 0; }
        #mSheetCamera .feed-panel .video-wrap { height: auto !important; min-height: 0 !important; aspect-ratio: 3 / 4; max-height: 62vh; flex: 0 0 auto; }
        #mSheetCamera .detect-box { margin: 0; }
        #mSheetLogs .log-panel { padding: 12px !important; margin: 0; }
        #mSheetLogs #logs, #mSheetLogs .be-logs { max-height: 40vh; }

        /* --- Tool windows (Quran, Radio, Skills, Notebook, Calculator) ------ */
        .tool-win:not(.maps-win):not(.friend-win) {
          inset: 0 !important; top: 0 !important; left: 0 !important; right: 0 !important; bottom: 0 !important;
          width: auto !important; height: auto !important; max-width: none !important; max-height: none !important;
          border-radius: 0 !important; border: 0 !important; transform: none !important;
          padding: 0 var(--m-sar) var(--m-sab) var(--m-sal); overflow-y: auto; box-sizing: border-box;
          background: #070d19 !important; color-scheme: dark;   /* their own dark design, as on desktop in both themes */
        }
        .tool-win .tw-head { min-height: 56px; padding-top: max(6px, var(--m-sat)) !important; cursor: default; box-sizing: border-box; }
        .tool-win .tw-x, .tool-win .tw-btn { min-width: 44px; min-height: 44px; font-size: 22px; display: inline-grid; place-items: center; }
        .skills-win .sk-grid { grid-template-columns: minmax(0, 1fr); }
        .skills-win .sk-card { min-width: 0; overflow-wrap: anywhere; }
        .skills-win .sk-ex > * { max-width: 100%; white-space: normal; text-align: left; }
        .calc-win .calc-keys { gap: 10px; padding: 14px; }
        .calc-win .calc-keys button { min-height: 60px; font-size: 20px; border-radius: 16px; }
        .calc-win .calc-out { font-size: 40px; }

        /* --- Maps: full screen with back + locate controls ------------------- */
        .maps-win .mp-back {
          display: grid; place-items: center; flex: 0 0 44px; width: 44px; height: 44px; margin-left: -6px;
          border: 0; border-radius: 12px; background: none; color: #e2e8f0; cursor: pointer;
        }
        .maps-win .mp-back svg { width: 24px; height: 24px; }
        .maps-win { background: #070d19 !important; backdrop-filter: none !important; -webkit-backdrop-filter: none !important; border: 0 !important; }
        .maps-win .mp-chip, .maps-win .mp-note, .maps-win .mp-field input, .maps-win .mp-status, .maps-win .mp-go { font-family: var(--m-font); }
        .maps-win .mp-note { font-size: 12px; }
        .maps-win .tw-head { min-height: 56px; box-sizing: border-box; cursor: default; padding-left: max(10px, var(--m-sal)); padding-right: max(12px, var(--m-sar)); }
        .maps-win .tw-head .tw-title { font-family: var(--m-font); font-size: 16px; letter-spacing: 0.2px; }
        .maps-win .tw-head .tw-x, .maps-win #mpClose { display: none !important; }
        .maps-win #mpFull { min-width: 44px; height: 44px; }
        .maps-win .mp-locfab {
          display: grid; place-items: center; position: absolute; right: 12px; bottom: 14px; z-index: 500;
          width: 48px; height: 48px; border-radius: 50%; border: 1px solid rgba(148, 163, 184, 0.3); cursor: pointer;
          background: rgba(10, 16, 32, 0.92); color: #67e8f9; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.45);
        }
        .maps-win .mp-locfab svg { width: 22px; height: 22px; }
        .maps-win .mp-trip { font-family: var(--m-font); font-size: 15px; }
        .maps-win .mp-route { font-family: var(--m-font); min-height: 44px; }
        .maps-win .mp-actions button { font-family: var(--m-font); font-size: 14px; border-radius: 14px; min-height: 48px; }

        /* --- Transient UI -------------------------------------------------- */
        /* The Home greeting already welcomes the user; the banner would cover the orb. */
        .welcome-toast { display: none !important; }
        /* The floating cloud notice covered the composer; its text is shown in Settings instead. */
        #saraCloudNote { display: none !important; }
        .m-note-card { padding: 12px 14px; border-radius: 14px; font-size: 13.5px; line-height: 1.45; color: var(--m-muted); background: rgba(34, 211, 238, 0.07); border: 1px solid rgba(34, 211, 238, 0.25); }
        .m-note-card[hidden] { display: none; }
        .m-note-card b { color: var(--m-text); }
        .hdr-tip { display: none !important; }
        .qr-mini { left: 12px !important; right: 12px !important; width: auto !important; bottom: calc(var(--m-tab-h) + var(--m-sab) + 10px) !important; }
        .m-toast:not([hidden]) {
          display: block; position: fixed; z-index: 2100; left: 16px; right: 16px; top: calc(var(--m-sat) + var(--m-top-h) + 10px);
          padding: 12px 14px; border-radius: 14px; font-family: var(--m-font); font-size: 14px; line-height: 1.4;
          background: rgba(30, 41, 59, 0.97); color: #f1f5f9; border: 1px solid rgba(251, 191, 36, 0.45); box-shadow: 0 10px 30px rgba(0, 0, 0, 0.45);
        }
        .voice-overlay .btn { min-height: 48px; }

        /* --- Light theme (Settings → Theme): the shell, sheets and Maps follow it --- */
        :root[data-theme="light"] #mApp {
          background: radial-gradient(120% 60% at 50% -10%, rgba(16, 185, 129, 0.12), transparent 60%),
                      radial-gradient(90% 50% at 100% 100%, rgba(34, 211, 238, 0.08), transparent 60%), var(--m-bg);
        }
        :root[data-theme="light"] .m-status { color: #047857; background: rgba(16, 185, 129, 0.12); border-color: rgba(4, 120, 87, 0.35); }
        :root[data-theme="light"] .m-status.off { color: #b91c1c; }
        :root[data-theme="light"] .m-logo { color: #059669; }
        :root[data-theme="light"] .m-link { color: #047857; }
        :root[data-theme="light"] .m-field, :root[data-theme="light"] .m-qcard, :root[data-theme="light"] .m-acard { box-shadow: 0 4px 14px rgba(15, 23, 42, 0.06); }
        :root[data-theme="light"] .m-mic, :root[data-theme="light"] .m-chat-mic {
          background: #e0f7fb; color: #0e7490; border-color: rgba(14, 116, 144, 0.35); box-shadow: 0 4px 14px rgba(14, 116, 144, 0.15);
        }
        :root[data-theme="light"] .m-mic.on, :root[data-theme="light"] .m-chat-mic.on { background: #22d3ee; color: #04121a; }
        :root[data-theme="light"] .m-tab[aria-current="page"] .m-tab-ic { color: #047857; }
        :root[data-theme="light"] .m-msg.sara .m-bubble { box-shadow: 0 2px 10px rgba(15, 23, 42, 0.06); }
        :root[data-theme="light"] .m-msg.err .m-bubble { color: #b91c1c; }
        :root[data-theme="light"] .m-bubble code { background: rgba(15, 23, 42, 0.08); color: #0f172a; }
        :root[data-theme="light"] .m-bubble pre code { background: none; color: #d1fae5; }
        :root[data-theme="light"] .m-bubble a { color: #0e7490; }
        :root[data-theme="light"] .m-msg.user .m-bubble a { color: #fff; }
        :root[data-theme="light"] .m-set-row.danger { color: #b91c1c; }
        :root[data-theme="light"] .m-note-card { color: #334155; background: rgba(14, 116, 144, 0.07); border-color: rgba(14, 116, 144, 0.25); }
        :root[data-theme="light"] #mSheetSettings .header-actions #autoMicToggle,
        :root[data-theme="light"] #mSheetSettings .header-actions #skillsBtn { color: #047857 !important; }
        :root[data-theme="light"] .m-toast:not([hidden]) { background: #fff7ed; color: #7c2d12; border-color: rgba(234, 88, 12, 0.4); }
        /* Maps */
        :root[data-theme="light"] .maps-win { background: #f4f7fb !important; color: #0f172a; }
        :root[data-theme="light"] .maps-win .tw-head { border-color: rgba(15, 23, 42, 0.1); }
        :root[data-theme="light"] .maps-win .tw-title, :root[data-theme="light"] .maps-win .mp-back { color: #0f172a; }
        :root[data-theme="light"] .maps-win .mp-icon { color: #334155; border-color: rgba(15, 23, 42, 0.18); }
        :root[data-theme="light"] .maps-win .mp-status { color: #475569; }
        :root[data-theme="light"] .maps-win .mp-status.ok { color: #047857; }
        :root[data-theme="light"] .maps-win .mp-field { background: #fff !important; border-color: rgba(15, 23, 42, 0.16); }
        :root[data-theme="light"] .maps-win .mp-field b { color: #64748b; }
        :root[data-theme="light"] .maps-win .mp-field input { color: #0f172a; }
        :root[data-theme="light"] .maps-win .mp-chip { background: #fff; color: #334155; border-color: rgba(15, 23, 42, 0.16); }
        :root[data-theme="light"] .maps-win .mp-chip.on { background: #cffafe; color: #0e7490; border-color: #0891b2; }
        :root[data-theme="light"] .maps-win .mp-info { background: #fff; border-color: rgba(15, 23, 42, 0.1); box-shadow: 0 -10px 30px rgba(15, 23, 42, 0.12); }
        :root[data-theme="light"] .maps-win .mp-trip { color: #0f172a; }
        :root[data-theme="light"] .maps-win .mp-trip small, :root[data-theme="light"] .maps-win .mp-note { color: #475569; }
        :root[data-theme="light"] .maps-win .mp-route { background: #f8fafc; color: #334155; border-color: rgba(15, 23, 42, 0.14); }
        :root[data-theme="light"] .maps-win .mp-route.on { background: #ecfeff; color: #0f172a; border-color: #0891b2; }
        :root[data-theme="light"] .maps-win .mp-route b { color: #0e7490; }
        :root[data-theme="light"] .maps-win .mp-actions button { background: #fff; color: #0f172a; border-color: rgba(15, 23, 42, 0.18); }
        :root[data-theme="light"] .maps-win .mp-actions .mp-primary { color: #04121a; border: 0; background: linear-gradient(135deg, #10b981, #22d3ee); }
        :root[data-theme="light"] .maps-win .mp-locfab { background: #fff; color: #0e7490; border-color: rgba(15, 23, 42, 0.16); box-shadow: 0 6px 18px rgba(15, 23, 42, 0.18); }
        :root[data-theme="light"] .maps-win #mpGo { box-shadow: -14px 0 12px 2px rgba(244, 247, 251, 0.95); }
        :root:not([data-theme="light"]) .maps-win #mpGo { box-shadow: -14px 0 12px 2px rgba(7, 13, 25, 0.95); }
        :root[data-theme="light"] .maps-win .mp-x, :root[data-theme="light"] .maps-win .mp-fbtn { color: #475569; }
        :root[data-theme="light"] .maps-win #mpLocate { color: #2563eb; }
        :root[data-theme="light"] .maps-win .mp-fbtn.on { color: #04121a; }
        :root[data-theme="light"] .maps-win .mp-swap { background: #fff; color: #334155; border-color: rgba(15, 23, 42, 0.18); }
        :root[data-theme="light"] .maps-win #mpForm .mp-field input.is-here { color: #1d4ed8; }
        :root[data-theme="light"] .maps-win .mp-locbar { color: #1e40af; background: #eff6ff; border-color: rgba(37, 99, 235, 0.25); }
        :root[data-theme="light"] .maps-win .mp-locbar.warn { color: #92400e; background: #fffbeb; border-color: rgba(217, 119, 6, 0.3); }
        :root[data-theme="light"] .maps-win .mp-locbar.err, :root[data-theme="light"] .maps-win .mp-locbar.denied { color: #b91c1c; background: #fef2f2; border-color: rgba(220, 38, 38, 0.3); }
        :root[data-theme="light"] .maps-win .mp-actions { background: #fff !important; border-color: rgba(15, 23, 42, 0.1) !important; }
      }

      /* Portrait phones: map controls in a compact stack over the map. */
      @media (max-width: 767px) and (min-height: 501px) {
        .maps-win .mp-form { padding: 10px max(12px, var(--m-sar)) 8px max(12px, var(--m-sal)); gap: 8px; }
        .maps-win .mp-field { border-radius: 14px; }
        :root:not([data-theme="light"]) .maps-win .mp-field { background: rgba(15, 23, 42, 0.85); }
        .maps-win .mp-field input { height: 46px; font-size: 16px !important; }
        .maps-win .mp-go { border-radius: 14px; min-width: 64px; }
        .maps-win .mp-row { padding-left: max(12px, var(--m-sal)); padding-right: max(12px, var(--m-sar)); }
        .maps-win .mp-info {
          max-height: 46%; border-radius: 20px 20px 0 0; margin-top: -16px; position: relative; z-index: 600;
          padding: 14px max(14px, var(--m-sar)) max(14px, var(--m-sab)) max(14px, var(--m-sal));
          box-shadow: 0 -10px 30px rgba(0, 0, 0, 0.45);
        }
        .maps-win .mp-info::before { content: ""; display: block; width: 40px; height: 4px; border-radius: 4px; background: rgba(148, 163, 184, 0.35); margin: -4px auto 10px; }
        .maps-win .mp-locfab { bottom: 28px; }
        .maps-win .mp-actions { flex-wrap: nowrap; }
        .maps-win .mp-actions button { flex: 1 1 0; }
        .maps-win .mp-actions .mp-primary { flex: 1.4 1 0; }
      }

      /* Landscape phones: two-column home, slimmer bars. */
      @media (orientation: landscape) and (max-width: 1000px) and (max-height: 500px) {
        :root { --m-top-h: 48px; --m-tab-h: 50px; }
        .m-tab { flex-direction: row; gap: 6px; font-size: 12px; }
        .m-tab .m-tab-ic { width: 40px; height: 28px; }
        .m-home {
          display: none; grid-template-columns: minmax(0, 38%) minmax(0, 1fr); grid-auto-rows: min-content;
          column-gap: 20px; row-gap: 10px; align-content: start; padding-top: 10px;
        }
        html:not([data-mscreen]) #mScreenHome, html[data-mscreen="home"] #mScreenHome { display: grid; }
        .m-hero { grid-column: 1; grid-row: 1 / span 4; align-self: center; }
        .m-orb { --s: clamp(110px, 24vw, 170px); }
        .m-home > :not(.m-hero) { grid-column: 2; }
        .m-hello { text-align: left; }
        .m-hello h1 { font-size: 19px; }
        .m-qcard { min-height: 64px; padding: 6px 4px; gap: 4px; }
        .m-ic { width: 32px; height: 32px; } .m-ic svg { width: 19px; height: 19px; }
        .m-field { height: 48px; } .m-mic { width: 48px; height: 48px; flex-basis: 48px; }
        .m-apps-grid { grid-template-columns: repeat(3, minmax(0, 1fr)); }
        .m-msg { max-width: 72%; }
      }


      /* ===================================================================== */
      /* SARA Friend (companion) and the Smart Camera workspace.               */
      /* Both are hidden until opened, so the dashboard layout is unchanged.   */
      /* ===================================================================== */
      .friend-win {
        --fr-bg: #080d1d; --fr-surface: rgba(255, 255, 255, 0.05); --fr-surface-2: #121a33; --fr-hover: rgba(255, 255, 255, 0.08);
        --fr-line: rgba(148, 163, 214, 0.14); --fr-text: #eef1fb; --fr-muted: #8b96b8;
        --fr-accent: #8b5cf6; --fr-accent-2: #6366f1; --fr-cyan: #22d3ee; --fr-ok: #34d399; --fr-warn: #fbbf24; --fr-bad: #f87171;
        --fr-user: #4f46e5; --fr-shadow: 0 30px 80px rgba(2, 6, 23, 0.55);
        --fr-font: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans", "Noto Nastaliq Urdu", Arial, sans-serif;
        width: min(880px, calc(100vw - 48px)); height: min(740px, calc(100vh - 96px)); top: 72px; left: calc(50% - min(440px, 50vw - 24px));
        background: radial-gradient(70% 50% at 50% 38%, rgba(99, 102, 241, 0.13), transparent 70%), var(--fr-bg) !important;
        border: 1px solid var(--fr-line) !important; border-radius: 26px !important; box-shadow: var(--fr-shadow) !important;
        color: var(--fr-text); font-family: var(--fr-font); overflow: hidden; display: flex; flex-direction: column;
      }
      :root[data-theme="light"] .friend-win {
        --fr-bg: #f6f7fc; --fr-surface: rgba(15, 23, 42, 0.045); --fr-surface-2: #ffffff; --fr-hover: rgba(15, 23, 42, 0.07);
        --fr-line: rgba(15, 23, 42, 0.10); --fr-text: #141a33; --fr-muted: #5d6582;
        --fr-accent: #7c3aed; --fr-accent-2: #4f46e5; --fr-cyan: #0891b2; --fr-user: #4f46e5; --fr-shadow: 0 30px 70px rgba(15, 23, 42, 0.16);
        background: radial-gradient(70% 50% at 50% 38%, rgba(99, 102, 241, 0.10), transparent 70%), var(--fr-bg) !important;
      }
      .friend-win button, .friend-win select, .friend-win input, .friend-win textarea { font-family: var(--fr-font); }
      .friend-win :focus-visible { outline: 2px solid var(--fr-cyan); outline-offset: 2px; }
      .friend-win svg { flex: 0 0 auto; }
      .friend-win.fr-max { top: 12px !important; left: 12px !important; right: 12px !important; width: calc(100vw - 24px) !important; height: calc(100vh - 24px) !important; height: calc(100dvh - 24px) !important; }
      /* header: brand, connection dot, one options menu, window buttons */
      .fr-head { gap: 8px; cursor: move; padding: 12px 12px 6px 18px !important; border: 0 !important; background: transparent !important; min-height: 56px; box-sizing: border-box; }
      .fr-brand { width: 22px; height: 22px; flex: 0 0 auto; border-radius: 50%;
        background: radial-gradient(circle at 35% 30%, #e0e7ff 0%, #a5b4fc 20%, #8b5cf6 55%, #312e81 100%); box-shadow: 0 0 12px rgba(139, 92, 246, 0.5); }
      .fr-title { display: flex; align-items: center; gap: 10px; flex: 1; min-width: 0; }
      .fr-title b { font-size: 15px; font-weight: 650; letter-spacing: 1.2px; color: var(--fr-text); }
      .fr-online { display: inline-flex; align-items: center; gap: 6px; font-size: 12px; color: var(--fr-muted); white-space: nowrap; }
      .fr-online i { width: 7px; height: 7px; border-radius: 50%; background: var(--fr-ok); box-shadow: 0 0 0 3px rgba(52, 211, 153, 0.16); }
      .fr-online[data-on="0"] i { background: var(--fr-bad); box-shadow: 0 0 0 3px rgba(248, 113, 113, 0.16); }
      .fr-online[data-on="setup"] i { background: var(--fr-warn); box-shadow: 0 0 0 3px rgba(251, 191, 36, 0.16); }
      .fr-sub[hidden] { display: none; }
      .cam-open #saraCloudNote { display: none !important; }
      .fr-ibtn { display: inline-grid; place-items: center; width: 38px; height: 38px; padding: 0; border-radius: 12px; border: 0;
        background: transparent; color: var(--fr-muted); cursor: pointer; flex: 0 0 auto; }
      .fr-ibtn:hover { background: var(--fr-hover); color: var(--fr-text); }
      .fr-ibtn svg { width: 19px; height: 19px; }
      .fr-ibtn[aria-expanded="true"] { background: var(--fr-hover); color: var(--fr-text); }
      .fr-winbtns { display: inline-flex; gap: 0; }
      .fr-wb { width: 34px; }
      .friend-win .tw-x { margin-left: 0; font-size: inherit; padding: 0; }
      .friend-win .tw-x:hover { color: var(--fr-bad); }
      .fr-back { display: none; }
      /* options menu */
      .fr-more-wrap { position: relative; flex: 0 0 auto; }
      .fr-more { position: absolute; top: calc(100% + 8px); right: 0; z-index: 8; width: 288px; max-height: min(70vh, 560px); overflow-y: auto; padding: 8px; box-sizing: border-box;
        border-radius: 18px; border: 1px solid var(--fr-line); background: var(--fr-surface-2); box-shadow: 0 22px 50px rgba(2, 6, 23, 0.45); }
      .fr-more[hidden] { display: none; }
      .fr-more hr { border: 0; border-top: 1px solid var(--fr-line); margin: 6px 4px; }
      .fr-seg { display: grid; grid-template-columns: 1fr 1fr; gap: 4px; padding: 4px; margin-bottom: 6px; border-radius: 12px; background: var(--fr-surface); }
      .fr-seg button { display: inline-flex; align-items: center; justify-content: center; gap: 7px; min-height: 38px; border: 0; border-radius: 9px; background: transparent; color: var(--fr-muted); font-size: 13.5px; font-weight: 600; cursor: pointer; }
      .fr-seg button svg { width: 17px; height: 17px; }
      .fr-seg button[aria-checked="true"] { background: var(--fr-surface-2); color: var(--fr-text); box-shadow: 0 1px 4px rgba(2, 6, 23, 0.25); }
      .fr-mi { display: flex; align-items: center; gap: 12px; width: 100%; min-height: 48px; padding: 6px 10px; border: 0; border-radius: 12px; background: transparent; color: var(--fr-text); text-align: left; cursor: pointer; box-sizing: border-box; }
      .fr-mi:hover { background: var(--fr-hover); }
      .fr-mi > svg { width: 19px; height: 19px; color: var(--fr-muted); }
      .fr-mi > span { display: flex; flex-direction: column; flex: 1; min-width: 0; line-height: 1.3; }
      .fr-mi b { font-size: 13.5px; font-weight: 600; } .fr-mi small { font-size: 11.5px; color: var(--fr-muted); }
      .fr-switch { position: relative; width: 36px; height: 21px; flex: 0 0 auto; border-radius: 11px; background: var(--fr-line); transition: background .2s; }
      .fr-switch::after { content: ""; position: absolute; top: 2.5px; left: 2.5px; width: 16px; height: 16px; border-radius: 50%; background: #fff; transition: transform .2s; box-shadow: 0 1px 3px rgba(0, 0, 0, .3); }
      .fr-sw[aria-pressed="true"] .fr-switch { background: var(--fr-accent-2); }
      .fr-sw[aria-pressed="true"] .fr-switch::after { transform: translateX(15px); }
      #frSpkMute[aria-pressed="true"] .fr-switch, #frMicMute[aria-pressed="true"] .fr-switch { background: var(--fr-bad); }
      .fr-mi-lang { cursor: default; }
      .friend-win .fr-lang { width: auto !important; flex: 0 0 auto; max-width: 112px; }
      .fr-lang { height: 34px; border-radius: 10px; border: 1px solid var(--fr-line); background: var(--fr-surface); color: var(--fr-text); padding: 0 8px; font-size: 13px; }
      .fr-lang option { background: var(--fr-surface-2); color: var(--fr-text); }
      .fr-count { min-width: 20px; height: 20px; padding: 0 6px; box-sizing: border-box; border-radius: 10px; background: var(--fr-accent-2); color: #fff; font-size: 11px; line-height: 20px; text-align: center; }
      .fr-count[hidden] { display: none; }
      /* minimized pill: Friend keeps the audio */
      .fr-mini { display: none; }
      .friend-win.fr-minimized { top: auto !important; left: auto !important; right: 20px !important; bottom: 20px !important; width: 240px !important; height: auto !important; border-radius: 999px !important; }
      .friend-win.fr-minimized > :not(.fr-mini) { display: none !important; }
      .friend-win.fr-minimized .fr-mini { display: flex; align-items: center; gap: 10px; width: 100%; padding: 8px 14px 8px 8px; border: 0; background: transparent; color: var(--fr-text); cursor: pointer; text-align: left; }
      .fr-mini svg { width: 18px; height: 18px; color: var(--fr-muted); margin-left: auto; }
      .fr-mini-orb { width: 38px; height: 38px; border-radius: 50%; flex: 0 0 auto; background: radial-gradient(circle at 35% 30%, #e0e7ff 0%, #a5b4fc 18%, #8b5cf6 50%, #312e81 100%); box-shadow: 0 0 16px rgba(139, 92, 246, 0.5); animation: frBreath 4s ease-in-out infinite; }
      .friend-win[data-state="listening"] .fr-mini-orb { box-shadow: 0 0 18px rgba(34, 211, 238, 0.7); animation-duration: 1.2s; }
      .friend-win[data-state="speaking"] .fr-mini-orb { animation-duration: .9s; }
      .fr-mini-text { display: flex; flex-direction: column; line-height: 1.25; min-width: 0; }
      .fr-mini-text b { font-size: 13.5px; letter-spacing: 1px; } .fr-mini-text small { font-size: 12px; color: var(--fr-muted); }
      /* body */
      .fr-body { position: relative; flex: 1; min-height: 0; display: flex; flex-direction: column; }
      .fr-stage { flex: 1 1 auto; min-height: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 14px; padding: 8px 24px; text-align: center; }
      /* the fluid orb */
      .fr-orb { --s: clamp(170px, 34vh, 260px); --lvl: 0; position: relative; flex: 0 0 auto; width: var(--s); height: var(--s); border: 0; padding: 0; border-radius: 50%; background: none; cursor: pointer;
        transform: scale(calc(1 + var(--lvl) * 0.09)); transition: transform .1s ease-out; -webkit-tap-highlight-color: transparent; }
      .fr-halo { position: absolute; inset: -22%; border-radius: 50%; pointer-events: none;
        background: radial-gradient(circle, rgba(139, 92, 246, 0.32) 0%, rgba(99, 102, 241, 0.12) 40%, transparent 68%); opacity: calc(0.6 + var(--lvl) * 0.8); transition: opacity .2s; }
      .fr-ring { position: absolute; border-radius: 50%; pointer-events: none; opacity: 0; transition: opacity .3s; }
      .fr-ring.r1 { inset: -4%; border: 1.5px solid transparent; border-top-color: rgba(34, 211, 238, 0.85); border-right-color: rgba(139, 92, 246, 0.35); animation: frSpin 1.2s linear infinite; }
      .fr-ring.r2 { inset: 0; border: 1.5px solid rgba(34, 211, 238, 0.55); animation: frPing 1.4s ease-out infinite; }
      .fr-orb[data-state="thinking"] .fr-ring.r1, .fr-orb[data-state="listening"] .fr-ring.r2 { opacity: 1; }
      .fr-core { position: absolute; inset: 6%; border-radius: 50%; overflow: hidden; isolation: isolate;
        background: radial-gradient(circle at 50% 55%, #4c1d95 0%, #1e1b4b 75%);
        box-shadow: 0 0 60px rgba(139, 92, 246, 0.40), inset 0 -18px 40px rgba(2, 6, 23, 0.55), inset 0 10px 30px rgba(224, 231, 255, 0.18);
        animation: frBreath 6s ease-in-out infinite; transition: filter .5s; }
      .fr-blob { position: absolute; border-radius: 50%; filter: blur(18px); mix-blend-mode: screen; opacity: .9; }
      .fr-blob.b1 { width: 75%; height: 75%; left: -8%; top: -6%; background: radial-gradient(circle, #a78bfa 0%, rgba(167, 139, 250, 0) 70%); animation: frDrift1 9s ease-in-out infinite; }
      .fr-blob.b2 { width: 70%; height: 70%; right: -12%; bottom: -10%; background: radial-gradient(circle, #6366f1 0%, rgba(99, 102, 241, 0) 70%); animation: frDrift2 11s ease-in-out infinite; }
      .fr-blob.b3 { width: 55%; height: 55%; left: 26%; top: 30%; background: radial-gradient(circle, #22d3ee 0%, rgba(34, 211, 238, 0) 70%); opacity: .55; animation: frDrift3 7s ease-in-out infinite; }
      .fr-core-glow { position: absolute; inset: 0; border-radius: 50%; background: radial-gradient(circle at 34% 26%, rgba(255, 255, 255, 0.55) 0%, rgba(255, 255, 255, 0) 32%); }
      .fr-wave { display: none; }
      .fr-orb[data-state="listening"] .fr-core { filter: hue-rotate(-50deg) saturate(1.2); }
      .fr-orb[data-state="listening"] .fr-halo { background: radial-gradient(circle, rgba(34, 211, 238, 0.30) 0%, rgba(34, 211, 238, 0.08) 45%, transparent 68%); }
      .fr-orb[data-state="thinking"] .fr-blob { animation-duration: 2.2s, 2.2s; }
      .fr-orb[data-state="thinking"] .fr-core { filter: saturate(1.25) brightness(1.08); }
      .fr-orb[data-state="speaking"] .fr-blob { animation-duration: 3s; }
      .fr-orb[data-muted="1"] .fr-core { filter: grayscale(.85) brightness(.7); }
      .fr-orb[data-muted="1"] .fr-blob { animation-play-state: paused; }
      @keyframes frSpin { to { transform: rotate(360deg); } }
      @keyframes frPing { 0% { transform: scale(.98); opacity: .9; } 100% { transform: scale(1.22); opacity: 0; } }
      @keyframes frBreath { 50% { transform: scale(1.035); } }
      @keyframes frDrift1 { 0%, 100% { transform: translate(0, 0) scale(1); } 33% { transform: translate(18%, 10%) scale(1.1); } 66% { transform: translate(6%, 22%) scale(.92); } }
      @keyframes frDrift2 { 0%, 100% { transform: translate(0, 0) scale(1); } 40% { transform: translate(-20%, -14%) scale(1.12); } 70% { transform: translate(-8%, 6%) scale(.95); } }
      @keyframes frDrift3 { 0%, 100% { transform: translate(0, 0); } 50% { transform: translate(-22%, -18%) scale(1.2); } }
      @keyframes frWave { 0%, 100% { transform: scaleY(.45); } 50% { transform: scaleY(1.3); } }
      .fr-viz { display: flex; align-items: center; justify-content: center; gap: 3px; height: 28px; width: min(220px, 70%); opacity: 0; transition: opacity .3s; }
      .fr-viz i { flex: 1 1 0; max-width: 4px; min-height: 3px; height: 3px; border-radius: 3px; background: linear-gradient(180deg, var(--fr-cyan), var(--fr-accent)); transition: height .08s linear; }
      .friend-win[data-state="listening"] .fr-viz, .friend-win[data-state="speaking"] .fr-viz { opacity: .95; }
      .fr-state { display: flex; flex-direction: column; align-items: center; gap: 3px; min-width: 0; }
      .fr-state b { font-size: 19px; font-weight: 600; color: var(--fr-text); letter-spacing: .1px; }
      .fr-state small { font-size: 13.5px; color: var(--fr-muted); }
      .fr-caption { width: min(560px, 100%); max-height: 5.2em; overflow-y: auto; scrollbar-width: none; }
      .fr-caption::-webkit-scrollbar { display: none; }
      .fr-caption[hidden], .friend-win.fr-nocap .fr-caption { display: none; }
      .fr-cap-who { display: none; }
      .fr-caption p { margin: 0; font-size: 17px; line-height: 1.55; color: var(--fr-text); overflow-wrap: anywhere; }
      .fr-caption[data-who="user"] p { color: var(--fr-muted); }
      .fr-caption p[dir="rtl"] { font-family: "Noto Nastaliq Urdu", "Jameel Noori Nastaleeq", var(--fr-font); line-height: 2; }
      .fr-cap-acts { justify-content: center; margin-top: 0; }
      .fr-cap-acts[hidden], .friend-win.fr-hist .fr-cap-acts { display: none; }
      /* conversation */
      .fr-msgs { flex: 1; min-height: 0; overflow-y: auto; overflow-x: hidden; overscroll-behavior: contain; padding: 12px 22px; display: flex; flex-direction: column; gap: 10px; }
      .fr-empty { margin: auto 0; text-align: center; color: var(--fr-muted); font-size: 14px; padding: 8px; max-width: 480px; align-self: center; }
      .fr-empty-orb { display: block; width: 52px; height: 52px; margin: 0 auto 12px; border-radius: 50%; background: radial-gradient(circle at 35% 30%, #e0e7ff 0%, #a5b4fc 18%, #8b5cf6 50%, #312e81 100%); box-shadow: 0 0 26px rgba(139, 92, 246, 0.45); }
      .fr-empty b { color: var(--fr-text); }
      .fr-empty[hidden] { display: none; }
      .fr-small { font-size: 12px; color: var(--fr-muted); margin: 4px 0; }
      .fr-msg { max-width: min(78%, 620px); display: flex; flex-direction: column; }
      .fr-msg.user { align-self: flex-end; align-items: flex-end; }
      .fr-msg.sara { align-self: flex-start; align-items: flex-start; }
      .fr-bubble { padding: 10px 14px; border-radius: 20px; font-size: 15px; line-height: 1.55; overflow-wrap: anywhere; white-space: pre-wrap; transition: opacity .25s; }
      .fr-msg.user .fr-bubble { background: var(--fr-user); color: #fff; border-bottom-right-radius: 6px; }
      .fr-msg.sara .fr-bubble { background: var(--fr-surface); color: var(--fr-text); border-bottom-left-radius: 6px; white-space: normal; }
      .fr-msg.sara.fr-wait .fr-bubble { opacity: .35; }
      .fr-msg.err .fr-bubble { box-shadow: inset 0 0 0 1px rgba(248, 113, 113, 0.45); }
      .fr-bubble p { margin: 0 0 6px; } .fr-bubble p:last-child { margin: 0; }
      .fr-bubble[dir="rtl"], .fr-bubble.rtl { text-align: right; font-family: "Noto Nastaliq Urdu", "Jameel Noori Nastaleeq", "Urdu Typesetting", var(--fr-font); line-height: 2; font-size: 16px; }
      .fr-meta { font-size: 11px; color: var(--fr-muted); margin: 3px 8px 0; }
      .fr-actions { display: flex; flex-wrap: wrap; gap: 6px; margin-top: 6px; }
      .fr-actions button, .fr-actions a { min-height: 36px; padding: 0 14px; border-radius: 999px; border: 1px solid var(--fr-line); background: var(--fr-surface); color: var(--fr-text); font-size: 13px; cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; }
      .fr-typing { display: inline-flex; gap: 5px; padding: 3px 0; }
      .fr-typing i { width: 7px; height: 7px; border-radius: 50%; background: var(--fr-muted); animation: frDot 1.2s ease-in-out infinite; }
      .fr-typing i:nth-child(2) { animation-delay: .15s; } .fr-typing i:nth-child(3) { animation-delay: .3s; }
      @keyframes frDot { 0%, 80%, 100% { opacity: .3; } 40% { opacity: 1; } }
      .fr-quick { flex: 0 0 auto; display: flex; gap: 8px; padding: 4px 22px 6px; overflow-x: auto; scrollbar-width: none; justify-content: safe center; }
      .fr-quick::-webkit-scrollbar { display: none; }
      .fr-quick button { flex: 0 0 auto; min-height: 34px; padding: 0 14px; border-radius: 999px; border: 0; background: var(--fr-surface); color: var(--fr-text); font-size: 13px; cursor: pointer; white-space: nowrap; }
      .fr-quick button:hover { background: var(--fr-hover); }
      .fr-confirm { margin: 4px 22px; padding: 12px 14px; border-radius: 16px; border: 1px solid var(--fr-accent-2); background: var(--fr-surface-2); }
      .fr-confirm[hidden] { display: none; }
      .fr-confirm p { margin: 0 0 8px; font-size: 14px; }
      .fr-confirm div { display: flex; gap: 8px; }
      .fr-confirm button { min-height: 40px; padding: 0 16px; border-radius: 12px; border: 0; background: var(--fr-surface); color: var(--fr-text); cursor: pointer; }
      .fr-confirm .fr-yes { background: var(--fr-accent-2); color: #fff; }
      /* voice dock */
      .fr-ctrls { flex: 0 0 auto; display: flex; align-items: center; justify-content: center; gap: 18px; padding: 12px 16px 22px; }
      .fr-cbtn { display: grid; place-items: center; width: 52px; height: 52px; padding: 0; border: 0; border-radius: 50%; background: var(--fr-surface); color: var(--fr-text); cursor: pointer; transition: background .2s, transform .15s; }
      .fr-cbtn:hover:not(:disabled) { background: var(--fr-hover); }
      .fr-cbtn:disabled { opacity: .35; cursor: default; }
      .fr-cbtn[hidden] { display: none; }
      .fr-cbtn svg { width: 21px; height: 21px; }
      .fr-slot { display: grid; width: 52px; height: 52px; }
      .fr-slot > * { grid-area: 1 / 1; }
      .fr-stop { color: var(--fr-text); background: var(--fr-hover); }
      .fr-end { color: var(--fr-bad); background: rgba(248, 113, 113, 0.12); }
      .fr-end:hover { background: rgba(248, 113, 113, 0.2) !important; }
      .fr-mic { flex: 0 0 auto; width: 80px; height: 80px; display: grid; place-items: center; border-radius: 50%; border: 0; cursor: pointer; touch-action: none; margin: 0 4px;
        background: linear-gradient(145deg, #6366f1, #8b5cf6); color: #fff; box-shadow: 0 12px 34px rgba(99, 102, 241, 0.45), inset 0 1px 0 rgba(255, 255, 255, 0.25); transition: transform .15s; -webkit-tap-highlight-color: transparent; }
      .fr-mic:hover { transform: translateY(-1px); }
      .fr-mic:active { transform: scale(.96); }
      .fr-mic svg { width: 30px; height: 30px; }
      .fr-mic[aria-pressed="true"] { animation: frMicPulse 1.2s ease-out infinite; background: linear-gradient(145deg, #0891b2, #22d3ee); }
      @keyframes frMicPulse { 0% { box-shadow: 0 0 0 0 rgba(34, 211, 238, 0.55); } 100% { box-shadow: 0 0 0 22px rgba(34, 211, 238, 0); } }
      /* text input bar (Text mode) */
      .fr-bar { flex: 0 0 auto; display: flex; align-items: flex-end; gap: 6px; margin: 6px 22px 18px; padding: 6px; border-radius: 26px; background: var(--fr-surface); }
      .fr-bar:focus-within { box-shadow: 0 0 0 1px rgba(99, 102, 241, 0.6); }
      .friend-win .fr-bar textarea, .friend-win .fr-bar textarea:focus { border: 0 !important; box-shadow: none !important; outline: none !important; background: transparent !important; }
      .fr-bar textarea { flex: 1; min-width: 0; min-height: 40px; max-height: 120px; resize: none; box-sizing: border-box; padding: 10px 6px; color: var(--fr-text); font-size: 15px; line-height: 1.35; }
      .fr-bar textarea::placeholder { color: var(--fr-muted); }
      body:has(#friendWin:not([hidden]):not(.fr-minimized)) #saraCloudNote { display: none !important; }
      .fr-send, .fr-tmic { flex: 0 0 40px; width: 40px; height: 40px; display: grid; place-items: center; border-radius: 50%; border: 0; cursor: pointer; }
      .fr-send { background: var(--fr-accent-2); color: #fff; }
      .fr-tmic { background: transparent; color: var(--fr-muted); }
      .fr-tmic:hover { color: var(--fr-text); background: var(--fr-hover); }
      .fr-tmic[aria-pressed="true"] { color: var(--fr-cyan); }
      .fr-tovoice { color: var(--fr-cyan); }
      .fr-send svg, .fr-tmic svg { width: 19px; height: 19px; }
      /* Now playing (Friend music): compact, shown only while a track is loaded */
      .fr-music { flex: 0 0 auto; margin: 4px 22px 2px; padding: 8px 10px 6px; border-radius: 18px; border: 1px solid var(--fr-line); background: var(--fr-surface); }
      .fr-music[hidden] { display: none; }
      .fr-mu-row { display: flex; align-items: center; gap: 10px; min-width: 0; }
      .fr-mu-artw { flex: 0 0 auto; width: 46px; height: 46px; border-radius: 11px; overflow: hidden; background: linear-gradient(135deg, var(--fr-accent-2), var(--fr-accent)); }
      .fr-mu-art { width: 100%; height: 100%; object-fit: cover; display: block; }
      .fr-mu-art[hidden] { display: none; }
      .fr-music[data-playing="1"] .fr-mu-artw { box-shadow: 0 0 0 2px rgba(139, 92, 246, 0.45); }
      .fr-mu-info { flex: 1; min-width: 0; display: flex; flex-direction: column; gap: 2px; overflow: hidden; }
      .fr-mu-info b { font-size: 14px; font-weight: 600; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; color: var(--fr-text); }
      .fr-mu-info small { display: flex; column-gap: 8px; font-size: 12px; color: var(--fr-muted); min-width: 0; white-space: nowrap; }
      .fr-mu-info small span { flex: 0 1 auto; overflow: hidden; text-overflow: ellipsis; min-width: 3em; }
      .fr-mu-info a { color: var(--fr-cyan); text-decoration: none; flex: 0 100 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; }
      .fr-mu-info a[hidden] { display: none; }
      .fr-mu-info a:hover { text-decoration: underline; }
      .fr-mu-btns { display: flex; align-items: center; gap: 2px; flex: 0 0 auto; }
      .fr-mu-b, .fr-mu-t { display: grid; place-items: center; width: 36px; height: 36px; padding: 0; border: 0; border-radius: 50%; background: transparent; color: var(--fr-text); cursor: pointer; }
      .fr-mu-b:hover, .fr-mu-t:hover { background: var(--fr-hover); }
      .fr-mu-b svg, .fr-mu-t svg { width: 18px; height: 18px; }
      .fr-mu-play { width: 40px; height: 40px; background: linear-gradient(145deg, var(--fr-accent-2), var(--fr-accent)); color: #fff; }
      .fr-mu-play:hover { background: linear-gradient(145deg, var(--fr-accent-2), var(--fr-accent)); filter: brightness(1.1); }
      .fr-mu-play .i-pause, .fr-mu-play[data-on="1"] .i-play { display: none; }
      .fr-mu-play[data-on="1"] .i-pause { display: block; }
      .fr-mu-more[aria-expanded="true"], .fr-mu-t[aria-pressed="true"] { color: var(--fr-cyan); background: var(--fr-hover); }
      .fr-mu-prog { display: flex; align-items: center; gap: 8px; font-size: 11px; color: var(--fr-muted); font-variant-numeric: tabular-nums; margin-top: 4px; }
      .fr-mu-prog input, .fr-mu-vol input { flex: 1; min-width: 0; height: 4px; accent-color: var(--fr-accent); cursor: pointer; }
      .fr-mu-x[hidden] { display: none; }
      .fr-mu-tools { display: flex; align-items: center; gap: 6px; margin-top: 6px; }
      .fr-mu-vol { flex: 1; display: flex; align-items: center; gap: 6px; color: var(--fr-muted); min-width: 0; }
      .fr-mu-vol svg { width: 17px; height: 17px; }
      .fr-mu-stop { color: var(--fr-bad); }
      .fr-mu-q { list-style: none; margin: 6px 0 2px; padding: 0; max-height: 132px; overflow-y: auto; }
      .fr-mu-q button { width: 100%; text-align: left; padding: 6px 8px; border: 0; border-radius: 9px; background: transparent; color: var(--fr-muted); font-size: 13px; cursor: pointer; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      .fr-mu-q button:hover { background: var(--fr-hover); color: var(--fr-text); }
      .fr-mu-q li.cur button { color: var(--fr-text); font-weight: 600; }
      .friend-win.fr-music-on[data-mode="voice"] .fr-quick { display: none; }
      /* VOICE mode: orb, status, caption, dock; transcript only on request */
      .friend-win[data-mode="voice"] .fr-msgs, .friend-win[data-mode="voice"] .fr-bar { display: none; }
      .friend-win[data-mode="voice"]:not(.fr-hist) .fr-quick { display: none; }
      .friend-win[data-mode="voice"].fr-hist .fr-stage { flex: 0 0 auto; padding-top: 4px; gap: 6px; }
      .friend-win[data-mode="voice"].fr-hist .fr-orb { --s: clamp(76px, 12vh, 108px); }
      .friend-win[data-mode="voice"].fr-hist .fr-viz, .friend-win[data-mode="voice"].fr-hist .fr-caption { display: none; }
      .friend-win[data-mode="voice"].fr-hist .fr-msgs { display: flex; }
      /* TEXT mode: messaging */
      .friend-win[data-mode="text"] .fr-stage, .friend-win[data-mode="text"] .fr-ctrls { display: none; }
      .friend-win[data-mode="text"]:not(.fr-fresh) .fr-quick { padding-top: 0; }
      /* settings */
      .fr-settings { position: absolute; inset: 0; z-index: 9; display: flex; flex-direction: column; background: var(--fr-bg); }
      .fr-settings[hidden] { display: none; }
      .fr-speed { display: inline-flex; gap: 4px; }
      .fr-speed button { padding: 4px 10px; border-radius: 999px; border: 1px solid rgba(255,255,255,.18); background: transparent; color: inherit; font: inherit; cursor: pointer; }
      .fr-speed button[aria-checked="true"] { background: rgba(236,72,153,.28); border-color: rgba(236,72,153,.6); }
      .fr-cap-fix { margin-left: 8px; padding: 2px 8px; border-radius: 999px; border: 1px solid rgba(255,255,255,.2); background: transparent; color: inherit; font-size: 12px; cursor: pointer; }
      .fr-cap-fix[hidden] { display: none; }
      .fr-set-head { display: flex; align-items: center; justify-content: space-between; padding: 14px 20px; border-bottom: 1px solid var(--fr-line); }
      .fr-set-head .fr-ibtn { font-size: 22px; }
      .fr-set-body { flex: 1; overflow-y: auto; padding: 8px 20px 24px; max-width: 640px; width: 100%; box-sizing: border-box; align-self: center; }
      .fr-set-body h4 { margin: 18px 0 8px; font-size: 11.5px; letter-spacing: .9px; text-transform: uppercase; color: var(--fr-muted); }
      .fr-row { display: flex; align-items: center; gap: 10px; margin: 8px 0; font-size: 14px; }
      .fr-row select { flex: 1; min-width: 0; min-height: 40px; border-radius: 10px; border: 1px solid var(--fr-line); background: var(--fr-surface-2); color: var(--fr-text); padding: 0 8px; }
      .fr-row input[type=range] { flex: 1; accent-color: var(--fr-accent); }
      .fr-vcheck { display: flex; align-items: center; flex-wrap: wrap; gap: 10px; margin: 8px 0; }
      .fr-vcheck button { min-height: 40px; padding: 0 16px; border-radius: 10px; border: 0; background: var(--fr-accent-2); color: #fff; cursor: pointer; font-weight: 600; }
      .fr-mem-modes { display: grid; gap: 6px; font-size: 14px; }
      .fr-mem-modes label { display: flex; align-items: center; gap: 8px; min-height: 36px; }
      .fr-mem-modes input { width: 18px !important; height: 18px !important; flex: 0 0 auto; margin: 0; padding: 0; min-height: 0; accent-color: var(--fr-accent); }
      .fr-mem-add { display: flex; gap: 8px; margin: 8px 0; }
      .fr-mem-add input { flex: 1; min-width: 0; min-height: 40px; border-radius: 10px; border: 1px solid var(--fr-line); background: var(--fr-surface-2); color: var(--fr-text); padding: 0 10px; }
      .fr-mem-add button, .fr-set-actions button { min-height: 40px; padding: 0 14px; border-radius: 10px; border: 1px solid var(--fr-line); background: var(--fr-surface); color: var(--fr-text); cursor: pointer; }
      .fr-mem-list { list-style: none; margin: 0; padding: 0; display: grid; gap: 6px; }
      .fr-mem-list li { display: flex; gap: 6px; }
      .fr-mem-list input { flex: 1; min-width: 0; min-height: 38px; border-radius: 10px; border: 1px solid var(--fr-line); background: var(--fr-surface-2); color: var(--fr-text); padding: 0 10px; }
      .fr-mem-list button { min-width: 38px; border-radius: 10px; border: 1px solid var(--fr-line); background: var(--fr-surface); color: var(--fr-bad); cursor: pointer; }
      .fr-set-actions { display: flex; flex-wrap: wrap; gap: 8px; margin-top: 12px; }
      .fr-set-actions button { color: var(--fr-bad); }

      /* --- Camera workspace ---------------------------------------------- */
      .cam-backdrop:not([hidden]) { position: fixed; inset: 0; z-index: 1075; background: rgba(2, 6, 15, 0.72); backdrop-filter: blur(3px); -webkit-backdrop-filter: blur(3px); }
      .cam-ws { --cw-bg: #05080f; --cw-bar: rgba(10, 16, 30, 0.96); --cw-text: #e8eef7; --cw-line: rgba(148, 163, 184, 0.2); --cw-btn: rgba(30, 41, 59, 0.9);
        position: fixed; z-index: 1080; display: flex; flex-direction: column; overflow: hidden;
        top: 50%; left: 50%; transform: translate(-50%, -50%); width: min(1100px, 92vw); height: min(780px, 88vh);
        border-radius: 18px; border: 1px solid var(--cw-line); background: var(--cw-bg); color: var(--cw-text); box-shadow: 0 30px 80px rgba(0, 0, 0, 0.6);
        font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, sans-serif; }
      :root[data-theme="light"] .cam-ws { --cw-bar: rgba(255, 255, 255, 0.97); --cw-text: #0f172a; --cw-line: rgba(15, 23, 42, 0.14); --cw-btn: #eef2f7; }
      .cam-ws[hidden] { display: none; }
      .cam-ws.max { inset: 0; top: 0; left: 0; transform: none; width: 100vw; height: 100vh; height: 100dvh; border-radius: 0; border: 0; }
      .cw-head { flex: 0 0 auto; display: flex; align-items: center; gap: 8px; padding: 8px 10px; padding-top: max(8px, env(safe-area-inset-top)); background: var(--cw-bar); border-bottom: 1px solid var(--cw-line); }
      .cw-sp { flex: 1; }
      .cw-btn { display: grid; place-items: center; width: 44px; height: 44px; padding: 0; border: 0; border-radius: 12px; background: transparent; color: var(--cw-text); cursor: pointer; }
      .cw-btn svg { width: 22px; height: 22px; }
      .cw-btn:hover { background: var(--cw-btn); }
      .cw-close { color: #f87171; }
      .cw-live { display: inline-flex; align-items: center; gap: 8px; min-width: 0; font-size: 13px; font-weight: 700; letter-spacing: .5px; }
      .cw-live i { width: 10px; height: 10px; border-radius: 50%; background: #64748b; flex: 0 0 auto; }
      .cw-live[data-on="1"] i { background: #ef4444; box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.6); animation: cwRec 1.4s ease-out infinite; }
      .cw-live b { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
      @keyframes cwRec { 100% { box-shadow: 0 0 0 10px rgba(239, 68, 68, 0); } }
      .cw-stage { position: relative; flex: 1; min-height: 0; background: #000; display: grid; place-items: center; overflow: hidden; }
      .cw-stage video { width: 100%; height: 100%; object-fit: contain; background: #000; }
      .cw-stage video.mirror { transform: scaleX(-1); }
      .cw-loading, .cw-error { position: absolute; inset: 0; display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 12px; text-align: center; padding: 24px; color: #e2e8f0; }
      .cw-loading[hidden], .cw-error[hidden] { display: none; }
      .cw-spin { width: 34px; height: 34px; border-radius: 50%; border: 3px solid rgba(255, 255, 255, .25); border-top-color: #22d3ee; animation: frSpin .9s linear infinite; }
      .cw-error b { font-size: 18px; } .cw-error p { margin: 0; max-width: 420px; color: #cbd5e1; line-height: 1.5; }
      .cw-error button, .cw-shotbar a, .cw-shotbar button, .cw-consent button { min-height: 44px; padding: 0 18px; border-radius: 12px; border: 1px solid rgba(255, 255, 255, .25); background: rgba(15, 23, 42, .85); color: #fff; font-size: 14px; cursor: pointer; text-decoration: none; display: inline-flex; align-items: center; }
      .cw-shot { position: absolute; inset: 0; width: 100%; height: 100%; object-fit: contain; background: #000; }
      .cw-shot[hidden], .cw-shotbar[hidden], .cw-consent[hidden], .cw-caption[hidden] { display: none; }
      .cw-shotbar { position: absolute; left: 0; right: 0; bottom: 14px; display: flex; justify-content: center; gap: 10px; flex-wrap: wrap; padding: 0 12px; }
      .cw-consent { position: absolute; left: 50%; bottom: 18px; transform: translateX(-50%); width: min(460px, calc(100% - 24px)); padding: 14px; border-radius: 16px; background: rgba(15, 23, 42, .95); border: 1px solid rgba(167, 139, 250, .6); color: #f1f5f9; }
      .cw-consent p { margin: 0 0 10px; font-size: 14px; line-height: 1.45; }
      .cw-consent div { display: flex; gap: 8px; flex-wrap: wrap; }
      .cw-consent .cw-yes { background: linear-gradient(135deg, #8b5cf6, #ec4899); border: 0; }
      .cw-caption { position: absolute; left: 12px; right: 12px; bottom: 14px; max-height: 40%; overflow-y: auto; padding: 12px 14px; border-radius: 14px; background: rgba(15, 23, 42, .88); color: #f8fafc; font-size: 15px; line-height: 1.5; }
      .cw-controls { flex: 0 0 auto; display: flex; align-items: center; justify-content: center; gap: 14px; padding: 10px 12px 6px; background: var(--cw-bar); border-top: 1px solid var(--cw-line); }
      .cw-cbtn { display: flex; flex-direction: column; align-items: center; gap: 3px; min-width: 56px; min-height: 52px; padding: 4px 6px; border: 0; border-radius: 12px; background: transparent; color: var(--cw-text); font-size: 11.5px; cursor: pointer; }
      .cw-cbtn svg { width: 24px; height: 24px; }
      .cw-cbtn[aria-pressed="true"] { color: #22d3ee; }
      .cw-ai { color: #c4b5fd; }
      .cw-cbtn:disabled { opacity: .4; cursor: default; }
      .cw-shutter { width: 66px; height: 66px; border-radius: 50%; border: 4px solid #fff; background: transparent; padding: 4px; cursor: pointer; flex: 0 0 auto; }
      :root[data-theme="light"] .cw-shutter { border-color: #0f172a; }
      .cw-shutter span { display: block; width: 100%; height: 100%; border-radius: 50%; background: #fff; }
      :root[data-theme="light"] .cw-shutter span { background: #0f172a; }
      .cw-shutter:disabled { opacity: .4; }
      .cw-foot { flex: 0 0 auto; display: flex; align-items: center; justify-content: center; gap: 12px; flex-wrap: wrap; padding: 0 12px max(8px, env(safe-area-inset-bottom)); background: var(--cw-bar); font-size: 12.5px; }
      .cw-foot select { min-height: 36px; border-radius: 10px; border: 1px solid var(--cw-line); background: var(--cw-btn); color: var(--cw-text); width: auto; max-width: min(60vw, 320px); }
      .cw-keep { display: inline-flex; align-items: center; gap: 6px; min-height: 36px; color: var(--cw-text); opacity: .85; }
      .cw-keep input { width: 18px !important; height: 18px; flex: 0 0 auto; margin: 0; padding: 0; min-height: 0; }
      .cw-friend { display: inline-flex; align-items: center; gap: 6px; min-height: 36px; padding: 0 12px; margin-right: 4px; border-radius: 999px;
        border: 1px solid rgba(244, 114, 182, 0.45); background: rgba(244, 114, 182, 0.14); color: var(--cw-text); font: inherit; font-size: 12.5px; cursor: pointer; white-space: nowrap; }
      .cw-friend[hidden] { display: none; }
      .cw-friend b { font-weight: 700; max-width: 9em; overflow: hidden; text-overflow: ellipsis; }
      .cw-friend[data-state="listening"] { border-color: #38bdf8; background: rgba(56, 189, 248, 0.18); }
      .cw-friend[data-state="speaking"] { border-color: #f472b6; background: rgba(244, 114, 182, 0.28); }
      .cw-friend[data-state="listening"] i, .cw-friend[data-state="speaking"] i { animation: cwPulse 1s ease-in-out infinite; }
      @keyframes cwPulse { 50% { transform: scale(1.2); } }
      @media (prefers-reduced-motion: reduce) { .cw-friend i { animation: none !important; } }
      .cw-pip { position: fixed; right: 16px; bottom: 16px; z-index: 1085; width: 220px; aspect-ratio: 4 / 3; border-radius: 14px; overflow: hidden; background: #000; box-shadow: 0 12px 32px rgba(0, 0, 0, .5); border: 2px solid #ef4444; }
      .cw-pip[hidden] { display: none; }
      .cw-pip video { width: 100%; height: 100%; object-fit: cover; }
      .cw-pip button { position: absolute; top: 6px; width: 36px; height: 36px; border-radius: 10px; border: 0; background: rgba(15, 23, 42, .8); color: #fff; cursor: pointer; }
      #cwPipOpen { left: 6px; } #cwPipClose { right: 6px; }

      @media (max-width: 767px), (orientation: landscape) and (max-width: 1000px) and (max-height: 500px) {
        /* Phones: Friend and Camera are full-screen, above the tab bar, safe-area aware. */
        .tool-win.friend-win {
          inset: 0 !important; width: auto !important; height: auto !important; max-width: none !important; max-height: none !important;
          border-radius: 0 !important; border: 0 !important; transform: none !important; animation: none;
          padding: 0 env(safe-area-inset-right) env(safe-area-inset-bottom) env(safe-area-inset-left); box-sizing: border-box;
        }
        .friend-win.fr-minimized { inset: auto 12px calc(var(--m-tab-h, 60px) + env(safe-area-inset-bottom) + 12px) auto !important; width: min(240px, calc(100vw - 24px)) !important; height: auto !important; border-radius: 999px !important; border: 1px solid var(--fr-line) !important; padding: 0 !important; }
        .friend-win .fr-head { min-height: 56px; gap: 4px; padding: max(6px, env(safe-area-inset-top)) 8px 4px 4px !important; cursor: default; }
        .friend-win .fr-back { display: inline-grid; }
        .friend-win .fr-brand, .friend-win .fr-winbtns { display: none; }
        .friend-win .fr-ibtn { width: 44px; height: 44px; }
        .friend-win .fr-more { position: fixed; top: calc(max(6px, env(safe-area-inset-top)) + 52px); right: max(8px, env(safe-area-inset-right)); width: min(300px, calc(100vw - 16px)); }
        .friend-win .fr-mi { min-height: 52px; }
        .friend-win .fr-orb { --s: clamp(160px, 36vh, 240px); }
        .friend-win .fr-stage { padding: 4px 18px; }
        .friend-win .fr-caption p { font-size: 16.5px; }
        .friend-win .fr-ctrls { gap: 12px; padding: 10px 10px max(18px, calc(env(safe-area-inset-bottom) + 8px)); }
        .friend-win .fr-cbtn, .friend-win .fr-slot { width: 52px; height: 52px; }
        .friend-win .fr-mic { width: 76px; height: 76px; }
        .friend-win .fr-bar { margin: 4px 10px max(10px, env(safe-area-inset-bottom)); }
        .friend-win .fr-bar textarea { font-size: 16px !important; }
        .friend-win .fr-send, .friend-win .fr-tmic { width: 44px; height: 44px; flex-basis: 44px; }
        .friend-win .fr-msgs { padding: 12px 12px 10px; }
        .friend-win .fr-msg { max-width: 88%; }
        .friend-win .fr-quick { padding: 4px 12px 6px; justify-content: flex-start; }
        .friend-win .fr-quick button { min-height: 40px; }
        .friend-win .fr-music { margin: 2px 10px; }
        .friend-win .fr-mu-b { width: 40px; height: 40px; }
        .friend-win .fr-mu-play { width: 44px; height: 44px; }
        .cam-ws, .cam-ws.max { inset: 0; top: 0; left: 0; transform: none; width: 100vw; height: 100vh; height: var(--m-vvh, 100dvh); border-radius: 0; border: 0; }
        .cam-ws .cw-head { padding-left: max(10px, env(safe-area-inset-left)); padding-right: max(10px, env(safe-area-inset-right)); }
        .cw-pip { right: 12px; bottom: calc(var(--m-tab-h, 60px) + env(safe-area-inset-bottom) + 12px); width: 150px; }
      }
      @media (max-width: 374px) {
        .friend-win .fr-ctrls { gap: 8px; }
        .friend-win .fr-cbtn, .friend-win .fr-slot { width: 48px; height: 48px; }
        .friend-win .fr-mic { width: 70px; height: 70px; }
      }
      @media (orientation: landscape) and (max-width: 1000px) and (max-height: 500px) {
        .cam-ws { display: grid; grid-template-columns: minmax(0, 1fr) auto; grid-template-rows: auto minmax(0, 1fr) auto; }
        .cam-ws[hidden] { display: none; }
        .cam-ws .cw-head { grid-column: 1 / -1; }
        .cam-ws .cw-stage { grid-column: 1; grid-row: 2 / 4; }
        .cam-ws .cw-controls { grid-column: 2; grid-row: 2; flex-direction: column; gap: 6px; padding: 6px max(8px, env(safe-area-inset-right)) 6px 8px; border-top: 0; border-left: 1px solid var(--cw-line); }
        .cam-ws .cw-foot { grid-column: 2; grid-row: 3; flex-direction: column; padding: 4px 8px; }
        .friend-win[data-mode="voice"] .fr-stage { flex-direction: row; flex-wrap: wrap; gap: 8px 14px; padding: 6px 12px; }
        .friend-win .fr-orb { --s: 84px; }
        .friend-win .fr-viz { display: none; }
        .friend-win .fr-ctrls { padding-bottom: 8px; }
        .friend-win .fr-mic { width: 56px; height: 56px; }
      }
      @media (prefers-reduced-motion: reduce) {
        .fr-ring, .fr-core, .fr-blob, .fr-wave i, .fr-mini-orb, .fr-mic[aria-pressed="true"], .cw-live[data-on="1"] i { animation: none !important; }
        .fr-orb, .fr-viz i { transition: none !important; }
      }
      @media (prefers-reduced-motion: reduce) {
        .m-orb::before, .m-orb-ring, .m-orb-core, .m-orb-core::before, .m-orb-wave i, .m-typing i, .m-mic.on, .m-chat-mic.on, .m-sheet { animation: none !important; }
      }
    </style>
  </head>
  <body>
    <div class="scanline-overlay"></div>

    <!-- Welcome message shown to every user on load -->
    <div class="welcome-toast" id="welcomeToast"></div>

    <!-- Notebook window: notes auto-save as .txt files in the notes/ folder. -->
    <section class="tool-win note-win" id="noteWin" hidden aria-label="Notebook">
      <header class="tw-head">
        <span class="tw-title">📒 Notebook</span>
        <span class="tw-status" id="noteStatus"></span>
        <button type="button" class="tw-x" data-close title="Close (Esc)" aria-label="Close notebook">×</button>
      </header>
      <div class="note-body">
        <aside class="note-side">
          <button type="button" class="note-new" id="noteNew">+ New note</button>
          <ul class="note-list" id="noteList"></ul>
        </aside>
        <div class="note-main">
          <label class="note-label" for="noteName">Note ka naam</label>
          <input type="text" id="noteName" class="note-name" maxlength="80" aria-label="Note name" spellcheck="false">
          <div class="note-tools">
            <button type="button" class="note-mic" id="noteMic" title="Click karke boliye: jo bolenge woh note mein likh jayega" aria-pressed="false"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/></svg><span id="noteMicLabel">Bolkar likho</span></button>
            <button type="button" class="note-send" id="noteSend" title="Ye note abhi WhatsApp pe bhejo"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M22 2 11 13M22 2l-7 20-4-9-9-4z"/></svg><span>Send</span></button>
            <button type="button" class="note-del" id="noteDel" title="Ye note delete karo (Undo milega)"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6M10 11v6M14 11v6"/></svg><span>Delete</span></button>
          </div>
          <label class="note-label" for="noteText">Aaj ka kaam</label>
          <div class="note-guide" id="noteGuide">
            <div class="ng-title">Note kaise likhein?</div>
            <ol class="ng-steps">
              <li><b>Type karein:</b> neeche wale box mein likhiye. Apne aap save ho jata hai.</li>
              <li><b>Bolkar likhein:</b> <em>Bolkar likho</em> dabaiye aur boliye. Jo bolenge, woh likh jayega. Rokne ke liye dobara dabaiye.</li>
              <li><b>Bhejein:</b> <em>Send</em> dabaiye, note WhatsApp pe chala jayega. Roz raat 11:59:58 PM ko bhi apne aap jata hai.</li>
            </ol>
            <div class="ng-say">Sara se bhi bol sakte hain: <q>notebook me likho: client call ho gaya</q> · <q>notes whatsapp pe bhejo</q></div>
            <button type="button" class="ng-start" id="noteGuideMic"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/></svg> Bolna shuru karein</button>
          </div>
          <textarea id="noteText" class="note-text" placeholder="Yahan apna aaj ka kaam likhiye... (ya upar 'Bolkar likho' dabakar boliye)" aria-label="Note text"></textarea>
          <div class="note-foot" id="noteFoot"></div>
          <div class="note-sched" id="noteSched" hidden>
            <span id="noteSchedText"></span>
            <button type="button" id="noteSchedOff" title="Stop the daily WhatsApp send">Turn off</button>
          </div>
        </div>
      </div>
    </section>

    <!-- Phone input window: how to connect the phone, QR code, live status. -->
    <section class="tool-win phone-win" id="phoneWin" hidden aria-label="Phone input">
      <header class="tw-head">
        <span class="tw-title">📱 Phone se input</span>
        <span class="tw-status" id="phoneStatus"></span>
        <button type="button" class="tw-x" data-close title="Close (Esc)" aria-label="Close">×</button>
      </header>
      <div class="ph-body">
        <div class="ph-conn" id="phConn"><i></i><span id="phConnText">Phone connected nahi hai</span></div>
        <p class="ph-intro">Phone se bolkar ya likhkar Sara ko command dijiye. Sara laptop par kaam karegi aur jawab bolegi. Koi app install nahi karni, phone ka browser kaafi hai.</p>
        <div class="ph-tabs" role="tablist">
          <button type="button" class="on" data-tab="wifi">Wi-Fi / Hotspot</button>
          <button type="button" data-tab="usb">USB cable (bina Wi-Fi)</button>
        </div>

        <div class="ph-pane" data-pane="wifi">
          <ol class="ph-steps">
            <li>Phone aur laptop <b>ek hi Wi-Fi</b> par hon. Wi-Fi nahi hai? Phone ka <b>Hotspot</b> on karke laptop ko us se jodiye.</li>
            <li id="phLanStep">Sara ko LAN mode mein chalaiye: <code>my-python-project serve --lan</code></li>
            <li>Phone ke camera se ye <b>QR scan</b> kijiye, ya link kholiye:</li>
          </ol>
          <div class="ph-qr-row">
            <div class="ph-qr" id="phQr"></div>
            <div class="ph-link"><code id="phUrl">--</code><button type="button" id="phCopy">Copy link</button>
              <small>Is tarike mein bada mic button nahi chalta (browser security). Phone keyboard ka 🎤 voice typing use kijiye.</small></div>
          </div>
        </div>

        <div class="ph-pane" data-pane="usb" hidden>
          <ol class="ph-steps">
            <li>Phone: <b>Settings → About phone</b> → <b>Build number</b> par 7 baar tap → <b>Developer options → USB debugging ON</b>.</li>
            <li>Laptop: <a href="https://developer.android.com/tools/releases/platform-tools" target="_blank" rel="noopener">Platform-Tools</a> download karke unzip kijiye.</li>
            <li>USB cable lagaiye, phone par "Allow USB debugging" OK kijiye. Phir laptop par chalaiye:
              <pre id="phAdb">adb reverse tcp:1309 tcp:1309</pre></li>
            <li>Phone ke Chrome mein kholiye: <code>http://localhost:1309/remote</code>. Is tarike mein <b>bada mic button bhi chalta hai</b>.</li>
          </ol>
        </div>
        <div class="ph-last" id="phLast" hidden></div>
      </div>
    </section>

    <!-- FM Radio window: now playing + search + station list. -->
    <section class="tool-win radio-win" id="radioWin" hidden aria-label="FM Radio">
      <header class="tw-head">
        <span class="tw-title">📻 FM Radio</span>
        <span class="tw-status" id="radioStatus"></span>
        <button type="button" class="tw-x" data-close title="Close (radio keeps playing)" aria-label="Close radio window">×</button>
      </header>
      <div class="rd-now" id="radioNow">
        <div class="rd-logo" id="radioLogo">📻</div>
        <div class="rd-info">
          <small id="radioState">CHUNIYE</small>
          <b id="radioName">Koi station chuniye</b>
          <span id="radioMeta">Live Indian FM aur online radio</span>
        </div>
        <div class="rd-eq" id="radioEq" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></div>
        <button type="button" class="rd-play" id="radioPlay" aria-label="Play / stop">▶</button>
      </div>
      <div class="rd-vol">
        <span>🔈</span><input type="range" id="radioVol" min="0" max="100" value="80" aria-label="Volume"><span id="radioVolVal">80%</span>
      </div>
      <form class="rd-search" id="radioSearch" autocomplete="off">
        <input type="text" id="radioQuery" placeholder="Station dhoondhiye: Mirchi, Red FM, Ghazal..." aria-label="Search stations">
        <button type="submit">Search</button>
      </form>
      <div class="rd-quick" id="radioQuick"></div>
      <ol class="rd-list" id="radioList"><li class="rd-empty">Stations load ho rahe hain...</li></ol>
    </section>

    <!-- Skills window: everything Sara can do, with clickable example commands. -->
    <section class="tool-win skills-win" id="skillsWin" hidden aria-label="Sara skills">
      <header class="tw-head">
        <span class="tw-title"><span class="sk-bolt" aria-hidden="true">⚡</span>
          <span class="sk-title-txt"><b>SARA SKILLS</b><small id="skillsCount">Sara kya kya kar sakti hai</small></span></span>
        <span class="tw-status" id="skillsStatus"></span>
        <button type="button" class="tw-x" data-close title="Band karein" aria-label="Close skills">×</button>
      </header>
      <div class="sk-body">
        <div class="sk-tools">
          <input type="search" class="sk-search" id="skillsSearch" placeholder="Dhoondhein: mausam, sleep, quran, whatsapp…" aria-label="Search skills">
          <div class="sk-cats" id="skillsCats" role="tablist" aria-label="Categories"></div>
        </div>
        <div class="sk-grid" id="skillsGrid"></div>
        <div class="sk-foot">
          <span><i class="sk-k run">▶</i> click karte hi chalega</span>
          <span><i class="sk-k chk">↵</i> command box mein aayega, dekh kar Enter dabaiye</span>
          <span><i class="sk-k edt">✎</i> number/naam badal kar chalaiye</span>
          <span class="sk-tip">Bolkar bhi: "tum kya kya kar sakti ho"</span>
        </div>
      </div>
    </section>

    <!-- Quran window: audio player (mp3quran.net) + all 114 surahs. -->
    <section class="tool-win quran-win" id="quranWin" hidden aria-label="Quran">
      <header class="tw-head">
        <span class="tw-title"><span class="qr-emblem"><svg viewBox="0 0 100 100" aria-hidden="true"><polygon points="50,4 63.5,17.5 82.5,17.5 82.5,36.5 96,50 82.5,63.5 82.5,82.5 63.5,82.5 50,96 36.5,82.5 17.5,82.5 17.5,63.5 4,50 17.5,36.5 17.5,17.5 36.5,17.5"/><circle cx="50" cy="50" r="27"/></svg><i>۞</i></span>
          <span class="qr-title-txt"><b>AL-QUR'AN AL-KAREEM</b><small>القرآن الكريم</small></span></span>
        <span class="tw-status" id="quranStatus"></span>
        <button type="button" class="tw-btn" id="quranMin" title="Chhota karein: tilawat background mein chalti rahegi" aria-label="Minimize">▁</button>
        <button type="button" class="tw-btn" id="quranFull" title="Full screen" aria-label="Full screen">⛶</button>
        <button type="button" class="tw-x" data-close title="Band karein (tilawat ruk jayegi)" aria-label="Close Quran">×</button>
      </header>
      <div class="qr-body">
        <div class="qr-stage" id="quranStage">
          <div class="qr-hero" id="quranHero">
            <svg class="qr-watermark" viewBox="0 0 100 100" aria-hidden="true"><polygon points="50,4 63.5,17.5 82.5,17.5 82.5,36.5 96,50 82.5,63.5 82.5,82.5 63.5,82.5 50,96 36.5,82.5 17.5,82.5 17.5,63.5 4,50 17.5,36.5 17.5,17.5 36.5,17.5"/><circle cx="50" cy="50" r="27"/><circle cx="50" cy="50" r="20"/></svg>
            <div class="qr-medal" aria-hidden="true">
              <svg viewBox="0 0 100 100" aria-hidden="true"><polygon points="50,4 63.5,17.5 82.5,17.5 82.5,36.5 96,50 82.5,63.5 82.5,82.5 63.5,82.5 50,96 36.5,82.5 17.5,82.5 17.5,63.5 4,50 17.5,36.5 17.5,17.5 36.5,17.5"/><circle cx="50" cy="50" r="27"/></svg>
              <span id="quranNum">۞</span>
            </div>
            <div class="qr-arabic long" id="quranArabic">بِسْمِ ٱللَّٰهِ ٱلرَّحْمَٰنِ ٱلرَّحِيمِ</div>
            <div class="qr-name" id="quranName">Tilawat ke liye koi surah chuniye</div>
            <div class="qr-meta" id="quranMeta">114 surahs · Sheikh Yasser Al-Dosari</div>
            <div class="qr-eq" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i><i></i><i></i></div>
            <button type="button" class="qr-resume" id="quranResume" hidden></button>
            <div class="qr-msg" id="quranMsg" role="alert" hidden></div>
          </div>
          <div class="qr-seek">
            <span id="quranCur">0:00</span>
            <input type="range" class="qr-range" id="quranSeek" min="0" max="1000" value="0" step="1" aria-label="Recitation position" disabled>
            <span id="quranDur">0:00</span>
          </div>
          <div class="qr-bar">
            <select class="qr-reciter" id="quranReciter" aria-label="Qari (reciter)" title="Qari chuniye"></select>
            <div class="qr-ctrls">
              <button type="button" id="quranPrev" title="Pichli surah" aria-label="Previous surah"><svg viewBox="0 0 24 24"><path d="M6 5h2v14H6zM20 5v14L9 12z"/></svg></button>
              <button type="button" class="qr-play" id="quranPlay" title="Chalayein / rokein (Space)" aria-label="Play"></button>
              <button type="button" id="quranNext" title="Agli surah" aria-label="Next surah"><svg viewBox="0 0 24 24"><path d="M16 5h2v14h-2zM4 5v14l11-7z"/></svg></button>
            </div>
            <div class="qr-right">
              <button type="button" class="qr-tog" id="quranRepeat" aria-pressed="false" title="Yahi surah dobara (repeat)" aria-label="Repeat surah"><svg viewBox="0 0 24 24"><path d="M7 7h10v3l4-4-4-4v3H5v6h2zm10 10H7v-3l-4 4 4 4v-3h12v-6h-2z"/></svg></button>
              <button type="button" class="qr-tog" id="quranAuto" aria-pressed="true" title="Surah khatam hone par agli apne aap" aria-label="Auto next"><svg viewBox="0 0 24 24"><path d="M4 18l8.5-6L4 6zm9-12v12l8.5-6z"/></svg></button>
              <span class="qr-vol-wrap"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M4 9v6h4l5 4V5L8 9zm12.5 3a4.5 4.5 0 0 0-2.5-4v8a4.5 4.5 0 0 0 2.5-4z"/></svg>
              <input type="range" class="qr-range qr-vol" id="quranVol" min="0" max="100" value="100" aria-label="Volume" title="Awaaz"></span>
            </div>
          </div>
        </div>
        <aside class="qr-side">
          <input type="search" class="qr-search" id="quranSearch" placeholder="Surah dhoondhein (naam ya number)" aria-label="Search surah">
          <div class="qr-tabs" role="tablist">
            <button type="button" role="tab" data-tab="fav" class="on" aria-selected="true">★ PASANDIDA</button>
            <button type="button" role="tab" data-tab="all" aria-selected="false">SAB 114 SURAH</button>
          </div>
          <ol class="qr-list" id="quranList"></ol>
          <div class="qr-foot">Audio: mp3quran.net · Hafs 'an 'Asim</div>
        </aside>
      </div>
    </section>

    <!-- Quran mini player: shown while the Quran window is minimised. -->
    <div class="qr-mini" id="quranMini" hidden role="region" aria-label="Quran mini player">
      <span class="qr-emblem"><svg viewBox="0 0 100 100" aria-hidden="true"><polygon points="50,4 63.5,17.5 82.5,17.5 82.5,36.5 96,50 82.5,63.5 82.5,82.5 63.5,82.5 50,96 36.5,82.5 17.5,82.5 17.5,63.5 4,50 17.5,36.5 17.5,17.5 36.5,17.5"/><circle cx="50" cy="50" r="27"/></svg><i>۞</i></span>
      <span class="qr-mini-text"><small id="quranMiniState">TILAWAT</small><b id="quranMiniTitle">Quran</b></span>
      <button type="button" id="quranMiniPlay" title="Chalayein / rokein" aria-label="Play or pause"></button>
      <button type="button" id="quranMiniStop" title="Band karein" aria-label="Stop"><svg viewBox="0 0 24 24"><path d="M6 6h12v12H6z"/></svg></button>
      <button type="button" id="quranMiniOpen" title="Wapas kholein" aria-label="Open Quran window"><svg viewBox="0 0 24 24"><path d="M14 3h7v7h-2V6.4l-6.3 6.3-1.4-1.4L17.6 5H14zM5 5h6v2H7v10h10v-4h2v6H5z"/></svg></button>
      <span class="qr-mini-bar" id="quranMiniBar"></span>
    </div>

    <!-- Phone / tablet menu (hidden on desktop). The header toolbar and the
         language / camera settings are moved in here on small screens. -->
    <div class="m-nav-backdrop" id="mNavBackdrop" hidden></div>
    <nav class="m-nav" id="mNav" hidden aria-label="Main menu" tabindex="-1">
      <div class="m-nav-head">
        <b>MENU</b>
        <button type="button" class="m-hbtn" id="mNavClose" aria-label="Close menu">×</button>
      </div>
      <div class="m-nav-list">
        <button type="button" data-nav="chat"><span>💬</span><span>Chat</span></button>
        <button type="button" data-nav="maps"><span>🗺️</span><span>Maps</span></button>
        <button type="button" data-nav="weather"><span>🌤️</span><span>Weather</span></button>
        <button type="button" data-nav="news"><span>📰</span><span>News</span></button>
        <button type="button" data-nav="stocks"><span>📈</span><span>Stocks</span></button>
        <button type="button" data-nav="skills"><span>⚡</span><span>Skills</span></button>
        <button type="button" data-nav="quran"><span>📖</span><span>Quran</span></button>
        <button type="button" data-nav="radio"><span>📻</span><span>Radio</span></button>
        <button type="button" data-nav="notes"><span>📒</span><span>Notebook</span></button>
        <button type="button" data-nav="calc"><span>🧮</span><span>Calculator</span></button>
      </div>
      <div class="m-nav-sec" id="mNavSettings">
        <h5>⚙️ SETTINGS</h5>
        <div id="mSettingsSlot"></div>
        <div id="mPrefsSlot" style="margin-top: 12px;"></div>
      </div>
    </nav>

    <!-- Smart Maps & Navigation window. -->
    <section class="tool-win maps-win" id="mapsWin" hidden aria-label="Maps and navigation" tabindex="-1">
      <header class="tw-head">
        <button type="button" class="mp-back" id="mpBack" aria-label="Back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
        <span class="tw-title">🗺️ Maps</span>
        <span class="mp-status" id="mpStatus" role="status" aria-live="polite"></span>
        <button type="button" class="mp-icon" id="mpFull" title="Fullscreen" aria-label="Toggle fullscreen map">⛶</button>
        <button type="button" class="tw-x" data-close title="Close (Esc)" aria-label="Close map">×</button>
      </header>
      <form class="mp-form" id="mpForm" autocomplete="off" novalidate>
        <div class="mp-stack">
          <div class="mp-field mp-from">
            <span class="mp-dot src" aria-hidden="true"></span>
            <input id="mpFrom" type="text" maxlength="120" placeholder="Current location, or type a start place" aria-label="Start location (empty = your current location)" aria-describedby="mpLocBar" enterkeyhint="next" spellcheck="false" autocomplete="off">
            <button type="button" class="mp-x" data-clear="mpFrom" aria-label="Clear start location" title="Clear" hidden><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg></button>
            <button type="button" class="mp-fbtn" id="mpLocate" title="Use my current location" aria-label="Use my current location"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3.5"/><circle cx="12" cy="12" r="8"/><path d="M12 1v3M12 20v3M1 12h3M20 12h3"/></svg></button>
          </div>
          <button type="button" class="mp-swap" id="mpSwap" aria-label="Swap start and destination" title="Swap"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M7 4v16M3 8l4-4 4 4M17 20V4M13 16l4 4 4-4"/></svg></button>
          <div class="mp-field mp-to">
            <span class="mp-dot dst" aria-hidden="true"></span>
            <input id="mpTo" type="text" maxlength="120" placeholder="Where to? e.g. Patna" aria-label="Destination" enterkeyhint="go" spellcheck="false" autocomplete="off">
            <button type="button" class="mp-x" data-clear="mpTo" aria-label="Clear destination" title="Clear" hidden><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg></button>
            <button type="button" class="mp-fbtn" id="mpMic" aria-label="Say the destination" title="Say the destination" aria-pressed="false"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/></svg></button>
          </div>
        </div>
        <div class="mp-locbar" id="mpLocBar" role="status" aria-live="polite" hidden>
          <span class="mp-locspin" aria-hidden="true"></span>
          <span class="mp-loctxt" id="mpLocText"></span>
          <button type="button" class="mp-fbtn" id="mpLocRefresh" aria-label="Refresh current location" title="Refresh location" hidden><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a9 9 0 1 1-2.6-6.4M21 3v6h-6"/></svg></button>
        </div>
      </form>
      <div class="mp-row" role="group" aria-label="Travel mode" id="mpModes">
        <button type="button" class="mp-chip on" data-mode="driving" aria-label="Drive" title="Drive"><span aria-hidden="true">🚗</span><span class="mp-chip-t">Drive</span></button>
        <button type="button" class="mp-chip" data-mode="walking" aria-label="Walk" title="Walk"><span aria-hidden="true">🚶</span><span class="mp-chip-t">Walk</span></button>
        <button type="button" class="mp-chip" data-mode="bicycling" aria-label="Cycle" title="Cycle"><span aria-hidden="true">🚲</span><span class="mp-chip-t">Cycle</span></button>
        <button type="button" class="mp-chip" data-mode="transit" aria-label="Transit" title="Public transport"><span aria-hidden="true">🚆</span><span class="mp-chip-t">Transit</span></button>
        <span id="mpNearby" class="mp-row" style="padding: 0; overflow: visible;" role="group" aria-label="Nearby places"></span>
        <button type="submit" form="mpForm" class="mp-go" id="mpGo"><span class="mp-go-spin" aria-hidden="true"></span><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 11l18-8-8 18-2-8z"/></svg><span class="mp-go-long">Get directions</span><span class="mp-go-short">Go</span></button>
      </div>
      <div class="mp-body"><div id="mpMap" role="application" aria-label="Interactive map"></div>
        <button type="button" class="mp-locfab" id="mpLocFab" aria-label="Show my current location" title="My location"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="4"/><path d="M12 2v3M12 19v3M2 12h3M19 12h3"/></svg></button></div>
      <div class="mp-info" id="mpInfo">
        <div class="mp-trip" id="mpTrip">Where to? <small>Type or say a destination: "Mujhe Noida se Patna jana hai"</small></div>
        <div class="mp-routes" id="mpRoutes"></div>
        <p class="mp-note" id="mpNote" hidden></p>
        <div class="mp-actions">
          <button type="button" id="mpGoogle" disabled>↗ Open Google Maps</button>
          <button type="button" class="mp-primary" id="mpNav" disabled>▶ Start Navigation</button>
          <button type="button" id="mpClose">✕ Close Map</button>
        </div>
      </div>
    </section>

    <!-- Calculator window. -->
    <section class="tool-win calc-win" id="calcWin" hidden aria-label="Calculator">
      <header class="tw-head">
        <span class="tw-title">🧮 Calculator</span>
        <button type="button" class="tw-x" data-close title="Close (Esc)" aria-label="Close calculator">×</button>
      </header>
      <div class="calc-screen">
        <div class="calc-expr" id="calcExpr"></div>
        <div class="calc-out" id="calcOut">0</div>
      </div>
      <div class="calc-keys" id="calcKeys">
        <button data-k="C" class="fn">C</button><button data-k="(" class="fn">(</button><button data-k=")" class="fn">)</button><button data-k="/" class="op">÷</button>
        <button data-k="7">7</button><button data-k="8">8</button><button data-k="9">9</button><button data-k="*" class="op">×</button>
        <button data-k="4">4</button><button data-k="5">5</button><button data-k="6">6</button><button data-k="-" class="op">−</button>
        <button data-k="1">1</button><button data-k="2">2</button><button data-k="3">3</button><button data-k="+" class="op">+</button>
        <button data-k="%" class="fn">%</button><button data-k="0">0</button><button data-k=".">.</button><button data-k="=" class="eq">=</button>
        <button data-k="Backspace" class="fn wide">⌫ Back</button>
      </div>
      <div class="calc-hist" id="calcHist"></div>
    </section>

    <!-- Voice listening overlay with animated sound wave -->
    <div class="voice-overlay" id="voiceOverlay">
      <div class="voice-card" role="dialog" aria-modal="true" aria-labelledby="voiceLabel">
        <div class="voice-mic">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0"/><path d="M12 17v4"/><path d="M8 21h8"/></svg>
        </div>
        <div class="voice-wave" aria-hidden="true">
          <span></span><span></span><span></span><span></span><span></span>
          <span></span><span></span><span></span><span></span><span></span><span></span>
        </div>
        <div class="voice-label" id="voiceLabel">Listening<span class="voice-dots">...</span></div>
        <div class="voice-hint">Go ahead, I'm listening. Speak your command clearly.</div>
        <div class="voice-lang" id="voiceLang">Mic live</div>
        <div class="voice-timer"><i></i></div>
        <button class="btn" id="voiceStopBtn" type="button">
          <span class="stop-sq"></span> Stop listening
        </button>
        <div class="voice-foot">Press <kbd>Esc</kbd> to cancel</div>
      </div>
    </div>

    <!-- Onboarding overlay: ask the user's name + gender on first visit -->
    <div class="onboard-overlay" id="onboardOverlay">
      <div class="onboard-card" role="dialog" aria-modal="true" aria-labelledby="onboardTitle">
        <div class="onboard-head">
          <div class="onboard-logo">S</div>
          <div class="onboard-kicker">SARA_OS · User setup</div>
          <div class="onboard-title" id="onboardTitle">Welcome to <span>SARA</span></div>
          <p class="onboard-sub">Please tell me your name so I can address you personally.<br>
            <span style="opacity:0.75;">Kripya apna naam batayein — main aapko isi naam se sambodhit karungi.</span></p>
        </div>

        <div class="onboard-field">
          <label class="onboard-label" for="onboardName">Your name</label>
          <div class="onboard-input-wrap">
            <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="8" r="4"/><path d="M4 21c0-4 4-6 8-6s8 2 8 6"/></svg>
            <input type="text" id="onboardName" placeholder="Enter your name" autocomplete="off" maxlength="40">
          </div>
        </div>

        <div class="onboard-field">
          <div class="onboard-label">You are <em>sets Sara's voice</em></div>
          <div class="onboard-gender" role="radiogroup">
            <button class="btn" id="genderMale" type="button" role="radio">
              <span class="g-name"><b>♂</b>Male</span>
              <span class="g-hint">Sara replies in a female voice</span>
            </button>
            <button class="btn" id="genderFemale" type="button" role="radio">
              <span class="g-name"><b>♀</b>Female</span>
              <span class="g-hint">Sara replies in a male voice</span>
            </button>
          </div>
        </div>

        <div class="onboard-err" id="onboardErr" role="alert"></div>
        <button class="btn is-disabled" id="onboardStart" type="button">
          Initialize session <span class="arrow">→</span>
        </button>
        <div class="onboard-foot">Press <kbd>Enter</kbd> to continue · Saved on this device only</div>
      </div>
    </div>

    <!-- Phone app shell (phones only; hidden on tablet and desktop). It holds
         no logic of its own: commands go through the same runCustomCommand(),
         and existing panels are moved into its sheets on phones. -->
    <div id="mApp" class="m-app">
      <header class="m-top">
        <button type="button" class="m-brand" id="mBrand" aria-label="SARA home">
          <span class="m-logo" aria-hidden="true"><svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><polygon points="12 2 2 7 12 12 22 7 12 2"/><polyline points="2 17 12 22 22 17"/><polyline points="2 12 12 17 22 12"/></svg></span>
          <span class="m-brand-txt"><b>SARA</b><small>AI Voice Assistant</small></span>
        </button>
        <span class="m-status" id="mStatus" role="status"><i aria-hidden="true"></i><span id="mStatusText">ONLINE</span></span>
        <button type="button" class="m-icon-btn" id="mChatClear" aria-label="Clear chat" hidden><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 6h18M8 6V4h8v2M19 6l-1 14H6L5 6M10 11v6M14 11v6"/></svg></button>
        <button type="button" class="m-icon-btn" id="mTopSettings" aria-label="Settings"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M19.4 15a1.7 1.7 0 0 0 .3 1.8l.1.1a2 2 0 1 1-2.8 2.8l-.1-.1a1.7 1.7 0 0 0-1.8-.3 1.7 1.7 0 0 0-1 1.5V21a2 2 0 1 1-4 0v-.1a1.7 1.7 0 0 0-1.1-1.5 1.7 1.7 0 0 0-1.8.3l-.1.1a2 2 0 1 1-2.8-2.8l.1-.1a1.7 1.7 0 0 0 .3-1.8 1.7 1.7 0 0 0-1.5-1H3a2 2 0 1 1 0-4h.1a1.7 1.7 0 0 0 1.5-1.1 1.7 1.7 0 0 0-.3-1.8l-.1-.1a2 2 0 1 1 2.8-2.8l.1.1a1.7 1.7 0 0 0 1.8.3H9a1.7 1.7 0 0 0 1-1.5V3a2 2 0 1 1 4 0v.1a1.7 1.7 0 0 0 1 1.5 1.7 1.7 0 0 0 1.8-.3l.1-.1a2 2 0 1 1 2.8 2.8l-.1.1a1.7 1.7 0 0 0-.3 1.8V9a1.7 1.7 0 0 0 1.5 1H21a2 2 0 1 1 0 4h-.1a1.7 1.7 0 0 0-1.5 1z"/></svg></button>
      </header>

      <main class="m-main">
        <section class="m-screen m-home" id="mScreenHome" aria-label="Home">
          <div class="m-hero">
            <button type="button" class="m-orb" id="mOrb" data-state="idle" aria-label="Tap to speak to SARA">
              <span class="m-orb-ring r1"></span><span class="m-orb-ring r2"></span><span class="m-orb-ring r3"></span>
              <span class="m-orb-core"></span>
              <span class="m-orb-wave" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span>
            </button>
            <div class="m-orb-state" id="mOrbState" data-state="idle" aria-live="polite">Ready</div>
          </div>
          <div class="m-hello">
            <h1 id="mHello">Hello</h1>
            <p>How can I help you today?</p>
          </div>
          <form class="m-composer" id="mHomeForm" autocomplete="off">
            <div class="m-field">
              <input id="mCmd" type="text" maxlength="500" placeholder="Ask SARA anything…" aria-label="Type a command for SARA" enterkeyhint="send" autocomplete="off">
              <button type="submit" class="m-send" id="mCmdSend" aria-label="Send"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button>
            </div>
            <button type="button" class="m-mic" id="mHomeMic" aria-label="Speak a command"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/></svg></button>
          </form>
          <div class="m-sec-head"><h2>Quick access</h2><button type="button" class="m-link" data-mgo="apps">All apps ›</button></div>
          <div class="m-quick" id="mQuick">
            <button type="button" class="m-qcard" data-app="weather"><span class="m-ic ic-weather" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v2M4.9 4.9l1.4 1.4M2 12h2M19.1 4.9l-1.4 1.4"/><circle cx="12" cy="10" r="3.5"/><path d="M7 20h10a3.5 3.5 0 0 0 0-7 5 5 0 0 0-9.6 1.5A3 3 0 0 0 7 20z"/></svg></span><span>Weather</span></button>
            <button type="button" class="m-qcard" data-app="news"><span class="m-ic ic-news" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 8h10M7 12h10M7 16h6"/></svg></span><span>News</span></button>
            <button type="button" class="m-qcard" data-app="stocks"><span class="m-ic ic-stocks" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17l6-6 4 4 8-8"/><path d="M15 7h6v6"/></svg></span><span>Stocks</span></button>
            <button type="button" class="m-qcard" data-app="skills"><span class="m-ic ic-skills" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg></span><span>Skills</span></button>
            <button type="button" class="m-qcard" data-app="quran"><span class="m-ic ic-quran" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 5c3-1.5 6.5-1.5 10 1 3.5-2.5 7-2.5 10-1v14c-3-1.5-6.5-1.5-10 1-3.5-2.5-7-2.5-10-1z"/><path d="M12 6v14"/></svg></span><span>Quran</span></button>
            <button type="button" class="m-qcard" data-app="radio"><span class="m-ic ic-radio" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="8" width="20" height="13" rx="2.5"/><path d="M7 8 17 3"/><circle cx="8" cy="14.5" r="3"/><path d="M15 12h4M15 15h4M15 18h2"/></svg></span><span>Radio</span></button>
            <button type="button" class="m-qcard" data-app="notes"><span class="m-ic ic-notes" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 2h9l5 5v15H6z"/><path d="M14 2v6h6M9 13h7M9 17h5"/></svg></span><span>Notebook</span></button>
            <button type="button" class="m-qcard" data-app="calc"><span class="m-ic ic-calc" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="2" width="14" height="20" rx="2.5"/><path d="M8 6h8M8 11h.01M12 11h.01M16 11h.01M8 15h.01M12 15h.01M16 15v3M8 18.5h4"/></svg></span><span>Calculator</span></button>
          </div>
        </section>

        <section class="m-screen m-chat" id="mScreenChat" aria-label="Chat">
          <div class="m-media-dock" id="mMediaDock"></div>
          <div class="m-msgs" id="mMsgs" role="log" aria-live="polite" aria-label="Conversation">
            <div class="m-chat-empty" id="mChatEmpty">
              <span class="m-mini-orb" aria-hidden="true"></span>
              <h2>Chat with SARA</h2>
              <p>Type or speak in Hindi, English or Hinglish.</p>
              <div class="m-sugs">
                <button type="button" class="m-sug" data-say="Aaj ka mausam kaisa hai?">🌤️ Aaj ka mausam</button>
                <button type="button" class="m-sug" data-say="Nifty aur Sensex ka bhav batao">📈 Nifty &amp; Sensex</button>
                <button type="button" class="m-sug" data-say="Mujhe Noida se Patna jana hai">🗺️ Noida se Patna</button>
                <button type="button" class="m-sug" data-say="Arijit Singh ke gaane bajao">🎵 Play Arijit Singh</button>
              </div>
            </div>
          </div>
          <form class="m-chat-bar" id="mChatForm" autocomplete="off">
            <button type="button" class="m-chat-mic" id="mChatMic" aria-label="Speak a message"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/></svg></button>
            <textarea id="mChatInput" rows="1" maxlength="2000" placeholder="Message SARA…" aria-label="Message SARA" enterkeyhint="send"></textarea>
            <button type="submit" class="m-send" id="mChatSend" aria-label="Send message"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button>
          </form>
        </section>

        <section class="m-screen m-apps" id="mScreenApps" aria-label="Apps">
          <div class="m-apps-head"><h2>Apps</h2><p>Every SARA tool in one place</p></div>
          <div class="m-apps-grid">
            <button type="button" class="m-acard" data-app="friend"><span class="m-ic ic-friend" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8L12 21.2l8.8-8.8a5.5 5.5 0 0 0 0-7.8z"/></svg></span><span class="m-atxt"><b>SARA Friend</b><small>Chat, stories &amp; voice</small></span></button>
            <button type="button" class="m-acard" data-app="weather"><span class="m-ic ic-weather" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2v2M4.9 4.9l1.4 1.4M2 12h2M19.1 4.9l-1.4 1.4"/><circle cx="12" cy="10" r="3.5"/><path d="M7 20h10a3.5 3.5 0 0 0 0-7 5 5 0 0 0-9.6 1.5A3 3 0 0 0 7 20z"/></svg></span><span class="m-atxt"><b>Weather</b><small>Today's forecast</small></span></button>
            <button type="button" class="m-acard" data-app="stocks"><span class="m-ic ic-stocks" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M3 17l6-6 4 4 8-8"/><path d="M15 7h6v6"/></svg></span><span class="m-atxt"><b>Stocks</b><small>Nifty &amp; Sensex</small></span></button>
            <button type="button" class="m-acard" data-app="news"><span class="m-ic ic-news" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="4" width="18" height="16" rx="2"/><path d="M7 8h10M7 12h10M7 16h6"/></svg></span><span class="m-atxt"><b>News</b><small>Top headlines</small></span></button>
            <button type="button" class="m-acard" data-app="skills"><span class="m-ic ic-skills" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M13 2 4 14h7l-1 8 9-12h-7z"/></svg></span><span class="m-atxt"><b>Skills</b><small>What SARA can do</small></span></button>
            <button type="button" class="m-acard" data-app="quran"><span class="m-ic ic-quran" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 5c3-1.5 6.5-1.5 10 1 3.5-2.5 7-2.5 10-1v14c-3-1.5-6.5-1.5-10 1-3.5-2.5-7-2.5-10-1z"/><path d="M12 6v14"/></svg></span><span class="m-atxt"><b>Quran</b><small>Tilawat · 114 surahs</small></span></button>
            <button type="button" class="m-acard" data-app="radio"><span class="m-ic ic-radio" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="2" y="8" width="20" height="13" rx="2.5"/><path d="M7 8 17 3"/><circle cx="8" cy="14.5" r="3"/><path d="M15 12h4M15 15h4M15 18h2"/></svg></span><span class="m-atxt"><b>Radio</b><small>Live FM stations</small></span></button>
            <button type="button" class="m-acard" data-app="notes"><span class="m-ic ic-notes" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M6 2h9l5 5v15H6z"/><path d="M14 2v6h6M9 13h7M9 17h5"/></svg></span><span class="m-atxt"><b>Notebook</b><small>Voice notes</small></span></button>
            <button type="button" class="m-acard" data-app="calc"><span class="m-ic ic-calc" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="5" y="2" width="14" height="20" rx="2.5"/><path d="M8 6h8M8 11h.01M12 11h.01M16 11h.01M8 15h.01M12 15h.01M16 15v3M8 18.5h4"/></svg></span><span class="m-atxt"><b>Calculator</b><small>Quick maths</small></span></button>
            <button type="button" class="m-acard" data-app="maps"><span class="m-ic ic-maps" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 4 3 6v14l6-2 6 2 6-2V4l-6 2z"/><path d="M9 4v14M15 6v14"/></svg></span><span class="m-atxt"><b>Maps</b><small>Routes &amp; navigation</small></span></button>
            <button type="button" class="m-acard" data-app="camera"><span class="m-ic ic-camera" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M23 7l-7 5 7 5z"/><rect x="1" y="5" width="15" height="14" rx="2"/></svg></span><span class="m-atxt"><b>Camera</b><small>Vision &amp; detection</small></span></button>
            <button type="button" class="m-acard" data-app="logs"><span class="m-ic ic-logs" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M4 17l6-5-6-5M12 19h8"/></svg></span><span class="m-atxt"><b>System logs</b><small>Activity &amp; backend</small></span></button>
            <button type="button" class="m-acard" data-app="settings"><span class="m-ic ic-settings" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="12" cy="12" r="3"/><path d="M12 1v3M12 20v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M1 12h3M20 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1"/></svg></span><span class="m-atxt"><b>Settings</b><small>Voice, language, theme</small></span></button>
          </div>
        </section>
      </main>

      <nav class="m-tabbar" aria-label="Primary">
        <button type="button" class="m-tab" id="mNavHome" data-mgo="home" aria-current="page"><span class="m-tab-ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 10.5 12 3l9 7.5V20a1 1 0 0 1-1 1h-5v-6H9v6H4a1 1 0 0 1-1-1z"/></svg></span><span>Home</span></button>
        <button type="button" class="m-tab" id="mNavChat" data-mgo="chat"><span class="m-tab-ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 12a8 8 0 0 1-11.6 7.1L4 20l1-4.6A8 8 0 1 1 21 12z"/></svg></span><span>Chat</span></button>
        <button type="button" class="m-tab" id="mNavFriend" data-mgo="friend"><span class="m-tab-ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20.8 4.6a5.5 5.5 0 0 0-7.8 0L12 5.7l-1-1.1a5.5 5.5 0 0 0-7.8 7.8L12 21.2l8.8-8.8a5.5 5.5 0 0 0 0-7.8z"/></svg></span><span>Friend</span></button>
        <button type="button" class="m-tab" id="mNavMaps" data-mgo="maps"><span class="m-tab-ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 4 3 6v14l6-2 6 2 6-2V4l-6 2z"/><path d="M9 4v14M15 6v14"/></svg></span><span>Maps</span></button>
        <button type="button" class="m-tab" id="mNavApps" data-mgo="apps"><span class="m-tab-ic"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/></svg></span><span>Apps</span></button>
      </nav>
    </div>

    <section class="m-sheet" id="mSheetSettings" hidden role="dialog" aria-modal="true" aria-labelledby="mSheetSettingsT">
      <header class="m-sheet-head"><button type="button" class="m-back" data-msheet-close aria-label="Back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button><h2 id="mSheetSettingsT">Settings</h2></header>
      <div class="m-sheet-body">
        <h3>Quick controls</h3>
        <div id="mSetSlotActions"></div>
        <h3>Voice &amp; language</h3>
        <div id="mSetSlotPrefs"></div>
        <h3>Account</h3>
        <p class="m-note-card" id="mCloudInfo" hidden></p>
        <button type="button" class="m-set-row" id="mSetProfile"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="8" r="4"/><path d="M4 21a8 8 0 0 1 16 0"/></svg><span>Change name / voice</span></button>
        <a class="m-set-row danger" href="/logout"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 21H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h4M16 17l5-5-5-5M21 12H9"/></svg><span>Log out</span></a>
      </div>
    </section>
    <section class="m-sheet" id="mSheetNews" hidden role="dialog" aria-modal="true" aria-labelledby="mSheetNewsT">
      <header class="m-sheet-head"><button type="button" class="m-back" data-msheet-close aria-label="Back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button><h2 id="mSheetNewsT">News</h2></header>
      <div class="m-sheet-body" id="mNewsSlot"></div>
    </section>
    <section class="m-sheet" id="mSheetCamera" hidden role="dialog" aria-modal="true" aria-labelledby="mSheetCameraT">
      <header class="m-sheet-head"><button type="button" class="m-back" data-msheet-close aria-label="Back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button><h2 id="mSheetCameraT">Camera &amp; vision</h2></header>
      <div class="m-sheet-body" id="mCameraSlot"></div>
    </section>
    <section class="m-sheet" id="mSheetLogs" hidden role="dialog" aria-modal="true" aria-labelledby="mSheetLogsT">
      <header class="m-sheet-head"><button type="button" class="m-back" data-msheet-close aria-label="Back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button><h2 id="mSheetLogsT">System logs</h2></header>
      <div class="m-sheet-body" id="mLogsSlot"></div>
    </section>
    <div class="m-toast" id="mToast" role="alert" hidden></div>

    <!-- SARA Friend: conversational AI companion (Gemini). Phone: full screen;
         desktop: a window like Maps. The server keeps no conversation. -->
    <section class="tool-win friend-win" id="friendWin" hidden aria-label="SARA Friend" tabindex="-1" data-mode="voice">
      <header class="tw-head fr-head">
        <button type="button" class="fr-ibtn fr-back" id="frBack" aria-label="Back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
        <span class="fr-brand" aria-hidden="true"></span>
        <span class="fr-title"><b>SARA</b><span class="fr-online" id="frOnline" data-on="1" title="Connection"><i></i><span id="frOnlineText">Online</span></span><span class="fr-sub" id="frSub" hidden>AI friend</span></span>
        <div class="fr-more-wrap" id="frModeWrap">
          <button type="button" class="fr-ibtn fr-more-btn" id="frMoreBtn" aria-haspopup="menu" aria-expanded="false" aria-controls="frMore" aria-label="More options" title="Options"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="5" cy="12" r="1.3"/><circle cx="12" cy="12" r="1.3"/><circle cx="19" cy="12" r="1.3"/></svg></button>
          <div class="fr-more" id="frMore" role="menu" aria-label="SARA Friend options" hidden>
            <div class="fr-seg" id="frModeMenu" role="group" aria-label="Mode">
              <button type="button" role="menuitemradio" aria-checked="true" data-mode="voice"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4"/></svg><span>Voice</span></button>
              <button type="button" role="menuitemradio" aria-checked="false" data-mode="text"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 15a2 2 0 0 1-2 2H8l-5 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg><span>Text</span></button>
            </div>
            <label class="fr-mi fr-mi-lang"><span><b>Language</b><small>SARA replies in</small></span>
              <select id="frLang" class="fr-lang" aria-label="Reply language"><option value="auto">Auto</option><option value="hinglish">Hinglish</option><option value="hi">हिंदी (Hindi)</option><option value="en">English</option><option value="ur">اردو (Urdu)</option><option value="roman_ur">Roman Urdu</option></select></label>
            <button type="button" class="fr-mi fr-sw" id="frHands" role="menuitemcheckbox" aria-pressed="false" title="Hands-free: keep listening after each reply"><span><b>Hands-free</b><small>Keep listening after each reply</small></span><i class="fr-switch" aria-hidden="true"></i></button>
            <button type="button" class="fr-mi fr-sw" id="frCapToggle" role="menuitemcheckbox" aria-pressed="false"><span><b>Live captions</b><small>Show words as SARA speaks</small></span><i class="fr-switch" aria-hidden="true"></i></button>
            <button type="button" class="fr-mi fr-sw" id="frSpkMute" role="menuitemcheckbox" aria-pressed="false" aria-label="Mute SARA&#39;s voice"><span><b>Mute SARA&#39;s voice</b><small>Replies appear as text only</small></span><i class="fr-switch" aria-hidden="true"></i></button>
            <button type="button" class="fr-mi fr-sw" id="frMicMute" role="menuitemcheckbox" aria-pressed="false" aria-label="Mute microphone"><span><b>Mute microphone</b><small>SARA won&#39;t listen</small></span><i class="fr-switch" aria-hidden="true"></i></button>
            <hr>
            <button type="button" class="fr-mi" id="frHist" role="menuitem" aria-expanded="false" aria-controls="frMsgs"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h10"/></svg><span><b>Conversation</b><small>Show the transcript</small></span><b class="fr-count" id="frCount" hidden>0</b></button>
            <button type="button" class="fr-mi" id="frSetBtn" role="menuitem" aria-label="Friend settings" aria-expanded="false" aria-controls="frSettings"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="3"/><path d="M12 2v3M12 19v3M4.2 4.2l2.1 2.1M17.7 17.7l2.1 2.1M2 12h3M19 12h3M4.2 19.8l2.1-2.1M17.7 6.3l2.1-2.1"/></svg><span><b>Settings</b><small>Voice, memory, voice check</small></span></button>
          </div>
        </div>
        <span class="fr-winbtns">
          <button type="button" class="fr-ibtn fr-wb" id="frMin" aria-label="Minimize SARA Friend" title="Minimize"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 12h14"/></svg></button>
          <button type="button" class="fr-ibtn fr-wb" id="frMax" aria-label="Maximize SARA Friend" aria-pressed="false" title="Maximize"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 3H5a2 2 0 0 0-2 2v3M16 3h3a2 2 0 0 1 2 2v3M8 21H5a2 2 0 0 1-2-2v-3M16 21h3a2 2 0 0 0 2-2v-3"/></svg></button>
          <button type="button" class="fr-ibtn fr-wb tw-x" data-close title="Close" aria-label="Close SARA Friend"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg></button>
        </span>
      </header>
      <button type="button" class="fr-mini" id="frMiniBar" aria-label="Restore SARA Friend" hidden>
        <span class="fr-mini-orb" aria-hidden="true"></span><span class="fr-mini-text"><b>SARA</b><small id="frMiniState">Ready</small></span>
        <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 3h6v6M9 21H3v-6M21 3l-7 7M3 21l7-7"/></svg>
      </button>
      <div class="fr-body">
        <div class="fr-stage">
          <button type="button" class="fr-orb" id="frOrb" data-state="idle" aria-label="Talk to SARA">
            <span class="fr-halo" aria-hidden="true"></span>
            <span class="fr-ring r1"></span><span class="fr-ring r2"></span>
            <span class="fr-core"><i class="fr-blob b1"></i><i class="fr-blob b2"></i><i class="fr-blob b3"></i><span class="fr-core-glow"></span></span>
            <span class="fr-wave" aria-hidden="true"><i></i><i></i><i></i><i></i><i></i></span>
          </button>
          <div class="fr-viz" id="frViz" aria-hidden="true"></div>
          <div class="fr-state"><b id="frState" aria-live="polite">Ready</b><small id="frHint">Tap the mic and start talking</small></div>
          <div class="fr-caption" id="frCaption" aria-live="polite" hidden><span class="fr-cap-who" id="frCapWho">SARA</span><button type="button" class="fr-cap-fix" id="frCapFix" hidden title="Correct what SARA heard">✎ Edit</button><p id="frCapText" dir="auto"></p></div>
          <div class="fr-actions fr-cap-acts" id="frCapActs" hidden></div>
        </div>
        <div class="fr-msgs" id="frMsgs" role="log" aria-live="polite" aria-label="Conversation with SARA Friend">
          <div class="fr-empty" id="frEmpty">
            <span class="fr-empty-orb" aria-hidden="true"></span>
            <p><b>Hi! Main SARA hoon, aapki AI friend.</b> Baat karein, kahani sunein, shayari, jokes, games, ya trip plan karein.</p>
            <p class="fr-small">I'm an AI companion: I can chat and help, but I'm not a person.</p>
          </div>
        </div>
        <div class="fr-music" id="frMusic" hidden role="region" aria-label="Now playing" data-playing="0">
          <div class="fr-mu-row">
            <span class="fr-mu-artw"><img class="fr-mu-art" id="frMuArt" alt="" width="52" height="52" referrerpolicy="no-referrer" decoding="async"></span>
            <div class="fr-mu-info"><b id="frMuTitle">—</b><small><span id="frMuArtist"></span><a id="frMuSrc" target="_blank" rel="noopener noreferrer"></a></small></div>
            <div class="fr-mu-btns">
              <button type="button" class="fr-mu-b" id="frMuPrev" aria-label="Previous song" title="Previous"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M6 5h2v14H6zM20 5v14L9 12z"/></svg></button>
              <button type="button" class="fr-mu-b fr-mu-play" id="frMuPlay" aria-label="Play music" data-on="0"><svg class="i-play" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M8 5v14l11-7z"/></svg><svg class="i-pause" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M7 5h4v14H7zM13 5h4v14h-4z"/></svg></button>
              <button type="button" class="fr-mu-b" id="frMuNext" aria-label="Next song" title="Next"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M16 5h2v14h-2zM4 5v14l11-7z"/></svg></button>
              <button type="button" class="fr-mu-b fr-mu-more" id="frMuMore" aria-label="Queue and more controls" aria-expanded="false" aria-controls="frMuX" title="Queue"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 7h12M4 12h12M4 17h8M18 15v6M15 18h6"/></svg></button>
            </div>
          </div>
          <div class="fr-mu-prog"><span id="frMuCur">0:00</span><input type="range" id="frMuSeek" min="0" max="1000" value="0" aria-label="Song position"><span id="frMuDur">0:00</span></div>
          <div class="fr-mu-x" id="frMuX" hidden>
            <div class="fr-mu-tools">
              <label class="fr-mu-vol" title="Volume"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M11 5 6 9H2v6h4l5 4zM15.5 8.5a5 5 0 0 1 0 7"/></svg><input type="range" id="frMuVol" min="5" max="100" value="80" aria-label="Music volume"></label>
              <button type="button" class="fr-mu-t" id="frMuShuf" aria-pressed="false" aria-label="Shuffle" title="Shuffle"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M16 3h5v5M4 20 21 3M21 16v5h-5M15 15l6 6M4 4l5 5"/></svg></button>
              <button type="button" class="fr-mu-t" id="frMuRep" aria-pressed="false" aria-label="Repeat" title="Repeat: off"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17 2l4 4-4 4M3 11V9a3 3 0 0 1 3-3h15M7 22l-4-4 4-4M21 13v2a3 3 0 0 1-3 3H3"/></svg></button>
              <button type="button" class="fr-mu-t fr-mu-stop" id="frMuStop" aria-label="Stop music" title="Stop"><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="6" y="6" width="12" height="12" rx="2"/></svg></button>
            </div>
            <ol class="fr-mu-q" id="frMuQ" aria-label="Up next"></ol>
          </div>
        </div>
        <div class="fr-quick" id="frQuick" role="group" aria-label="Quick options">
          <button type="button" data-say="story">Stories</button>
          <button type="button" data-say="music">Music</button>
          <button type="button" data-say="joke">Jokes</button>
          <button type="button" data-say="shayari">Shayari</button>
          <button type="button" data-say="travel">Travel</button>
          <button type="button" data-say="game">Games</button>
        </div>
        <div class="fr-confirm" id="frConfirm" hidden role="alertdialog" aria-labelledby="frConfirmText">
          <p id="frConfirmText"></p>
          <div><button type="button" class="fr-yes" id="frYes">Haan / Yes</button><button type="button" id="frNo">Nahi / No</button></div>
        </div>
        <div class="fr-ctrls" role="group" aria-label="Voice controls">
          <button type="button" class="fr-cbtn" id="frCam" aria-label="Open camera" title="Camera"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M23 19a2 2 0 0 1-2 2H3a2 2 0 0 1-2-2V8a2 2 0 0 1 2-2h4l2-3h6l2 3h4a2 2 0 0 1 2 2z"/><circle cx="12" cy="13" r="4"/></svg></button>
          <button type="button" class="fr-cbtn" id="frKbd" aria-label="Type instead (Text mode)" title="Type instead"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="5" width="20" height="14" rx="2.5"/><path d="M6 9h.01M10 9h.01M14 9h.01M18 9h.01M6 13h.01M18 13h.01M9 13h6M8 16.5h8"/></svg></button>
          <button type="button" class="fr-mic" id="frMic" aria-label="Talk: tap to speak, hold to push-to-talk" aria-pressed="false"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2.5" width="6" height="11.5" rx="3"/><path d="M5.5 10.5a6.5 6.5 0 0 0 13 0M12 17v4M8.5 21h7"/></svg></button>
          <span class="fr-slot">
            <button type="button" class="fr-cbtn fr-stop" id="frStop" aria-label="Stop" title="Stop" hidden><svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><rect x="7" y="7" width="10" height="10" rx="2"/></svg></button>
            <button type="button" class="fr-cbtn" id="frReplay" aria-label="Replay last answer" title="Replay last answer" disabled><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 12a9 9 0 1 0 3-6.7L3 8M3 3v5h5"/></svg></button>
          </span>
          <button type="button" class="fr-cbtn fr-end" id="frEnd" aria-label="End conversation" title="End conversation"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M18 6 6 18M6 6l12 12"/></svg></button>
        </div>
        <form class="fr-bar" id="frForm" autocomplete="off">
          <button type="button" class="fr-tmic fr-tovoice" id="frVoiceBtn" aria-label="Back to Voice mode" title="Voice mode"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M4 10v4M8 7v10M12 4v16M16 7v10M20 10v4"/></svg></button>
          <textarea id="frInput" rows="1" maxlength="2000" dir="auto" placeholder="Message SARA…" aria-label="Message SARA Friend" enterkeyhint="send"></textarea>
          <button type="button" class="fr-tmic" id="frMicText" aria-label="Dictate a message" title="Dictate"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2.5" width="6" height="11.5" rx="3"/><path d="M5.5 10.5a6.5 6.5 0 0 0 13 0M12 17v4M8.5 21h7"/></svg></button>
          <button type="submit" class="fr-send" id="frSend" aria-label="Send"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 19V5M5 12l7-7 7 7"/></svg></button>
        </form>
      </div>
      <div class="fr-settings" id="frSettings" hidden role="dialog" aria-label="SARA Friend settings">
        <div class="fr-set-head"><b>Friend settings</b><button type="button" class="fr-ibtn" id="frSetClose" aria-label="Close settings">×</button></div>
        <div class="fr-set-body">
          <h4>Language &amp; voice</h4>
          <label class="fr-row">Language <select id="frSetLang" aria-label="Conversation language"><option value="auto">Auto</option><option value="hinglish">Hinglish</option><option value="hi">हिंदी (Hindi)</option><option value="en">English</option><option value="ur">اردو (Urdu)</option><option value="roman_ur">Roman Urdu</option></select></label>
          <label class="fr-row">SARA's voice <select id="frNeural" aria-label="SARA's voice"><option value="">Auto (recommended for each language)</option></select></label>
          <div class="fr-row" role="radiogroup" aria-label="Speaking speed">Speed <span class="fr-speed" id="frSpeed"><button type="button" data-speed="slow" role="radio">Slow</button><button type="button" data-speed="natural" role="radio">Natural</button><button type="button" data-speed="fast" role="radio">Fast</button></span></div>
          <p class="fr-small" id="frLangNow" aria-live="polite">Language: Auto · Voice: Auto</p>
          <div class="fr-vcheck"><button type="button" id="frVoiceTest">Test voice</button><button type="button" id="frSetReset">Reset to defaults</button><span class="fr-small" id="frVoiceTestOut" aria-live="polite"></span></div>
          <label class="fr-row">Backup voice <select id="frVoice"><option value="">Automatic (by language)</option></select></label>
          <p class="fr-small" id="frVoiceNote"></p>
          <h4>Memory</h4>
          <div class="fr-mem-modes" role="radiogroup" aria-label="Memory">
            <label><input type="radio" name="frMem" value="off"> Off</label>
            <label><input type="radio" name="frMem" value="session" checked> This session only</label>
            <label><input type="radio" name="frMem" value="device"> Save on this device</label>
          </div>
          <p class="fr-small">Memories stay in this browser and are sent with your messages so SARA can use them. Passwords, PINs, keys and exact locations are never saved. Say "yaad rakhna ki…" / "remember that…" to add one.</p>
          <form class="fr-mem-add" id="frMemAdd"><input id="frMemNew" maxlength="200" placeholder="Add something to remember" aria-label="New memory"><button type="submit">Add</button></form>
          <ul class="fr-mem-list" id="frMemList"></ul>
          <div class="fr-set-actions"><button type="button" id="frMemClear">Clear all memories</button><button type="button" id="frChatClear">Clear conversation</button></div>
          <p class="fr-small" id="frModelNote"></p>
        </div>
      </div>
    </section>

    <!-- SARA Smart Camera workspace: the browser's own camera (getUserMedia),
         opened visibly for every camera command. Nothing is recorded or uploaded
         unless the user taps "Analyze" and agrees. -->
    <div class="cam-backdrop" id="camBackdrop" hidden></div>
    <section class="cam-ws" id="camWs" hidden role="dialog" aria-modal="true" aria-label="Camera">
      <header class="cw-head">
        <button type="button" class="cw-btn" id="cwBack" aria-label="Back"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M15 18l-6-6 6-6"/></svg></button>
        <span class="cw-live" id="cwLive" data-on="0"><i aria-hidden="true"></i><b id="cwState">Camera</b></span>
        <span class="cw-sp"></span>
        <button type="button" class="cw-friend" id="cwFriend" hidden data-state="idle" title="Back to the SARA Friend chat (closes the camera)"><i aria-hidden="true">💖</i><b id="cwFriendState">SARA Friend</b></button>
        <button type="button" class="cw-btn" id="cwMin" aria-label="Minimize camera" title="Minimize"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M5 18h14"/></svg></button>
        <button type="button" class="cw-btn" id="cwFull" aria-label="Fullscreen" title="Fullscreen"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8 3H3v5M16 3h5v5M8 21H3v-5M16 21h5v-5"/></svg></button>
        <button type="button" class="cw-btn cw-close" id="cwClose" aria-label="Close camera" title="Close camera"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M6 6l12 12M18 6 6 18"/></svg></button>
      </header>
      <div class="cw-stage" id="cwStage">
        <video id="cwVideo" autoplay muted playsinline aria-label="Live camera preview"></video>
        <div class="cw-loading" id="cwLoading"><span class="cw-spin" aria-hidden="true"></span><span>Starting camera…</span></div>
        <div class="cw-error" id="cwError" hidden role="alert"><b id="cwErrTitle"></b><p id="cwErrText"></p><button type="button" id="cwRetry">Try again</button></div>
        <img class="cw-shot" id="cwShot" hidden alt="Captured photo">
        <div class="cw-shotbar" id="cwShotBar" hidden>
          <a id="cwSave" download="sara-photo.jpg" href="#">Save photo</a>
          <button type="button" id="cwShotAsk">Ask SARA</button>
          <button type="button" id="cwDiscard">Discard</button>
        </div>
        <div class="cw-consent" id="cwConsent" hidden role="alertdialog" aria-labelledby="cwConsentText">
          <p id="cwConsentText">Send <b>one photo</b> from your camera to Google Gemini so SARA can describe it? It isn't saved by SARA.</p>
          <div><button type="button" class="cw-yes" id="cwConsentYes">Send one photo</button><button type="button" id="cwConsentNo">Cancel</button></div>
        </div>
        <div class="cw-caption" id="cwCaption" hidden aria-live="polite"></div>
      </div>
      <div class="cw-controls">
        <button type="button" class="cw-cbtn" id="cwMirror" aria-pressed="true" title="Mirror"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3v18M8 7 3 12l5 5V7zM16 7l5 5-5 5V7z"/></svg><span>Mirror</span></button>
        <button type="button" class="cw-cbtn" id="cwSwitch" title="Switch camera"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 7h-3l-2-3H9L7 7H4a1 1 0 0 0-1 1v11a1 1 0 0 0 1 1h16a1 1 0 0 0 1-1V8a1 1 0 0 0-1-1z"/><path d="M9 13a3 3 0 0 1 5-2.2M15 13a3 3 0 0 1-5 2.2M14 9v2h-2M10 17v-2h2"/></svg><span>Switch</span></button>
        <button type="button" class="cw-shutter" id="cwShutter" aria-label="Take photo"><span></span></button>
        <button type="button" class="cw-cbtn cw-ai" id="cwVision" title="Ask SARA what's in front of the camera"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l1.8 4.7L18.5 9.5 13.8 11.3 12 16l-1.8-4.7L5.5 9.5l4.7-1.8z"/><path d="M19 15l.8 2.2L22 18l-2.2.8L19 21l-.8-2.2L16 18l2.2-.8z"/></svg><span>Analyze</span></button>
        <button type="button" class="cw-cbtn" id="cwMic" aria-pressed="false" title="Voice command"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/></svg><span>Voice</span></button>
      </div>
      <div class="cw-foot">
        <select id="cwDevice" aria-label="Camera device" hidden></select>
        <label class="cw-keep"><input type="checkbox" id="cwKeep"> Keep preview when minimized</label>
      </div>
    </section>
    <div class="cw-pip" id="cwPip" hidden><video id="cwPipVideo" autoplay muted playsinline aria-label="Camera preview (minimized)"></video><button type="button" id="cwPipOpen" aria-label="Open camera">⤢</button><button type="button" id="cwPipClose" aria-label="Close camera">✕</button></div>

    <div class="dashboard">
      <!-- Header -->
      <div class="glass-panel header" id="headerPanel">
        <div class="header-title" id="brandTitle" style="cursor: pointer;" title="Click to change user / voice">
          <svg width="24" height="24" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="stroke: var(--neon-green);"><polygon points="12 2 2 7 12 12 22 7 12 2"></polygon><polyline points="2 17 12 22 22 17"></polyline><polyline points="2 12 12 17 22 12"></polyline></svg>
          <span>SARA_OS<small class="brand-sub">AI VOICE ASSISTANT</small></span>
        </div>
        <div style="display: flex; gap: 12px; align-items: center;">
          <div class="header-actions" role="toolbar" aria-label="Quick settings">
          <button id="autoMicToggle" class="btn" style="padding: 6px 10px; font-size: 12px; font-weight: 700; letter-spacing: 1px; background: transparent; cursor: pointer;" title="Auto mic: listen again after every answer">
            🎙️ AUTO OFF
          </button>
          <button id="voiceToggle" class="btn" style="padding: 6px 12px; font-size: 16px; background: transparent; border: none; cursor: pointer;" title="Voice output on/off">
            🔊
          </button>
          <button id="btBtn" class="btn" style="padding: 6px 10px; background: transparent; border: none; cursor: pointer; color: #60a5fa;" title="Bluetooth devices" aria-label="Bluetooth devices">
            <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6.5 6.5 17.5 17.5 12 23 12 1 17.5 6.5 6.5 17.5"></polyline></svg>
          </button>
          <button id="acBtn" class="btn" type="button" style="padding: 6px 10px; background: transparent; border: none; cursor: pointer; color: #22d3ee;" aria-label="AC control"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 2v20M4.9 6l14.2 12M19.1 6 4.9 18M9 3.5l3 2.5 3-2.5M9 20.5l3-2.5 3 2.5"/></svg></button>
          <button id="radioBtn" class="btn" type="button" style="padding: 6px 10px; background: transparent; border: none; cursor: pointer; color: #f472b6;" aria-label="FM Radio"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="8" width="20" height="13" rx="2.5"/><path d="M7 8 17 3"/><circle cx="8" cy="14.5" r="3"/><path d="M15 12h4M15 15h4M15 18h2"/></svg></button>
          <button id="skillsBtn" class="btn skills-btn" type="button" title="Sara kya kya kar sakti hai" aria-label="Skills">⚡ <span>Skills</span></button>
          <button id="quranBtn" class="btn" type="button" style="padding: 6px 10px; background: transparent; border: none; cursor: pointer; color: #fbbf24;" title="Quran · Tilawat" aria-label="Quran"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M2 5c3-1.5 6.5-1.5 10 1 3.5-2.5 7-2.5 10-1v14c-3-1.5-6.5-1.5-10 1-3.5-2.5-7-2.5-10-1z"/><path d="M12 6v14"/></svg></button>
          <button id="phoneBtn" class="btn" type="button" style="padding: 6px 10px; background: transparent; border: none; cursor: pointer; color: #34d399;" title="Phone se input do" aria-label="Phone input"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="6" y="2" width="12" height="20" rx="2.5"/><path d="M11 18h2"/></svg></button>
          <button id="noteBtn" class="btn" type="button" style="padding: 6px 10px; font-size: 15px; background: transparent; border: none; cursor: pointer;" title="Notebook" aria-label="Notebook">📒</button>
          <button id="calcBtn" class="btn" type="button" style="padding: 6px 10px; font-size: 15px; background: transparent; border: none; cursor: pointer;" title="Calculator" aria-label="Calculator">🧮</button>
          <button id="friendBtn" class="btn" type="button" style="padding: 6px 10px; font-size: 15px; background: transparent; border: none; cursor: pointer;" title="SARA Friend · AI companion" aria-label="SARA Friend">💖</button>
          <button id="mapsBtn" class="btn" type="button" style="padding: 6px 10px; font-size: 15px; background: transparent; border: none; cursor: pointer;" title="Maps · Navigation" aria-label="Maps and navigation">🗺️</button>
          <button id="themeToggle" class="btn" style="padding: 6px 12px; font-size: 16px; background: transparent; border: none; cursor: pointer;" title="Toggle Theme">
            🌓
          </button>
          </div>
          <div class="status-indicator">
            <span class="dot" id="connDot"></span>
            <span id="connStatus">ONLINE</span>
          </div>
          <button type="button" class="m-only m-hbtn" id="mSettingsBtn" title="Settings" aria-label="Settings">⚙️</button>
          <button type="button" class="m-only m-hbtn" id="mMenuBtn" title="Menu" aria-label="Open menu" aria-expanded="false" aria-controls="mNav">☰</button>
        </div>
      </div>

      <!-- Left Sidebar: Controls -->
      <div class="glass-panel controls-area" id="controlsPanel">
        <h4 class="panel-title">Command Interface</h4>
        
        <div class="control-group">
          <label>Voice Recognition Model</label>
          <select id="langSelect">
            <option value="en-IN">English (India)</option>
            <option value="hi-IN">Hindi (हिंदी)</option>
            <option value="ur-IN">Urdu (اردو)</option>
          </select>
        </div>

        <div class="control-group">
          <label for="replyLangSelect">Sara ki bhasha (jawab)</label>
          <select id="replyLangSelect">
            <option value="hi">हिंदी (Hindi)</option>
            <option value="en">English</option>
            <option value="auto">Auto (jaisa aap bolein)</option>
          </select>
        </div>

        <div class="control-group">
          <label>Video Input Source</label>
          <select id="cameraSelect">
            <option value="">Default Camera</option>
          </select>
        </div>

        <div class="control-group">
          <label>Terminal Input</label>
          <input type="text" id="cmdInput" placeholder="Type a command, e.g. weather today" autocomplete="off">
          <div class="row-actions">
            <button class="btn" id="voiceBtn" title="Voice Search">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 1a3 3 0 0 0-3 3v8a3 3 0 0 0 6 0V4a3 3 0 0 0-3-3z"></path><path d="M19 10v2a7 7 0 0 1-14 0v-2"></path><line x1="12" y1="19" x2="12" y2="23"></line><line x1="8" y1="23" x2="16" y2="23"></line></svg>
            </button>
            <button class="btn" id="runBtn" style="flex: 3;">Execute</button>
          </div>
          <div id="status" style="font-size: 11px; color: var(--text-secondary); margin-top: 5px;">SYS_READY: Awaiting input...</div>
        </div>

        <!-- Today's headlines (Google News, India) in English or Hindi. -->
        <div class="control-group news-group">
          <div class="news-head">
            <label><i class="news-live"></i>Today's News</label>
            <div class="news-tabs" role="tablist" aria-label="News language">
              <button type="button" role="tab" data-lang="en">EN</button>
              <button type="button" role="tab" data-lang="hi">हिंदी</button>
            </div>
          </div>
          <ul id="newsList" class="news-list" aria-live="polite"></ul>
          <div class="news-foot">
            <span id="newsUpdated">Loading...</span>
            <button type="button" id="newsRefresh" class="news-refresh" title="Refresh">↻</button>
          </div>
        </div>

        <div class="control-group" style="margin-top: auto; margin-bottom: 0;">
          <label style="color: #60a5fa;">Ask AI</label>
          <input type="text" id="aiInput" class="input-ai" placeholder="Ask anything..." autocomplete="off">
          <div class="row-actions">
            <button class="btn btn-ai" id="aiBtn" style="width: 100%;">
              <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="M12 2a10 10 0 1 0 10 10H12V2z"></path><path d="M12 12 2.1 7.1"></path><path d="M12 12l9.9 4.9"></path></svg>
              Process AI Task
            </button>
          </div>
        </div>
      </div>

      <!-- Main Area: Monitors -->
      <div class="main-area" id="mainPanel">
        <div class="glass-panel feed-panel" id="feedPanel" style="padding: 15px;">
          <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
            <h4 class="panel-title" style="margin-bottom: 0;">Live Video Feed</h4>
            <div style="display: flex; align-items: center; gap: 12px;">
              <label style="display: flex; align-items: center; gap: 8px; font-size: 11px; color: var(--text-secondary); cursor: pointer; text-transform: uppercase;">
                <input type="checkbox" id="camToggle" style="width: 16px; height: 16px; margin: 0; padding: 0; accent-color: var(--neon-green); cursor: pointer;">
                Camera Power
              </label>
              <button id="camOffBtn" class="btn" type="button" style="padding: 5px 12px; font-size: 11px;">⏻ Camera Off</button>
              <button id="maxBtn" class="btn" type="button" style="padding: 5px 10px; font-size: 13px;" title="Full screen (Esc to exit)" aria-pressed="false">⛶</button>
            </div>
          </div>
          <div class="video-wrap">
            <div class="video-overlay"></div>
            <!-- AI visual shown while the camera is off (camera code hides it). -->
            <div id="noSignal" class="ai-visual" data-state="idle">
              <canvas id="aiCanvas" aria-hidden="true"></canvas>
              <div class="ai-visual-label">
                <span class="ai-visual-name">SARA_CORE</span>
                <span id="aiVisualState" class="ai-visual-state">IDLE</span>
              </div>
              <!-- Date, time, location + map and sound buttons (globe screen). -->
              <div class="globe-info" id="globeInfo">
                <div class="gi-row gi-when">
                  <span id="giDate">--</span><i class="gi-sep"></i><b id="giTime">--:--:--</b>
                </div>
                <div class="gi-row gi-where">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 22s7-6.2 7-12a7 7 0 0 0-14 0c0 5.8 7 12 7 12z"/><circle cx="12" cy="10" r="2.5"/></svg>
                  <span id="giPlace">Locating...</span>
                  <button type="button" class="gi-btn" id="giMapBtn" title="Show map" aria-label="Show map" aria-expanded="false">🗺️</button>
                  <button type="button" class="gi-btn" id="giSoundBtn" title="Sound effects on/off" aria-label="Sound effects">🔊</button>
                  <button type="button" class="gi-btn" id="giMusicBtn" title="Soft background music on/off" aria-label="Background music">🎵</button>
                </div>
                <div class="gi-row gi-bt" id="giBt" title="Bluetooth">
                  <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6.5 6.5 17.5 17.5 12 23 12 1 17.5 6.5 6.5 17.5"/></svg>
                  <i class="gi-bt-dot"></i><span id="giBtText">Checking...</span>
                </div>
                <div class="gi-map" id="giMap" hidden>
                  <div class="gi-map-head">
                    <span>LOCATION MAP</span>
                    <a id="giMapOpen" target="_blank" rel="noopener" title="Open full map">↗</a>
                    <button type="button" id="giMapClose" title="Close map" aria-label="Close map">×</button>
                  </div>
                  <!-- The frame is taller than its window so OSM's own link bar
                       is cropped off; the required credit is in our footer. -->
                  <div class="gi-map-view"><iframe id="giMapFrame" title="Location map" referrerpolicy="no-referrer"></iframe></div>
                  <div class="gi-map-foot" id="giMapFoot">--</div>
                </div>
              </div>
            </div>
            <video id="videoBlur" autoplay playsinline muted aria-hidden="true" tabindex="-1"></video>
            <video id="video" autoplay playsinline muted style="display: none; position: relative; z-index: 0;"></video>
            <!-- Animated HUD frame over the feed (purely decorative). -->
            <div class="feed-hud" aria-hidden="true">
              <div class="hud-boot"></div>
              <div class="hud-scan"></div>
              <span class="hud-corner tl"></span><span class="hud-corner tr"></span>
              <span class="hud-corner bl"></span><span class="hud-corner br"></span>
              <div class="hud-reticle">
                <svg viewBox="0 0 200 200" fill="none" stroke="currentColor">
                  <circle class="ring-a" cx="100" cy="100" r="92" stroke-width="1.5" stroke-dasharray="40 18 6 18" opacity="0.8"/>
                  <circle class="ring-b" cx="100" cy="100" r="78" stroke-width="1" stroke-dasharray="3 7" opacity="0.6"/>
                  <g class="ticks" stroke-width="2" opacity="0.9">
                    <path d="M100 2v16M100 182v16M2 100h16M182 100h16"/>
                    <path d="M92 100h16M100 92v16" stroke-width="1"/>
                  </g>
                </svg>
              </div>
              <canvas id="faceCanvas" class="face-canvas"></canvas>
              <div class="hud-tag top-left">
                <span><i class="hud-live-dot"></i><b id="hudMode">STANDBY</b></span>
                <span id="hudClock">--:--:--</span>
                <span id="hudTrack"></span>
              </div>
              <div class="hud-tag top-right hud-geo">
                <span id="hudStamp"></span>
                <span>IP&nbsp; <b id="hudIp">--</b></span>
                <span>GEO <b id="hudGeo">LOCATING...</b></span>
                <span id="hudPlace"></span>
              </div>
              <div class="hud-tag bottom-right">
                <span id="hudFaces"></span>
                <span id="hudRes">NO_SIGNAL</span>
                <span>SIG<span class="hud-bars"><i></i><i></i><i></i><i></i></span></span>
              </div>
            </div>
            <!-- On-screen Bluetooth alert (connect / disconnect), camera + globe. -->
            <div class="bt-toast" id="btToast" role="status" aria-live="polite"></div>
            <!-- Info card beside the face circle, built from what the user types
                 (link / name / question). The face is never used for lookup. -->
            <div class="pcard-wrap" id="pcardWrap">
              <form class="pcard-search collapsed" id="pcardForm" autocomplete="off">
                <button type="button" class="pcard-toggle" id="pcardToggle" title="Look up a link, name or question" aria-label="Open search" aria-expanded="false">🔍</button>
                <input id="pcardInput" type="text" placeholder="Paste a profile link, a name or a question" aria-label="Look up a link, name or question">
                <button type="submit">Show</button>
              </form>
              <div class="pcard" id="pcard" hidden></div>
            </div>
            <!-- Stage: the news board shown over the feed ("news dikhao");
                 the camera shrinks to a corner. -->
            <div id="stage" class="stage" hidden>
              <div class="stage-bar">
                <span class="stage-kind" id="stageKind">WEB</span>
                <span class="stage-title" id="stageTitle"></span>
                <a id="stageOpen" class="stage-btn" target="_blank" rel="noopener" title="Open in a new tab">↗</a>
                <button id="stageClose" class="stage-btn" type="button" title="Close (back to camera)">✕</button>
              </div>
              <div class="stage-body" id="stageBody"></div>
            </div>
          </div>
        </div>

        <div class="top-view">
          <div class="glass-panel log-panel" style="padding: 15px;">
            <h4 class="panel-title">System Logs</h4>
            <div class="log-split">
              <section class="log-part" aria-label="Activity log">
                <div class="log-head">
                  <span class="log-dot act"></span><b>ACTIVITY</b>
                  <span class="log-sub">Sara ke kaam</span>
                  <button type="button" class="log-btn" id="actClear" title="Activity log saaf karein">Clear</button>
                </div>
                <pre id="logs"></pre>
              </section>
              <section class="log-part" aria-label="Backend log">
                <div class="log-head">
                  <span class="log-dot be"></span><b>BACKEND</b>
                  <span class="log-badge warn" id="beWarn" hidden></span>
                  <span class="log-badge err" id="beErr" hidden></span>
                  <label class="log-only" title="Sirf warnings aur errors dikhayein"><input type="checkbox" id="beOnlyIssues"> Sirf errors</label>
                  <button type="button" class="log-btn" id="beClear" title="Backend log saaf karein">Clear</button>
                </div>
                <div class="be-logs" id="beLogs" role="log" aria-live="off"></div>
              </section>
            </div>
          </div>
          <div class="glass-panel" style="padding: 15px;">
            <h4 class="panel-title" style="color: #60a5fa;">AI Output</h4>
            <div class="proc-bar" id="procBar"></div>
            <!-- Song/naat player ("love song chalao", "youtube par ... chalao"). -->
            <div id="mediaPlayer" class="media-player" hidden>
              <div class="media-bar">
                <span class="media-eq" aria-hidden="true"><i></i><i></i><i></i><i></i></span>
                <span class="media-title"><small>NOW_PLAYING</small><b id="mediaTitle"></b></span>
                <a id="mediaOpen" class="media-btn" target="_blank" rel="noopener" title="Open on YouTube">YT ↗</a>
                <button id="mediaClose" class="media-btn" type="button" title="Stop">✕</button>
              </div>
              <div class="media-frame" id="mediaFrame"></div>
            </div>
            <!-- Playlist picker, shown for general requests ("gaana chalao"). -->
            <div id="mediaMenu" class="media-player" hidden>
              <div class="media-bar">
                <span class="media-eq" aria-hidden="true"><i></i><i></i><i></i><i></i></span>
                <span class="media-title"><small id="mediaMenuLabel">SELECT_PLAYLIST</small><b>Tap one, or say its number</b></span>
                <button id="mediaMenuClose" class="media-btn" type="button" title="Close">✕</button>
              </div>
              <ol id="mediaList" class="media-list"></ol>
            </div>
            <pre id="aiBrain">Awaiting task sequence...</pre>
            <!-- Live face / person detections from the camera feed. -->
            <div class="detect-box" id="detectBox">
              <div class="detect-box-head">
                <span class="detect-box-title"><i class="detect-dot"></i>Live detections</span>
                <span class="detect-count" id="detectCount" title="Detections this session">0</span>
                <button class="detect-clear" id="detectClear" type="button">Clear</button>
              </div>
              <ol class="detect-list" id="detectToasts" aria-live="polite">
                <li class="detect-empty">No detections yet. Turn on the camera to start.</li>
              </ol>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Bluetooth screen: search, list, pair, connect ("bluetooth kholo"). -->
    <div id="btScreen" class="bt-screen" hidden>
      <div class="bt-card" role="dialog" aria-modal="true" aria-labelledby="btTitle">
        <div class="bt-head">
          <span class="bt-logo"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><polyline points="6.5 6.5 17.5 17.5 12 23 12 1 17.5 6.5 6.5 17.5"></polyline></svg></span>
          <h3 id="btTitle">Bluetooth</h3>
          <label class="bt-switch" title="Bluetooth on/off">
            <input type="checkbox" id="btRadio" aria-label="Bluetooth on or off"><span></span>
          </label>
          <button id="btScan" class="btn bt-scan" type="button">⟳ Search</button>
          <button id="btClose" class="stage-btn" type="button" title="Close (Esc)">✕</button>
        </div>
        <div class="bt-progress" aria-hidden="true"><i id="btBar"></i></div>
        <p id="btStatus" class="bt-status" aria-live="polite"></p>
        <div id="btPrompt" class="bt-prompt" hidden></div>
        <div class="bt-body">
          <h4 class="bt-sec">Paired devices</h4>
          <ul id="btPaired" class="bt-list"></ul>
          <h4 class="bt-sec">Nearby devices <span id="btNearbyCount"></span></h4>
          <ul id="btNearby" class="bt-list"></ul>
        </div>
      </div>
    </div>


    <!-- AC screen: Blue Star Smart AC control ("ac kholo"). -->
    <div id="acScreen" class="ac-screen" hidden>
      <div class="ac-app" id="acCard" role="dialog" aria-modal="true" aria-labelledby="acTitle">
        <aside class="ac-side">
          <div class="ac-brand">
            <span class="ac-star"><svg width="20" height="20" viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2.5l2.8 6.3 6.7.6-5.1 4.5 1.5 6.6L12 16.9l-5.9 3.6 1.5-6.6L2.5 9.4l6.7-.6z"/></svg></span>
            <div><b>BLUE STAR</b><small>Smart AC · via Sara</small></div>
          </div>
          <nav class="ac-nav" id="acNav" aria-label="AC sections">
            <button type="button" data-view="all" class="on"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M3 11l9-8 9 8M5 10v10h14V10"/></svg>Dashboard</button>
            <button type="button" data-view="ctl"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/></svg>AC Control</button>
            <button type="button" data-view="sch"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><rect x="3.5" y="5" width="17" height="15" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/></svg>Schedule</button>
            <button type="button" data-view="en"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 2L4 14h7l-1 8 9-12h-7z"/></svg>Energy Monitor</button>
            <button type="button" data-view="hist"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg>History</button>
            <button type="button" data-view="rep"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M5 20V10M12 20V4M19 20v-7"/></svg>Report</button>
            <button type="button" data-view="dev"><svg width="17" height="17" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/></svg>Device Info</button>
          </nav>
          <div class="ac-side-ai">
            <b>AI Assistant</b>
            <small>Ask anything about your AC, or give it a command.</small>
            <button type="button" id="acAskGo">🎙 Ask Sara</button>
          </div>
        </aside>
        <main class="ac-main">
          <header class="ac-top">
            <div class="ac-grow">
              <h2 id="acTitle">Good Morning</h2>
              <p id="acSub">Your Blue Star AC is ready to keep you comfortable.</p>
            </div>
            <select id="acPick" hidden aria-label="Choose AC"></select>
            <span id="acLive" class="ac-live"><i></i><span><b>...</b><small>Blue Star cloud</small></span></span>
            <button id="acHome" class="ac-home" type="button" title="Back to Sara AI (say 'sara ai' or 'back')" aria-label="Back to Sara AI">← Sara AI</button>
            <button id="acClose" class="ac-x" type="button" title="Close (Esc)" aria-label="Close">✕</button>
          </header>
          <div id="acSetup" class="ac-setup" hidden></div>
          <div id="acMain" data-view="all" hidden>
            <div class="ac-g1">
              <section class="ac-panel ac-hero" id="acSecHero" aria-label="AC status">
                <div class="ac-hero-top">
                  <div class="ac-unit"><span>BLUE STAR</span><i></i></div>
                  <div class="ac-air"></div>
                  <div class="ac-pill-state">
                    <div><span class="dot"></span><span id="acOnText">AC is OFF</span></div>
                    <em id="acModeText">Standby</em>
                  </div>
                </div>
                <div class="ac-hero-mid">
                  <div class="ac-mini"><small>Room Temp.</small><b id="acRoom">--</b><span id="acRoomNote">--</span></div>
                  <div class="ac-dial-wrap" style="position: relative; z-index: 1;">
                    <div class="ac-dial">
                      <svg viewBox="0 0 240 240" aria-hidden="true">
                        <defs>
                          <linearGradient id="acGrad" x1="0" y1="1" x2="1" y2="0">
                            <stop offset="0" style="stop-color: var(--ac-accent)"/>
                            <stop offset="1" style="stop-color: var(--ac-accent-2)"/>
                          </linearGradient>
                        </defs>
                        <g id="acTicks"></g>
                        <circle class="trk" cx="120" cy="120" r="100" fill="none" stroke-width="12" stroke-linecap="round" pathLength="100" stroke-dasharray="75 100" transform="rotate(135 120 120)"/>
                        <circle id="acArc" class="val" cx="120" cy="120" r="100" fill="none" stroke-width="12" stroke-linecap="round" pathLength="100" stroke-dasharray="0 100" transform="rotate(135 120 120)"/>
                      </svg>
                      <div class="ac-center">
                        <span class="snow"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M12 2v20M4.9 6l14.2 12M19.1 6 4.9 18"/></svg></span>
                        <span class="tgt"><span id="acTarget">--</span><sup>°C</sup></span>
                        <span class="lbl">Set Temperature</span>
                        <span class="rng">16°C - 30°C</span>
                      </div>
                    </div>
                    <button id="acMinus" class="ac-step l" type="button" aria-label="Lower temperature">−</button>
                    <button id="acPlus" class="ac-step r" type="button" aria-label="Raise temperature">+</button>
                  </div>
                  <div class="ac-mini"><small>Comfort</small><b id="acGap">--</b><span id="acGapNote">--</span></div>
                </div>
                <div class="ac-quick" id="acQuick">
                  <button type="button" class="ac-qb pw" id="qPower" aria-label="Power"><span class="ring"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" aria-hidden="true"><path d="M12 3v8"/><path d="M6.4 6.6a8 8 0 1 0 11.2 0"/></svg></span><b>Power</b><small id="qPowerV">Off</small></button>
                  <button type="button" class="ac-qb" id="qMode" aria-label="Change mode"><span class="ring">❄</span><b>Mode</b><small id="qModeV">--</small></button>
                  <button type="button" class="ac-qb" id="qFan" aria-label="Change fan speed"><span class="ring">🌀</span><b>Fan Speed</b><small id="qFanV">--</small></button>
                  <button type="button" class="ac-qb" id="qSwing" aria-label="Change swing"><span class="ring">≋</span><b>Swing</b><small id="qSwingV">--</small></button>
                  <button type="button" class="ac-qb" id="qTimer" aria-label="Change off timer"><span class="ring">⏱</span><b>Timer</b><small id="qTimerV">Off</small></button>
                </div>
              </section>
              <div class="ac-col">
                <section class="ac-panel" id="acSecCtl" aria-label="AC controls">
                  <h3><span class="ic"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M4 7h10M18 7h2M4 17h2M10 17h10"/><circle cx="16" cy="7" r="2"/><circle cx="8" cy="17" r="2"/></svg></span>AC Control</h3>
                  <p class="sub">Customize your comfort</p>
                  <div class="ac-tabs" id="acTabs" role="tablist"></div>
                  <div id="acTiles" class="ac-tiles"></div>
                </section>
                <section class="ac-panel" id="acSecDev" aria-label="Device information">
                  <h3><span class="ic"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><rect x="3.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="3.5" width="7" height="7" rx="1.5"/><rect x="3.5" y="13.5" width="7" height="7" rx="1.5"/><rect x="13.5" y="13.5" width="7" height="7" rx="1.5"/></svg></span>Device Information</h3>
                  <p class="sub">Your AC details</p>
                  <div class="ac-dev">
                    <dl id="acDevList"></dl>
                    <div class="ac-health" id="acHealth">
                      <span class="shield"><svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M12 3l8 3v6c0 5-3.5 8-8 9-4.5-1-8-4-8-9V6z"/><path d="M8.5 12l2.5 2.5 4.5-5"/></svg></span>
                      <b id="acHealthT">Working Perfectly</b>
                      <small id="acHealthS">No issues detected</small>
                      <small id="acUpd">--</small>
                    </div>
                  </div>
                </section>
              </div>
            </div>
            <div class="ac-g2" style="margin-top: 16px;">
              <section class="ac-panel" id="acSecEn" aria-label="Energy monitor">
                <h3><span class="ic"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 2L4 14h7l-1 8 9-12h-7z"/></svg></span>Energy Monitor</h3>
                <p class="sub">Estimated usage</p>
                <div class="ac-range" id="acEnRange"></div>
                <div class="ac-energy">
                  <div class="ac-ring">
                    <svg viewBox="0 0 120 120" aria-hidden="true"><circle class="trk" cx="60" cy="60" r="50" fill="none" stroke-width="9"/><circle id="acEnArc" class="val" cx="60" cy="60" r="50" fill="none" stroke-width="9" stroke-linecap="round" pathLength="100" stroke-dasharray="0 100" transform="rotate(-90 60 60)"/></svg>
                    <div><b id="acEnKwh">--</b><small>kWh (est.)</small></div>
                  </div>
                  <div class="ac-kv">
                    <div>Estimated Cost<b id="acEnCost">--</b></div>
                    <div>Avg. Daily Usage<b id="acEnAvg">--</b></div>
                    <div>Efficiency<b id="acEnEff">--</b></div>
                  </div>
                </div>
                <p class="ac-note" id="acEnNote"></p>
              </section>
              <section class="ac-panel" id="acSecHist" aria-label="Usage history">
                <div class="ac-head-row">
                  <div>
                    <h3><span class="ic"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg></span>Usage History</h3>
                    <p class="sub">Temperature &amp; operation log</p>
                  </div>
                  <select class="ac-sel" id="acHiSel" aria-label="History period">
                    <option value="1">Today</option><option value="7">7 Days</option><option value="30">30 Days</option>
                  </select>
                </div>
                <div id="acChartBox"></div>
                <div class="ac-sum icons">
                  <div><span class="ico"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/></svg></span><span><small>Total ON Time</small><b id="acSumOn">--</b></span></div>
                  <div><span class="ico"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M14 14.8V5a2 2 0 0 0-4 0v9.8a4 4 0 1 0 4 0z"/></svg></span><span><small>Avg. Temp.</small><b id="acSumTemp">--</b></span></div>
                  <div><span class="ico"><svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M13 2L4 14h7l-1 8 9-12h-7z"/></svg></span><span><small>Total Usage</small><b id="acSumKwh">--</b></span></div>
                </div>
              </section>
              <section class="ac-panel" id="acSecSch" aria-label="Smart schedule">
                <h3><span class="ic"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><rect x="3.5" y="5" width="17" height="15" rx="2.5"/><path d="M3.5 10h17M8 3v4M16 3v4"/></svg></span>Smart Schedule</h3>
                <p class="sub">Runs while Sara is running</p>
                <ul class="ac-rules" id="acRules"></ul>
                <button type="button" class="ac-add" id="acAddBtn">+ Add Schedule</button>
                <form class="ac-form" id="acForm" hidden>
                  <label class="wide">Name<input id="fName" maxlength="30" placeholder="Night Mode" required></label>
                  <label>Start<input id="fStart" type="time" value="22:00" required></label>
                  <label>Stop<input id="fEnd" type="time" value="06:00" required></label>
                  <label>Temperature °C<input id="fTemp" type="number" min="16" max="30" value="26" required></label>
                  <label>Mode<select id="fMode"><option value="cool">Cool</option><option value="dry">Dry</option><option value="fan">Fan</option><option value="auto">Auto</option></select></label>
                  <div class="row"><button type="button" id="fCancel">Cancel</button><button type="submit" class="go">Save</button></div>
                </form>
              </section>
              <section class="ac-panel" id="acSecAi" aria-label="AI assistant">
                <div class="ac-chat">
                  <h3><span class="ic">✦</span>Blue Star AI</h3>
                  <div class="ac-log" id="acLog" aria-live="polite"></div>
                  <div class="ac-chips" id="acChips"></div>
                  <form class="ac-ask" id="acAsk"><input id="acAskIn" placeholder="Type or speak..." autocomplete="off" maxlength="200" aria-label="Ask the AC assistant"><button type="button" class="mic" id="acMic" aria-label="Speak" title="Speak a command">🎙</button><button type="submit" aria-label="Send">➤</button></form>
                </div>
              </section>
            </div>
            <section class="ac-panel ac-wide" id="acSecRep" aria-label="Daily usage report">
              <h3><span class="ic"><svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" aria-hidden="true"><path d="M5 20V10M12 20V4M19 20v-7"/></svg></span>Daily Usage Report</h3>
              <p class="sub">How long the AC ran each day</p>
              <div class="ac-rep-head">
                <div class="ac-range" id="acRepRange"></div>
                <button type="button" class="ac-add ac-dl" id="acRepCsv">⬇ Download CSV</button>
              </div>
              <div id="acRepChart"></div>
              <div class="ac-sum" id="acRepSum">
                <div><small>Total ON Time</small><b id="acRepOn">--</b></div>
                <div><small>Avg. per Day</small><b id="acRepAvg">--</b></div>
                <div><small>Energy (est.)</small><b id="acRepKwh">--</b></div>
                <div><small>Cost (est.)</small><b id="acRepCost">--</b></div>
              </div>
              <div class="ac-tablewrap">
                <table class="ac-table" id="acRepTable">
                  <thead><tr><th>Date</th><th>AC ON</th><th>Energy</th><th>Cost</th><th>Set temp</th><th>Room temp</th></tr></thead>
                  <tbody id="acRepBody"></tbody>
                </table>
              </div>
              <p class="ac-note" id="acRepNote"></p>
            </section>
          </div>
          <p id="acMsg" class="ac-msg" aria-live="polite"></p>
        </main>
      </div>
    </div>
    <script>
      const htmlTag = document.documentElement;
      const themeToggleBtn = document.getElementById("themeToggle");
      if (localStorage.getItem("theme") === "light") {
        htmlTag.setAttribute("data-theme", "light");
      }
      themeToggleBtn.addEventListener("click", () => {
        if (htmlTag.getAttribute("data-theme") === "light") {
          htmlTag.removeAttribute("data-theme");
          localStorage.setItem("theme", "dark");
        } else {
          htmlTag.setAttribute("data-theme", "light");
          localStorage.setItem("theme", "light");
        }
      });

      const statusEl = document.getElementById("status");
      const logsEl = document.getElementById("logs");
      const videoEl = document.getElementById("video");
      const noSignal = document.getElementById("noSignal");

      // --- AI visual: animated core in the video panel -----------------------
      // States: idle (slow breathing), listening (cyan pulse), thinking (fast
      // violet spin), speaking (waveform driven by Sara's real voice when the
      // neural audio can be analysed, simulated otherwise).
      const aiVisual = (() => {
        const canvas = document.getElementById("aiCanvas");
        const stateEl = document.getElementById("aiVisualState");
        const ctx = canvas.getContext("2d");
        const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        const LABELS = { idle: "IDLE", listening: "LISTENING", thinking: "THINKING", speaking: "SPEAKING" };
        let state = "idle";
        let level = 0;          // smoothed loudness 0..1
        let analyser = null;    // set while neural audio is playing
        let freq = null;
        let audioCtx = null;
        let rafId = null;
        let spin = 0;
        let lastW = 0, lastH = 0;
        // Real-time extras: neuron flashes between nodes, data rising from the
        // pedestal, and live readouts (uptime + measured frame rate).
        let flashes = [], lastFlash = 0, globeShift = 0, radarRev = null;
        // Compass heading in degrees (0 = north). Phones / tablets with a
        // magnetometer report it; laptops usually don't, so it stays north-up.
        let heading = 0, targetHeading = 0, hasCompass = false;
        function onOrientation(e) {
          let h = null;
          if (typeof e.webkitCompassHeading === "number") h = e.webkitCompassHeading;
          else if (e.absolute && typeof e.alpha === "number") h = 360 - e.alpha;
          if (h != null && !Number.isNaN(h)) { targetHeading = h; hasCompass = true; }
        }
        window.addEventListener("deviceorientationabsolute", onOrientation);
        window.addEventListener("deviceorientation", onOrientation);
        const risers = Array.from({ length: 28 }, () => ({ p: Math.random(), x: Math.random() * 2 - 1, v: 0.002 + Math.random() * 0.004 }));
        const bornAt = Date.now();
        let fps = 0, fpsFrames = 0, fpsSince = 0;
        const RING_TEXT = " SARA · NEURAL CORE · ONLINE · REAL-TIME ·";
        if (document.fonts && document.fonts.load) document.fonts.load("700 40px Orbitron").catch(() => {});
        const particles = Array.from({ length: 46 }, () => ({
          a: Math.random() * Math.PI * 2,
          r: 1.5 + Math.random() * 1.6,
          s: (0.002 + Math.random() * 0.006) * (Math.random() < 0.5 ? -1 : 1),
          z: 0.6 + Math.random() * 1.4,
        }));

        // Circuit traces wrapped around the globe's surface, in longitude /
        // latitude (radians): short paths of 45-degree steps ending in nodes,
        // each with a travelling pulse. The globe spins, so they circle 360°.
        const circuits = Array.from({ length: 70 }, () => {
          let lon = Math.random() * Math.PI * 2, lat = (Math.random() * 2 - 1) * 1.15;
          let dir = Math.floor(Math.random() * 8);
          const pts = [{ lon, lat }];
          const steps = 2 + Math.floor(Math.random() * 3);
          for (let i = 0; i < steps; i++) {
            if (i && Math.random() < 0.6) dir = (dir + (Math.random() < 0.5 ? 1 : 7)) % 8;
            const len = 0.12 + Math.random() * 0.25;
            const dLat = Math.sin(dir * Math.PI / 4) * len;
            const dLon = Math.cos(dir * Math.PI / 4) * len / Math.max(0.35, Math.cos(lat));
            if (Math.abs(lat + dLat) > 1.25) break;
            // Subdivide so each step bends with the sphere's curve.
            for (let k = 1; k <= 4; k++) pts.push({ lon: lon + dLon * k / 4, lat: lat + dLat * k / 4 });
            lon += dLon; lat += dLat;
          }
          return { pts, phase: Math.random(), speed: 0.15 + Math.random() * 0.35 };
        }).filter(c => c.pts.length > 1);

        // Project a point on the unit sphere (spun by ``rot``, tilted toward
        // the viewer) to screen offsets; z > 0 is the front face.
        const TILT = 0.35;
        function project(lon, lat, rot) {
          const cl = Math.cos(lat);
          const x = cl * Math.sin(lon + rot), y = Math.sin(lat), z = cl * Math.cos(lon + rot);
          return { x, y: -(y * Math.cos(TILT) - z * Math.sin(TILT)), z: y * Math.sin(TILT) + z * Math.cos(TILT) };
        }
        // Front-facing lines bright, ones wrapping round the back faint.
        function depthAlpha(z, front, back) { return z > 0 ? back + (front - back) * z : back * (1 + z); }

        function color() {
          if (state === "listening") return "#22d3ee";
          if (state === "thinking") return "#a78bfa";
          return "#3b82f6";
        }
        // Point at fraction f (0..1) along a lon/lat polyline.
        function along(pts, f) {
          const i = Math.min(pts.length - 2, Math.floor(f * (pts.length - 1)));
          const k = f * (pts.length - 1) - i;
          return { lon: pts[i].lon + (pts[i + 1].lon - pts[i].lon) * k,
                   lat: pts[i].lat + (pts[i + 1].lat - pts[i].lat) * k };
        }
        function rgba(hex, a) {
          const h = hex.replace("#", "");
          const n = parseInt(h.length === 3 ? h.split("").map(c => c + c).join("") : h, 16);
          return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
        }

        function resize() {
          const dpr = Math.min(window.devicePixelRatio || 1, 2);
          const w = canvas.clientWidth, h = canvas.clientHeight;
          if (!w || !h) return;
          canvas.width = Math.round(w * dpr);
          canvas.height = Math.round(h * dpr);
          ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
        }

        function targetLevel(t) {
          if (state === "speaking") {
            if (analyser) {
              analyser.getByteFrequencyData(freq);
              let sum = 0;
              for (let i = 0; i < freq.length; i++) sum += freq[i];
              return Math.min(1, (sum / freq.length) / 90);
            }
            return 0.35 + 0.3 * Math.abs(Math.sin(t / 110) * Math.sin(t / 270));
          }
          if (state === "listening") return 0.25 + 0.12 * Math.sin(t / 180);
          if (state === "thinking") return 0.18 + 0.06 * Math.sin(t / 90);
          return 0.06 + 0.04 * Math.sin(t / 900);
        }

        function draw(t) {
          rafId = null;
          const w = canvas.clientWidth, h = canvas.clientHeight;
          if (!w || !h || noSignal.style.display === "none" || document.hidden) return;
          if (w !== lastW || h !== lastH) { resize(); lastW = w; lastH = h; }
          const c = color();
          const textC = state === "thinking" ? "#ddd6fe" : "#a5f3fc";
          // An open info card takes the right side: centre the globe in the rest.
          const room = noSignal.parentElement.classList.contains("has-card") ? Math.max(w * 0.55, w - 340) : w;
          globeShift += ((room - w) / 2 - globeShift) * (reduceMotion ? 1 : 0.12);
          const cx = w / 2 + globeShift, cy = h / 2 - 16;
          const R = Math.min(room, h) * 0.3 * (1 + level * 0.04);
          level += (targetLevel(t) - level) * 0.18;
          spin += reduceMotion ? 0 : (state === "thinking" ? 0.02 : state === "listening" ? 0.01 : 0.004);
          const pulseSpeed = state === "thinking" ? 3 : state === "speaking" ? 1.5 + level * 2 : 1;

          ctx.clearRect(0, 0, w, h);

          // Deep blue ambience behind the globe.
          const glow = ctx.createRadialGradient(cx, cy, R * 0.6, cx, cy, R * 2.6);
          glow.addColorStop(0, rgba(c, 0.28 + level * 0.25));
          glow.addColorStop(1, rgba(c, 0));
          ctx.fillStyle = glow;
          ctx.fillRect(0, 0, w, h);

          // Searchlights: soft beams rising from the pedestal, each sweeping
          // side to side at its own pace (faster while busy, brighter while
          // speaking), plus a radar-style sweep circling behind the globe.
          const busy = state === "thinking" ? 2.2 : state === "listening" ? 1.5 : 1;
          const sweepT = reduceMotion ? 0 : t * busy;
          ctx.save();
          ctx.globalCompositeOperation = "lighter";
          const baseY = cy + R * 1.12, beamLen = Math.hypot(w, h) * 0.75;
          [[-1, 0.0, 0.00042, 0.62], [0, 2.1, 0.00031, 0.42], [1, 4.2, 0.00055, 0.62]].forEach(([k, ph, sp, amp]) => {
            const ox = cx + k * R * 0.32, oy = baseY;
            const ang = -Math.PI / 2 + Math.sin(sweepT * sp + ph) * amp + k * 0.18;
            const spread = 0.075 + 0.015 * Math.sin(sweepT / 1100 + ph);
            const bg = ctx.createRadialGradient(ox, oy, 0, ox, oy, beamLen);
            bg.addColorStop(0, rgba(textC, 0.2 + level * 0.18));
            bg.addColorStop(0.35, rgba(c, 0.07 + level * 0.05));
            bg.addColorStop(1, rgba(c, 0));
            ctx.fillStyle = bg;
            ctx.beginPath(); ctx.moveTo(ox, oy);
            ctx.lineTo(ox + Math.cos(ang - spread) * beamLen, oy + Math.sin(ang - spread) * beamLen);
            ctx.lineTo(ox + Math.cos(ang + spread) * beamLen, oy + Math.sin(ang + spread) * beamLen);
            ctx.closePath(); ctx.fill();
            // Brighter core down the middle of each beam.
            const cg = ctx.createLinearGradient(ox, oy, ox + Math.cos(ang) * beamLen * 0.6, oy + Math.sin(ang) * beamLen * 0.6);
            cg.addColorStop(0, rgba("#ffffff", 0.22)); cg.addColorStop(1, rgba("#ffffff", 0));
            ctx.strokeStyle = cg; ctx.lineWidth = 1.2;
            ctx.beginPath(); ctx.moveTo(ox, oy);
            ctx.lineTo(ox + Math.cos(ang) * beamLen * 0.6, oy + Math.sin(ang) * beamLen * 0.6); ctx.stroke();
          });
          if (ctx.createConicGradient) {
            const ra = sweepT / 2600;
            // One soft radar ping per full turn of the sweep.
            const rev = Math.floor(ra / (Math.PI * 2));
            if (rev !== radarRev) { if (radarRev !== null && window.saraGlobeSound) window.saraGlobeSound.ping(); radarRev = rev; }
            const cg = ctx.createConicGradient(ra, cx, cy);
            cg.addColorStop(0, rgba(textC, 0));
            cg.addColorStop(0.86, rgba(textC, 0));
            cg.addColorStop(0.995, rgba(textC, 0.16 + level * 0.12));
            cg.addColorStop(1, rgba(textC, 0));
            ctx.fillStyle = cg;
            ctx.beginPath(); ctx.arc(cx, cy, R * 1.45, 0, Math.PI * 2); ctx.arc(cx, cy, R * 1.02, 0, Math.PI * 2, true); ctx.fill();
            // Leading edge of the sweep.
            ctx.strokeStyle = rgba(textC, 0.35);
            ctx.lineWidth = 1;
            ctx.beginPath();
            ctx.moveTo(cx + Math.cos(ra) * R * 1.02, cy + Math.sin(ra) * R * 1.02);
            ctx.lineTo(cx + Math.cos(ra) * R * 1.45, cy + Math.sin(ra) * R * 1.45);
            ctx.stroke();
          }
          ctx.restore();

          // Light pedestal under the globe.
          const by = cy + R * 1.12;
          const beam = ctx.createRadialGradient(cx, by, 0, cx, by, R * 0.9);
          beam.addColorStop(0, "rgba(255,255,255,0.9)");
          beam.addColorStop(0.15, rgba(textC, 0.7));
          beam.addColorStop(1, rgba(c, 0));
          ctx.save();
          ctx.translate(cx, by); ctx.scale(1, 0.12); ctx.translate(-cx, -by);
          ctx.fillStyle = beam;
          ctx.beginPath(); ctx.arc(cx, by, R * 0.9, 0, Math.PI * 2); ctx.fill();
          ctx.restore();
          // Soft upward light from the pedestal (a squashed radial glow, no hard edges).
          const up = ctx.createRadialGradient(cx, by, 0, cx, by, R * 0.45);
          up.addColorStop(0, rgba(textC, 0.3)); up.addColorStop(1, rgba(textC, 0));
          ctx.save();
          ctx.translate(cx, by); ctx.scale(1, 1.8); ctx.translate(-cx, -by);
          ctx.fillStyle = up;
          ctx.beginPath(); ctx.arc(cx, by, R * 0.45, Math.PI, Math.PI * 2); ctx.fill();
          ctx.restore();

          // Tilted orbit ring with a satellite: back half behind the globe,
          // front half drawn over it after the rim.
          const rot = spin * 1.6;
          const orbit = (front) => {
            const rx = R * 1.32, ry = R * 0.28, tilt = -0.35, sa = spin * 2.5;
            ctx.save(); ctx.translate(cx, cy); ctx.rotate(tilt);
            ctx.strokeStyle = rgba(textC, front ? 0.55 : 0.18); ctx.lineWidth = 1.5;
            ctx.beginPath(); ctx.ellipse(0, 0, rx, ry, 0, front ? 0 : Math.PI, front ? Math.PI : Math.PI * 2); ctx.stroke();
            const th = ((sa % (Math.PI * 2)) + Math.PI * 2) % (Math.PI * 2);
            if ((th < Math.PI) === front) {
              ctx.fillStyle = "#ffffff"; ctx.shadowColor = textC; ctx.shadowBlur = 14;
              ctx.beginPath(); ctx.arc(Math.cos(th) * rx, Math.sin(th) * ry, front ? 4 : 2.5, 0, Math.PI * 2); ctx.fill();
              ctx.shadowBlur = 0;
            }
            ctx.restore();
          };
          orbit(false);

          // Data particles streaming up from the pedestal into the globe.
          for (const r of risers) {
            if (!reduceMotion) r.p += r.v * (1 + level * 3 + (state === "thinking" ? 1.5 : 0));
            if (r.p > 1) { r.p = 0; r.x = Math.random() * 2 - 1; }
            const px = cx + r.x * R * 0.38 * (1 - r.p * 0.5), py = by - r.p * R * 1.3;
            ctx.fillStyle = rgba(textC, Math.sin(r.p * Math.PI) * 0.8);
            ctx.fillRect(px - 0.75, py, 1.5, 6 + r.v * 900);
          }

          // Sphere body: dark centre, bright rim.
          const body = ctx.createRadialGradient(cx, cy, R * 0.1, cx, cy, R);
          body.addColorStop(0, rgba(c, 0.10));
          body.addColorStop(0.7, rgba(c, 0.20));
          body.addColorStop(0.92, rgba(c, 0.45));
          body.addColorStop(1, rgba(textC, 0.75));
          ctx.fillStyle = body;
          ctx.beginPath(); ctx.arc(cx, cy, R, 0, Math.PI * 2); ctx.fill();

          // Inside the globe: a 3D grid and circuit traces spinning 360°.
          ctx.save();
          ctx.beginPath(); ctx.arc(cx, cy, R * 0.985, 0, Math.PI * 2); ctx.clip();
          const R2 = R * 0.97;
          // Draw a lon/lat polyline segment by segment, faded by depth.
          const curve = (pts, front, back, width) => {
            ctx.lineWidth = width;
            let prev = null;
            for (const p of pts) {
              const q = project(p.lon, p.lat, rot);
              if (prev) {
                ctx.strokeStyle = rgba(textC, depthAlpha((q.z + prev.z) / 2, front, back));
                ctx.beginPath();
                ctx.moveTo(cx + prev.x * R2, cy + prev.y * R2);
                ctx.lineTo(cx + q.x * R2, cy + q.y * R2);
                ctx.stroke();
              }
              prev = q;
            }
          };
          for (let m = 0; m < 12; m++) {
            const lon = m * Math.PI / 6;
            curve(Array.from({ length: 25 }, (_, i) => ({ lon, lat: -Math.PI / 2 + i * Math.PI / 24 })), 0.12, 0.03, 1);
          }
          for (const lat of [-1.05, -0.52, 0, 0.52, 1.05]) {
            curve(Array.from({ length: 49 }, (_, i) => ({ lon: i * Math.PI / 24, lat })), 0.12, 0.03, 1);
          }

          const front = 0.55 + level * 0.3;
          const frontNodes = [];
          for (const cir of circuits) {
            curve(cir.pts, front, 0.07, 1.2);
            for (const p of [cir.pts[0], cir.pts[cir.pts.length - 1]]) {
              const q = project(p.lon, p.lat, rot);
              if (q.z > 0.35) frontNodes.push({ x: cx + q.x * R2, y: cy + q.y * R2 });
              ctx.fillStyle = rgba(textC, depthAlpha(q.z, 0.9, 0.08));
              ctx.beginPath(); ctx.arc(cx + q.x * R2, cy + q.y * R2, q.z > 0 ? 2.2 : 1.4, 0, Math.PI * 2); ctx.fill();
            }
          }
          // Data pulses running along the traces (front face only).
          ctx.shadowColor = textC; ctx.shadowBlur = 8;
          for (const cir of circuits) {
            if (!reduceMotion) cir.phase = (cir.phase + cir.speed * 0.006 * pulseSpeed) % 1;
            const p = along(cir.pts, cir.phase), q = project(p.lon, p.lat, rot);
            if (q.z < 0) continue;
            ctx.fillStyle = "rgba(255,255,255," + (0.3 + 0.65 * q.z) + ")";
            ctx.beginPath(); ctx.arc(cx + q.x * R2, cy + q.y * R2, 1.7, 0, Math.PI * 2); ctx.fill();
          }
          ctx.shadowBlur = 0;

          // Neuron flashes: a bright link fires between two nearby front nodes.
          // They fire faster while thinking / speaking.
          const flashEvery = state === "thinking" ? 60 : state === "speaking" ? 90 - level * 50 : state === "listening" ? 120 : 220;
          if (!reduceMotion && frontNodes.length > 3 && t - lastFlash > flashEvery) {
            lastFlash = t;
            const a = frontNodes[Math.floor(Math.random() * frontNodes.length)];
            const near = frontNodes.filter(b => b !== a && Math.hypot(b.x - a.x, b.y - a.y) < R * 0.55);
            if (near.length) flashes.push({ a, b: near[Math.floor(Math.random() * near.length)], born: t });
          }
          flashes = flashes.filter(f => t - f.born < 650);
          for (const f of flashes) {
            const k = 1 - (t - f.born) / 650;
            const mx = (f.a.x + f.b.x) / 2 + (f.b.y - f.a.y) * 0.15, my = (f.a.y + f.b.y) / 2 - (f.b.x - f.a.x) * 0.15;
            ctx.strokeStyle = "rgba(255,255,255," + (0.85 * k) + ")";
            ctx.lineWidth = 1.4;
            ctx.shadowColor = textC; ctx.shadowBlur = 12;
            ctx.beginPath(); ctx.moveTo(f.a.x, f.a.y); ctx.quadraticCurveTo(mx, my, f.b.x, f.b.y); ctx.stroke();
            ctx.fillStyle = "rgba(255,255,255," + k + ")";
            for (const n of [f.a, f.b]) { ctx.beginPath(); ctx.arc(n.x, n.y, 2.5 + 2 * k, 0, Math.PI * 2); ctx.fill(); }
          }
          ctx.shadowBlur = 0;
          // Glassy highlight on the upper-left.
          const hi = ctx.createRadialGradient(cx - R * 0.45, cy - R * 0.5, 0, cx - R * 0.45, cy - R * 0.5, R * 0.7);
          hi.addColorStop(0, "rgba(255,255,255,0.12)"); hi.addColorStop(1, "rgba(255,255,255,0)");
          ctx.fillStyle = hi; ctx.fillRect(cx - R, cy - R, R * 2, R * 2);
          ctx.restore();

          // Glowing rim (thicker while speaking).
          ctx.strokeStyle = rgba(textC, 0.85);
          ctx.lineWidth = 2 + level * 3;
          ctx.shadowColor = c; ctx.shadowBlur = 24 + level * 30;
          ctx.beginPath(); ctx.arc(cx, cy, R, 0, Math.PI * 2); ctx.stroke();
          ctx.shadowBlur = 0;
          orbit(true);

          // Voice-reactive halo just outside the rim.
          const pts = 120;
          ctx.beginPath();
          for (let i = 0; i <= pts; i++) {
            const a = (i / pts) * Math.PI * 2;
            let amp;
            if (analyser && state === "speaking") {
              amp = freq[Math.floor(Math.abs(Math.sin(a * 1.5)) * (freq.length - 1))] / 255 * 0.5;
            } else {
              amp = (Math.sin(a * 6 + t / 300) + Math.sin(a * 11 - t / 200)) * 0.12 * level;
            }
            const r = R * (1.08 + Math.abs(amp) * 0.25);
            const x = cx + Math.cos(a) * r, y = cy + Math.sin(a) * r;
            if (i === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
          }
          ctx.strokeStyle = rgba(c, 0.35 + level * 0.4);
          ctx.lineWidth = 1.5;
          ctx.stroke();

          // Compass ring: ticks every 5°, degrees every 30°, N/E/S/W. North-up,
          // or turned to the real heading when the device has a compass.
          heading += (((targetHeading - heading + 540) % 360) - 180) * 0.1;
          const r0 = R * 1.13;
          ctx.save(); ctx.translate(cx, cy);
          ctx.rotate(-heading * Math.PI / 180);
          ctx.textAlign = "center"; ctx.textBaseline = "middle";
          for (let deg = 0; deg < 360; deg += 5) {
            const a = (deg - 90) * Math.PI / 180;           // 0° = north (up)
            const major = deg % 30 === 0, cardinal = deg % 90 === 0;
            const r1 = r0 + (cardinal ? 11 : major ? 8 : 4);
            ctx.strokeStyle = rgba(cardinal && deg === 0 ? "#f472b6" : textC, cardinal ? 0.85 : major ? 0.55 : 0.22);
            ctx.lineWidth = major ? 1.5 : 1;
            ctx.beginPath(); ctx.moveTo(Math.cos(a) * r0, Math.sin(a) * r0); ctx.lineTo(Math.cos(a) * r1, Math.sin(a) * r1); ctx.stroke();
            if (!major) continue;
            const lr = r0 + 22;
            ctx.save();
            ctx.translate(Math.cos(a) * lr, Math.sin(a) * lr);
            ctx.rotate(heading * Math.PI / 180);            // labels stay upright
            if (cardinal) {
              const letter = { 0: "N", 90: "E", 180: "S", 270: "W" }[deg];
              ctx.font = "800 15px Orbitron, 'JetBrains Mono', monospace";
              ctx.fillStyle = deg === 0 ? "#f472b6" : "#e0f2fe";
              ctx.shadowColor = deg === 0 ? "#f472b6" : textC; ctx.shadowBlur = 10;
              ctx.fillText(letter, 0, 0);
              ctx.shadowBlur = 0;
            } else {
              ctx.font = "600 9px 'JetBrains Mono', monospace";
              ctx.fillStyle = rgba(textC, 0.7);
              ctx.fillText(String(deg), 0, 0);
            }
            ctx.restore();
          }
          ctx.restore();
          // Fixed heading pointer just inside the ring, pointing at the top.
          const py = cy - r0 - 1;
          ctx.fillStyle = "#f472b6";
          ctx.beginPath(); ctx.moveTo(cx, py); ctx.lineTo(cx - 5, py + 9); ctx.lineTo(cx + 5, py + 9); ctx.closePath(); ctx.fill();
          const hdg = Math.round((heading % 360 + 360) % 360) % 360;
          const POINTS = ["N", "NE", "E", "SE", "S", "SW", "W", "NW"];
          const hdgText = String(hdg).padStart(3, "0") + "° " + POINTS[Math.round(hdg / 45) % 8];

          // Circling caption, outside the compass.
          ctx.save(); ctx.translate(cx, cy);
          ctx.rotate(reduceMotion ? 0 : t / 4500);
          ctx.font = "600 10px 'JetBrains Mono', monospace";
          ctx.textAlign = "center"; ctx.textBaseline = "middle";
          ctx.fillStyle = rgba(textC, 0.45);
          // Space letters like normal text (~8px each) and repeat to fill the ring.
          const ringR = r0 + 42;
          const fit = Math.floor(Math.PI * 2 * ringR / 8.5);
          const chars = RING_TEXT.repeat(Math.max(1, Math.floor(fit / RING_TEXT.length)));
          const step = Math.PI * 2 / chars.length;
          for (let i = 0; i < chars.length; i++) {
            ctx.save(); ctx.rotate(i * step); ctx.translate(0, -ringR); ctx.fillText(chars[i], 0, 0); ctx.restore();
          }
          ctx.restore();

          // Energy core: a heartbeat glow behind the lettering.
          const beat = reduceMotion ? 0.5 : 0.5 + 0.5 * Math.pow(Math.max(0, Math.sin(t / (state === "thinking" ? 180 : 420))), 6);
          const core = ctx.createRadialGradient(cx, cy, 0, cx, cy, R * 0.6);
          core.addColorStop(0, rgba(textC, 0.28 + beat * 0.18 + level * 0.25));
          core.addColorStop(1, rgba(c, 0));
          ctx.save(); ctx.globalCompositeOperation = "lighter";
          ctx.fillStyle = core; ctx.beginPath(); ctx.arc(cx, cy, R * 0.6, 0, Math.PI * 2); ctx.fill();
          ctx.restore();

          // "SARA_OS" wrapped around the inside of the globe, spinning with it:
          // letters travel across the front and fade round the back (seen
          // mirrored through the glass). Two copies, half a turn apart, so one
          // is always passing the front.
          const WORD = "SARA_OS";
          const fs = R * 0.25 * (1 + level * 0.05), stepA = 0.24, TR = R * 0.9;
          ctx.font = "700 " + fs + "px Orbitron, 'Segoe UI', system-ui, sans-serif";
          ctx.textAlign = "center"; ctx.textBaseline = "middle";
          const glyphs = [];
          for (const base of [0, Math.PI]) {
            for (let i = 0; i < WORD.length; i++) {
              const lon = base + (i - (WORD.length - 1) / 2) * stepA;
              // Latitude = tilt, so the front-facing word sits at the globe's centre.
              const q = project(lon, TILT, rot);
              glyphs.push({ ch: WORD[i], x: cx + q.x * TR, y: cy + q.y * TR, z: q.z, face: Math.cos(lon + rot) });
            }
          }
          glyphs.sort((a, b) => a.z - b.z);
          const tg = ctx.createLinearGradient(0, -fs / 2, 0, fs / 2);
          tg.addColorStop(0, "#ffffff"); tg.addColorStop(0.55, "#e0f7ff"); tg.addColorStop(1, textC);
          for (const g of glyphs) {
            const k = Math.abs(g.face);
            ctx.save();
            ctx.translate(g.x, g.y);
            ctx.scale(Math.sign(g.face || 1) * Math.max(0.06, k), 1);   // foreshortening
            if (g.face > 0) {
              ctx.globalAlpha = 0.25 + 0.75 * k;
              ctx.fillStyle = tg;
              ctx.shadowColor = textC; ctx.shadowBlur = (14 + level * 20 + beat * 8) * k;
              ctx.fillText(g.ch, 0, 0);
              ctx.shadowBlur = 0;
              if (k > 0.5) { ctx.lineWidth = 0.8; ctx.strokeStyle = "rgba(255,255,255,0.5)"; ctx.strokeText(g.ch, 0, 0); }
            } else {
              ctx.fillStyle = rgba(textC, 0.14 * k);
              ctx.fillText(g.ch, 0, 0);
            }
            ctx.restore();
          }

          if ("letterSpacing" in ctx) ctx.letterSpacing = Math.round(fs * 0.08) + "px";
          ctx.font = "600 " + Math.max(9, Math.round(R * 0.042)) + "px 'JetBrains Mono', monospace";
          ctx.fillStyle = rgba(textC, 0.8);
          ctx.fillText("NEURAL CORE", cx, cy + R * 0.3);
          if ("letterSpacing" in ctx) ctx.letterSpacing = "0px";

          // Live readouts beside the globe (real values: state, uptime, FPS).
          fpsFrames++;
          if (t - fpsSince >= 1000) { fps = Math.round(fpsFrames * 1000 / (t - fpsSince)); fpsFrames = 0; fpsSince = t; }
          if (room > R * 4.2) {
            const up = Math.floor((Date.now() - bornAt) / 1000), pad = n => String(n).padStart(2, "0");
            const rows = [
              ["CORE", LABELS[state]],
              ["UPTIME", pad(Math.floor(up / 3600)) + ":" + pad(Math.floor(up / 60) % 60) + ":" + pad(up % 60)],
              ["HEADING", hdgText + (hasCompass ? "" : " · N-UP")],
              ["RENDER", fps + " FPS"],
              ["SIGNAL", Math.round(level * 100) + "%"],
            ];
            const lx = cx - R * 1.95, rx = cx + R * 1.95;
            rows.forEach(([k, v], i) => {
              // Left: CORE / UPTIME / HEADING; right: RENDER / SIGNAL.
              const left = i < 3, side = left ? lx : rx;
              const yy = left ? cy - 36 + i * 36 : cy - 18 + (i - 3) * 36;
              ctx.textAlign = left ? "left" : "right";
              ctx.font = "600 9px 'JetBrains Mono', monospace"; ctx.fillStyle = rgba(textC, 0.5);
              ctx.fillText(k, side, yy);
              ctx.font = "700 13px 'JetBrains Mono', monospace"; ctx.fillStyle = "rgba(255,255,255,0.88)";
              ctx.fillText(v, side, yy + 15);
            });
            // Signal meter under the right-hand readouts.
            for (let i = 0; i < 10; i++) {
              ctx.fillStyle = i / 10 < level ? textC : rgba(textC, 0.15);
              ctx.fillRect(rx - 100 + i * 10, cy + 50, 7, 3);
            }
          }
          ctx.textAlign = "start"; ctx.textBaseline = "alphabetic";

          // Floating particles around the globe.
          for (const p of particles) {
            if (!reduceMotion) p.a += p.s * (state === "thinking" ? 3 : 1 + level * 2);
            const r = R * (0.75 + p.r * 0.45) * (1 + level * 0.1);
            const x = cx + Math.cos(p.a) * r, y = cy + Math.sin(p.a) * r * 0.92;
            ctx.fillStyle = rgba(textC, 0.2 + 0.4 * (p.z / 2));
            ctx.beginPath();
            ctx.arc(x, y, p.z * 0.8, 0, Math.PI * 2);
            ctx.fill();
          }

          rafId = requestAnimationFrame(draw);
        }

        function kick() {
          if (rafId === null) rafId = requestAnimationFrame(draw);
        }

        function setState(next) {
          state = LABELS[next] ? next : "idle";
          noSignal.dataset.state = state;
          stateEl.textContent = LABELS[state];
          kick();
        }

        // Route a playing <audio> through an analyser so the wave follows the
        // real voice. Only when the audio context is running — otherwise the
        // element would be silenced — and never twice for the same element.
        async function attachAudio(audio) {
          try {
            const AC = window.AudioContext || window.webkitAudioContext;
            if (!AC) return;
            audioCtx = audioCtx || new AC();
            if (audioCtx.state !== "running") {
              await Promise.race([audioCtx.resume(), new Promise(r => setTimeout(r, 150))]);
            }
            if (audioCtx.state !== "running") return;
            const src = audioCtx.createMediaElementSource(audio);
            const an = audioCtx.createAnalyser();
            an.fftSize = 128;
            // Louder voice: boost, then a compressor so peaks don't distort.
            const boost = audioCtx.createGain();
            boost.gain.value = 1.8;
            const comp = audioCtx.createDynamicsCompressor();
            comp.threshold.value = -12; comp.knee.value = 6; comp.ratio.value = 4;
            comp.attack.value = 0.003; comp.release.value = 0.15;
            src.connect(boost); boost.connect(comp); comp.connect(an);
            an.connect(audioCtx.destination);
            analyser = an;
            freq = new Uint8Array(an.frequencyBinCount);
          } catch (e) { analyser = null; }
        }
        function detachAudio() { analyser = null; }

        window.addEventListener("resize", () => { resize(); kick(); });
        document.addEventListener("visibilitychange", kick);
        new MutationObserver(kick).observe(noSignal, { attributes: true, attributeFilter: ["style"] });
        resize();
        kick();
        return { setState, attachAudio, detachAudio, get state() { return state; } };
      })();

      // "5M AGO" / "5 मिनट पहले" for a headline's ISO timestamp.
      function timeAgo(iso, hindi) {
        const mins = Math.max(0, Math.round((Date.now() - new Date(iso)) / 60000));
        if (!iso || !Number.isFinite(mins)) return "";
        if (mins < 60) return hindi ? mins + " मिनट पहले" : mins + "M AGO";
        const h = Math.round(mins / 60);
        if (h < 24) return hindi ? h + " घंटे पहले" : h + "H AGO";
        return hindi ? Math.round(h / 24) + " दिन पहले" : Math.round(h / 24) + "D AGO";
      }

      // --- YouTube player helper ---------------------------------------------
      // Uses the IFrame Player API so we notice when a video refuses to play
      // embedded (an owner/label restriction) and can move on to another
      // upload: first the given alternates, then a search for the same title.
      const ytPlayer = (() => {
        let api = null;
        function loadApi() {
          if (!api) api = new Promise((resolve) => {
            if (window.YT && window.YT.Player) return resolve(window.YT);
            const prev = window.onYouTubeIframeAPIReady;
            window.onYouTubeIframeAPIReady = () => { if (prev) prev(); resolve(window.YT); };
            const s = document.createElement("script");
            s.src = "https://www.youtube.com/iframe_api";
            s.onerror = () => resolve(null);
            document.head.append(s);
            setTimeout(() => resolve(window.YT && window.YT.Player ? window.YT : null), 8000);
          });
          return api;
        }

        // Play ``v`` inside ``host``. ``onChange(item)`` fires when a fallback
        // upload takes over; ``onGiveUp()`` when nothing could be played.
        function mount(host, v, onChange, onGiveUp) {
          let player = null, dead = false, searched = false;
          const tried = new Set();
          let queue = (v.alternates || []).slice();

          function destroyPlayer() {
            if (player) { try { player.destroy(); } catch (e) {} player = null; }
          }
          async function next() {
            if (dead) return;
            let cand = queue.shift();
            while (cand && tried.has(cand.video_id)) cand = queue.shift();
            if (!cand && !searched && v.title) {
              searched = true;
              try {
                const d = await (await fetch("/yt/search?q=" + encodeURIComponent(v.title))).json();
                queue = (d.results || []).filter(r => !tried.has(r.video_id));
              } catch (e) { queue = []; }
              if (dead) return;
              cand = queue.shift();
            }
            if (!cand) { destroyPlayer(); onGiveUp(); return; }
            start(cand, false);
          }
          async function start(item, first) {
            tried.add(item.video_id);
            if (!first) onChange(item);
            const YT = await loadApi();
            if (dead) return;
            destroyPlayer();
            const holder = document.createElement("div");
            host.replaceChildren(holder);
            const vars = { autoplay: 1, rel: 0, modestbranding: 1, playsinline: 1 };
            if (item.list_id) { vars.list = item.list_id; vars.listType = "playlist"; }
            if (!YT) {  // API blocked/offline: plain embed, no fallback
              const f = document.createElement("iframe");
              f.src = "https://www.youtube-nocookie.com/embed/" + encodeURIComponent(item.video_id) + "?" + new URLSearchParams(vars);
              f.allow = "autoplay; encrypted-media; picture-in-picture; fullscreen";
              f.referrerPolicy = "strict-origin-when-cross-origin";
              f.allowFullscreen = true;
              f.title = item.title || "YouTube player";
              host.replaceChildren(f);
              return;
            }
            player = new YT.Player(holder, {
              host: "https://www.youtube-nocookie.com",
              videoId: item.video_id,
              playerVars: vars,
              events: { onError: () => next() },
            });
          }
          start(v, true);
          return { destroy() { dead = true; destroyPlayer(); host.replaceChildren(); } };
        }
        return { mount };
      })();

      // --- Stage: the news board in the big feed panel -------------------------
      // "news dikhao" / "aaj ki khabar" shows headlines here. The live camera
      // keeps running and shrinks to a corner; closing brings the feed back.
      const stage = (() => {
        const wrap = document.querySelector(".video-wrap");
        const box = document.getElementById("stage");
        const body = document.getElementById("stageBody");
        const kindEl = document.getElementById("stageKind");
        const titleEl = document.getElementById("stageTitle");
        const openEl = document.getElementById("stageOpen");
        const panel = document.getElementById("feedPanel");
        const maxBtn = document.getElementById("maxBtn");

        function show(kind, title, href) {
          kindEl.textContent = kind;
          titleEl.textContent = title || "";
          openEl.href = href || "#";
          openEl.hidden = !href;
          box.hidden = false;
          box.style.animation = "none";  // replay the reveal each time
          void box.offsetWidth;
          box.style.animation = "";
          wrap.classList.add("staged");
        }

        let board = null;  // last headlines shown, for the reader's back button
        let seq = 0;       // bumps on every view change; stale loads bail out

        function news(d) {
          board = d;
          seq++;
          const hindi = d.lang === "hi";
          const items = d.items || [];
          const grid = document.createElement("div");
          grid.className = "news-board";
          items.forEach((n, i) => {
            const a = document.createElement("a");
            a.className = i === 0 ? "nb-card nb-lead" : "nb-card";
            a.href = n.link;
            a.target = "_blank";
            a.rel = "noopener";
            a.style.animationDelay = (i * 50) + "ms";
            const num = document.createElement("span");
            num.className = "nb-num";
            num.textContent = String(i + 1).padStart(2, "0");
            const t = document.createElement(i === 0 ? "h3" : "b");
            t.className = "nb-title";
            t.textContent = n.title;
            const meta = document.createElement("div");
            meta.className = "nb-meta";
            const src = document.createElement("b");
            src.textContent = n.source || "";
            const when = timeAgo(n.published, hindi);
            meta.append(src, when ? " · " + when : "");
            a.append(num, t, meta);
            openInReader(a, n);
            grid.append(a);
          });

          // Scrolling headline ticker along the bottom (text doubled so the
          // loop is seamless).
          const ticker = document.createElement("div");
          ticker.className = "nb-ticker";
          const live = document.createElement("span");
          live.className = "nb-live";
          live.textContent = hindi ? "लाइव" : "LIVE";
          const track = document.createElement("div");
          track.className = "nb-track";
          const run = document.createElement("span");
          run.className = "nb-run";
          run.textContent = items.map(n => n.title).join("   ◆   ") + "   ◆   ";
          run.style.animationDuration = Math.max(30, items.length * 7) + "s";
          track.append(run, run.cloneNode(true));
          ticker.append(live, track);

          body.replaceChildren(grid, ticker);
          const title = d.topic
            ? (hindi ? d.topic + " — ताज़ा खबरें" : d.topic + " — latest news")
            : (hindi ? "आज की मुख्य खबरें" : "Today's top headlines");
          const href = d.topic
            ? "https://news.google.com/search?q=" + encodeURIComponent(d.topic)
            : "https://news.google.com/";
          show(hindi ? "समाचार" : "NEWS", title, href);
        }

        // Plain click opens the story here; Ctrl/Shift/middle-click keep the
        // normal new-tab behaviour.
        function openInReader(a, n, ctx) {
          a.addEventListener("click", (e) => {
            if (e.button !== 0 || e.ctrlKey || e.metaKey || e.shiftKey) return;
            e.preventDefault();
            article(n, ctx);
          });
        }

        // Reader view: the story's text fetched by the server (news sites
        // refuse to be framed), styled like the dashboard.
        async function article(n, ctx) {
          if (ctx) board = ctx;
          const my = ++seq;
          const hindi = board ? board.lang === "hi" : isHindiUI();
          const view = document.createElement("article");
          view.className = "reader";
          const back = document.createElement("button");
          back.type = "button";
          back.className = "reader-back";
          back.textContent = hindi ? "← खबरें" : "← HEADLINES";
          back.addEventListener("click", () => (board ? news(board) : close()));
          const status = document.createElement("p");
          status.className = "reader-status";
          status.textContent = hindi ? "खबर लोड हो रही है..." : "Loading story...";
          view.append(back, status);
          body.replaceChildren(view);
          show(hindi ? "समाचार" : "NEWS", n.title, n.link);

          let d;
          try {
            d = await (await fetch("/news/article?link=" + encodeURIComponent(n.link))).json();
          } catch (e) { d = { ok: false }; }
          if (my !== seq) return;  // the user moved on meanwhile
          status.remove();
          if (d.ok && d.url) openEl.href = d.url;

          if (d.ok && d.image) {
            const img = document.createElement("img");
            img.className = "reader-hero";
            img.src = d.image;
            img.alt = "";
            img.referrerPolicy = "no-referrer";
            img.onerror = () => img.remove();
            view.append(img);
          }
          const h = document.createElement("h1");
          h.className = "reader-title";
          h.textContent = (d.ok && d.title) || n.title;
          const meta = document.createElement("div");
          meta.className = "reader-meta";
          const src = document.createElement("b");
          src.textContent = (d.ok && d.site) || n.source || "";
          const when = timeAgo((d.ok && d.published) || n.published, hindi);
          meta.append(src, when ? " · " + when : "");
          view.append(h, meta);

          const paras = (d.ok && d.paragraphs) || [];
          if (paras.length) {
            paras.forEach((t) => {
              const p = document.createElement("p");
              p.textContent = t;
              view.append(p);
            });
          } else {
            if (d.ok && d.description) {
              const lead = document.createElement("p");
              lead.className = "reader-lead";
              lead.textContent = d.description;
              view.append(lead);
            }
            const note = document.createElement("p");
            note.className = "reader-status";
            note.textContent = hindi
              ? "इस साइट का पूरा लेख यहाँ नहीं दिख सकता।"
              : "The full text of this story can't be shown here.";
            view.append(note);
          }
          const site = (d.ok && d.site) || n.source || "";
          const orig = document.createElement("a");
          orig.className = "reader-orig";
          orig.href = (d.ok && d.url) || n.link;
          orig.target = "_blank";
          orig.rel = "noopener";
          orig.textContent = hindi ? "मूल लेख पढ़ें ↗" : "Read on " + site + " ↗";
          view.append(orig);
        }

        function close() {
          seq++;
          body.replaceChildren();
          box.hidden = true;
          wrap.classList.remove("staged");
        }
        document.getElementById("stageClose").addEventListener("click", () => {
          close();
          resumeAutoMic();
        });

        // Full screen: the whole dashboard goes browser-fullscreen, so every
        // panel (commands, logs, AI output, detections) stays visible.
        // Resolves false when the browser refuses (a voice command has no
        // click behind it, and browsers only allow fullscreen after one).
        const isMax = () => document.fullscreenElement === document.documentElement;
        async function setMax(on) {
          try {
            if (on && !isMax()) await document.documentElement.requestFullscreen();
            else if (!on && document.fullscreenElement) await document.exitFullscreen();
            return true;
          } catch (e) { return false; }
        }
        document.addEventListener("fullscreenchange", () => {
          maxBtn.setAttribute("aria-pressed", isMax() ? "true" : "false");
          window.dispatchEvent(new Event("resize"));  // canvases re-measure
        });
        maxBtn.addEventListener("click", () => setMax(!isMax()));

        return { news, article, openInReader, close, setMax };
      })();

      // --- Songs & naats: menu + player in the AI output panel ----------------
      const mediaPlayer = (() => {
        const box = document.getElementById("mediaPlayer");
        const frame = document.getElementById("mediaFrame");
        const titleEl = document.getElementById("mediaTitle");
        const openEl = document.getElementById("mediaOpen");
        let handle = null, playing = false;

        function setInfo(v) {
          titleEl.textContent = v.title || "";
          openEl.href = v.url || ("https://www.youtube.com/watch?v=" + v.video_id);
        }
        function play(song) {
          if (!song || !song.video_id) return;
          if (handle) handle.destroy();
          setInfo(song);
          box.hidden = false;
          playing = true;
          handle = ytPlayer.mount(frame, song, setInfo, () => {
            playing = false;
            const p = document.createElement("p");
            p.className = "media-note";
            p.textContent = "This video can't be played here. Use YT ↗ to watch it on YouTube.";
            frame.replaceChildren(p);
          });
        }
        function stop() {
          if (handle) handle.destroy();
          handle = null;
          box.hidden = true;
          playing = false;
        }
        document.getElementById("mediaClose").addEventListener("click", () => {
          stop();
          resumeAutoMic();
        });

        // Playlist picker: numbered cards; tap one or say its number.
        const menu = document.getElementById("mediaMenu");
        const list = document.getElementById("mediaList");
        let choices = [];
        function showMenu(songs, category) {
          choices = songs || [];
          document.getElementById("mediaMenuLabel").textContent =
            category === "quran" ? "QURAN · TILAWAT" : category === "naat" ? "SELECT_NAAT" : "SELECT_PLAYLIST";
          menu.classList.toggle("quran", category === "quran");
          list.replaceChildren(...choices.map((song, i) => {
            const li = document.createElement("li");
            const btn = document.createElement("button");
            btn.type = "button";
            btn.className = "media-item";
            btn.style.animationDelay = (i * 70) + "ms";
            const thumb = document.createElement("span");
            thumb.className = "media-thumb";
            const img = document.createElement("img");
            img.src = "https://i.ytimg.com/vi/" + encodeURIComponent(song.video_id) + "/mqdefault.jpg";
            img.alt = "";
            img.loading = "lazy";
            const num = document.createElement("span");
            num.className = "media-num";
            num.textContent = i + 1;
            thumb.append(img, num);
            const info = document.createElement("span");
            info.className = "media-info";
            const t = document.createElement("b");
            t.textContent = song.title;
            const ch = document.createElement("span");
            ch.textContent = song.channel || "";
            info.append(t, ch);
            btn.append(thumb, info);
            btn.addEventListener("click", () => choose(i));
            li.append(btn);
            return li;
          }));
          menu.hidden = false;
        }
        function hideMenu() { menu.hidden = true; choices = []; }
        // (The 📖 header button opens its own Quran window: see "Quran window".)
        document.getElementById("mediaMenuClose").addEventListener("click", hideMenu);

        // Announce, then play (so Sara's voice doesn't talk over the music).
        async function choose(i) {
          const song = choices[i];
          if (!song) return false;
          hideMenu();
          const hindi = isHindiUI();
          setAiResponse(hindi ? "चला रही हूँ: " + song.title : "Playing " + song.title + " for you.");
          await speakOut(taskDoneLine(true, hindi) + " " +
            (hindi ? "आपके लिए चला रही हूँ: " + song.title : "Playing " + song.title + " for you."));
          play(song);
          return true;
        }

        // "2", "number 2", "second", "do", "दूसरा", "teesra chalao"... -> 1-based index, else 0.
        const WORDS = [
          ["1", "one", "first", "ek", "pehla", "pahla", "एक", "पहला"],
          ["2", "two", "second", "do", "doosra", "dusra", "दो", "दूसरा"],
          ["3", "three", "third", "teen", "teesra", "tisra", "तीन", "तीसरा"],
          ["4", "four", "fourth", "char", "chaar", "chautha", "चार", "चौथा"],
          ["5", "five", "fifth", "panch", "paanch", "pachva", "पांच", "पाँच", "पांचवा"],
          ["6", "six", "sixth", "chhe", "chhah", "chhatha", "छह", "छठा"],
        ];
        function pickNumber(text) {
          const tokens = text.toLowerCase().replace(/[^\\p{L}\\p{N}\\s]/gu, " ").split(/\\s+/).filter(Boolean);
          if (!tokens.length || tokens.length > 4) return 0;  // only short replies
          for (let n = 0; n < WORDS.length; n++) {
            if (tokens.some(tok => WORDS[n].includes(tok))) return n + 1;
          }
          return 0;
        }
        async function chooseFromText(text) {
          if (menu.hidden) return false;
          const n = pickNumber(text);
          return n ? choose(n - 1) : false;
        }

        return { play, stop, showMenu, hideMenu, chooseFromText, get playing() { return playing; } };
      })();
      const camToggle = document.getElementById("camToggle");
      const cameraSelect = document.getElementById("cameraSelect");
      const runBtn = document.getElementById("runBtn");
      const voiceBtn = document.getElementById("voiceBtn");
      const cmdInput = document.getElementById("cmdInput");
      const aiInput = document.getElementById("aiInput");
      const aiBtn = document.getElementById("aiBtn");
      const aiBrain = document.getElementById("aiBrain");

      const headerPanel = document.getElementById("headerPanel");
      const mainPanel = document.getElementById("mainPanel");

      let afterId = 0;
      let pollTimer = null;
      // One timer per poller: never two requests in flight, nothing while the tab is
      // hidden (resumes at once when it's shown), slower when nothing new arrives, and
      // skipped while the panel it feeds isn't on screen (opts.when).
      function saraPoller(fn, ms, opts) {
        opts = opts || {};
        let t = null, busy = false, stopped = false, idle = 0;
        const delay = () => (opts.idleMs && idle >= (opts.idleAfter || 10) ? opts.idleMs : ms);
        function schedule(d) { if (!stopped && !t) t = setTimeout(tick, d); }
        async function tick() {
          t = null;
          if (stopped || document.hidden) return;                 // visibilitychange restarts it
          if (opts.when && !opts.when()) return schedule(opts.checkMs || 3000);   // no request, just look again
          if (!busy) {
            busy = true;
            let got = false;
            try { got = await fn(); } catch (e) {}
            busy = false;
            idle = got ? 0 : idle + 1;
          }
          schedule(delay());
        }
        document.addEventListener("visibilitychange", () => { if (!document.hidden && !t && !busy && !stopped) { idle = 0; schedule(0); } });
        schedule(opts.startMs || 0);
        return { stop() { stopped = true; clearTimeout(t); t = null; }, poke() { idle = 0; if (!t && !busy) schedule(0); } };
      }
      window.saraPoller = saraPoller;
      let stream = null;

      // --- Typewriter for AI replies (progress shown via the slim proc-bar) ---
      const procBar = document.getElementById("procBar");
      let typeTimer = null;
      let lastAiText = "";

      function thinkingHTML(label) {
        return '<span class="thinking"><span class="dots-bounce"><i></i><i></i><i></i></span>'
          + '<span class="label">' + label + '</span></span>';
      }

      function showThinking(label) {
        if (typeTimer) { clearInterval(typeTimer); typeTimer = null; }
        lastAiText = "";
        aiBrain.classList.remove("type-caret");
        aiBrain.innerHTML = thinkingHTML(label);
        window.saraChatHook && window.saraChatHook("thinking");
        if (procBar) procBar.classList.add("active");
        aiVisual.setState("thinking");
      }

      function typeOut(text) {
        if (typeTimer) { clearInterval(typeTimer); typeTimer = null; }
        if (procBar) procBar.classList.remove("active");
        if (aiVisual.state === "thinking") aiVisual.setState("idle");
        aiBrain.textContent = "";
        aiBrain.classList.add("type-caret");
        const step = Math.max(1, Math.round(text.length / 120)); // ~constant duration
        let i = 0;
        typeTimer = setInterval(() => {
          i += step;
          aiBrain.textContent = text.slice(0, i);
          aiBrain.scrollTop = aiBrain.scrollHeight;
          if (i >= text.length) {
            clearInterval(typeTimer); typeTimer = null;
            aiBrain.textContent = text;
            aiBrain.classList.remove("type-caret");
          }
        }, 18);
      }

      // Render an AI reply with the typewriter effect, skipping duplicates so a
      // polled event doesn't re-type a message we just showed.
      function setAiResponse(text) {
        window.saraChatHook && window.saraChatHook("reply", text);
        if (!text || text === lastAiText) return;
        lastAiText = text;
        typeOut(text);
      }

      // Auto-connect events from the server: banner + spoken message.
      // Only events newer than page load are announced (no replay on refresh).
      const pageLoadedAt = Date.now() / 1000;
      function announceBluetooth(e) {
        if (e.ts && e.ts < pageLoadedAt) return;
        const name = e.message || "Bluetooth device";
        const on = e.kind === "bt_connected";
        const hindi = isHindiUI();
        showNotice((on ? "🎧 " : "🔌 ") + name + (on ? " connected" : " disconnected"),
                   on ? "Bluetooth · auto-connect" : "Bluetooth · out of range or switched off");
        showBtToast(name, on);
        refreshBtStatus(on ? name : null);
        if (on) {
          speakOut(hindi ? "आपका " + name + " कनेक्ट हो गया है।" : "Your " + name + " is connected.");
        }
      }
      // Commands from the phone remote (/remote): act on them here like a
      // command typed on the laptop, and speak the reply on the laptop.
      async function handlePhoneEvent(e) {
        let d;
        try { d = JSON.parse(e.message); } catch (err) { return; }
        if (d.event === "connected") {
          logsEl.textContent += "[PHONE] Connected: " + (d.device || "phone") + "\\n";
          if (!(e.ts && e.ts < pageLoadedAt)) showNotice("📱 Phone connected", (d.device || "Phone") + " · remote input ready");
          if (window.phonePanel) window.phonePanel.refresh();
          return;
        }
        logsEl.textContent += "[PHONE] > " + d.text + "\\n[PHONE] " + d.message + "\\n";
        logsEl.scrollTop = logsEl.scrollHeight;
        if (e.ts && e.ts < pageLoadedAt) return;          // don't replay old commands
        if (window.phonePanel) window.phonePanel.last(d.text, d.message);
        showNotice("📱 " + d.text, "From your phone");
        setAiResponse(d.message);
        const hindi = DEVANAGARI.test(d.message || "") || DEVANAGARI.test(d.text || "");
        const line = await replyFor({ ok: d.ok, message: d.message, kind: d.kind, data: d.data }, hindi);
        speakOut(line).then(() => afterSpeech({ kind: d.kind, data: d.data }));
      }

      // On-screen alert inside the video panel (camera and globe screens).
      function showBtToast(name, on) {
        const t = document.getElementById("btToast");
        if (!t) return;
        t.className = "bt-toast" + (on ? "" : " off");
        t.replaceChildren();
        const ico = document.createElement("div"); ico.className = "bt-t-ico"; ico.textContent = on ? "🎧" : "🔌";
        const body = document.createElement("div");
        const nm = document.createElement("div"); nm.className = "bt-t-name"; nm.textContent = name;
        const sub = document.createElement("div"); sub.className = "bt-t-sub";
        sub.textContent = on ? "Bluetooth · connected" : "Bluetooth · disconnected";
        body.append(nm, sub);
        const time = document.createElement("div"); time.className = "bt-t-time";
        time.textContent = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        t.append(ico, body, time);
        void t.offsetWidth;            // restart the slide-in
        t.classList.add("show");
        clearTimeout(t._t);
        t._t = setTimeout(() => t.classList.remove("show"), 6000);
      }

      // Bluetooth status row in the globe info panel. Refreshed every 15 s and
      // right after a connect / disconnect event.
      let btStatusBusy = false;
      async function refreshBtStatus(justConnected) {
        const row = document.getElementById("giBt"), text = document.getElementById("giBtText");
        if (!row || btStatusBusy) return;
        btStatusBusy = true;
        try {
          const st = await (await fetch("/bluetooth/state")).json();
          // Cloud server: Bluetooth is a desktop-only feature, the answer never changes.
          if (st.mode === "cloud") { clearInterval(btStatusTimer); btStatusTimer = null; text.textContent = "Not available"; return; }
          const conn = (st.paired || []).filter(d => d.connected);
          const auto = st.auto || [];
          row.classList.toggle("on", conn.length > 0);
          if (!st.available) text.textContent = "Not available";
          else if (st.radio === false) text.textContent = "Bluetooth off";
          else if (conn.length) {
            // The green dot already says "connected"; keep the names readable.
            text.textContent = conn.map(d => (auto.includes(d.mac) ? "★ " : "") + d.name).join(", ");
          } else {
            const starred = (st.paired || []).filter(d => auto.includes(d.mac)).map(d => d.name);
            text.textContent = starred.length ? "Waiting for " + starred.join(", ") : "No device connected";
          }
          row.title = conn.length ? "Connected: " + conn.map(d => d.name).join(", ") : text.textContent;
          if (justConnected) {
            row.classList.remove("flash"); void row.offsetWidth; row.classList.add("flash");
          }
        } catch (e) {
          text.textContent = "Offline";
        } finally {
          btStatusBusy = false;
        }
      }
      let btStatusTimer = setInterval(() => { if (!document.hidden) refreshBtStatus(); }, 15000);
      refreshBtStatus();

      // Banner at the top of the screen (same style as the welcome toast).
      function showNotice(title, sub) {
        const toast = document.getElementById("welcomeToast");
        if (!toast) return;
        toast.innerHTML = '<span class="wt-title"></span><span class="wt-sub"></span>';
        toast.querySelector(".wt-title").textContent = title;
        toast.querySelector(".wt-sub").textContent = sub;
        toast.classList.add("show");
        clearTimeout(toast._t);
        toast._t = setTimeout(() => toast.classList.remove("show"), 5000);
      }

      // New Gmail / WhatsApp message: Sara says who it's from (and the
      // subject / text); returns the line for the activity log.
      function announceInbox(e) {
        let m;
        try { m = JSON.parse(e.message); } catch (err) { return e.message; }
        const hi = isHindiUI();
        let line;
        if (m.source === "error") {
          line = hi ? `${m.sender} अलर्ट चालू नहीं हो पाए: ${m.text}` : `${m.sender} alerts could not start: ${m.text}`;
        } else if (m.source === "email") {
          // Only a nudge to check the inbox; who sent it stays in the log.
          const who = ((profile && profile.name) ? profile.name + " " : "") + honorific(hi);
          const say = hi ? `${who}, नया ईमेल आया है। कृपया अपना ईमेल चेक कीजिए।`
                         : `Please check your email, I got a new mail. Please check, ${who}.`;
          if (typeof speakOut === "function") { try { speakOut(say); } catch (err) {} }
          return say + ` (${m.sender}: ${m.text})`;
        } else {
          line = hi ? `${m.sender} का व्हाट्सऐप मैसेज आया है: ${m.text}` : `New WhatsApp message from ${m.sender}: ${m.text}`;
        }
        if (m.source !== "error" && typeof speakOut === "function") { try { speakOut(line); } catch (err) {} }
        return line;
      }

      async function pollLogs() {
        try {
          const r = await fetch(`/events?after_id=${afterId}`);
          const data = await r.json();
          // The first poll after a (re)load returns old events: history, not new replies.
          const catchUp = afterId === 0;
          const got = data.events.length > 0;
          for (let e of data.events) {
            afterId = Math.max(afterId, e.id);
            if (e.kind === 'bt_connected' || e.kind === 'bt_disconnected') announceBluetooth(e);
            // Timed sleep / wake notices ("1 minute mein system sleep...", "Good morning").
            if (e.kind === 'power' && typeof speakOut === 'function') { try { speakOut(e.message); } catch (err) {} }
            if (e.kind === 'phone') { handlePhoneEvent(e); continue; }
            if (e.kind === 'inbox') { e = { ...e, message: announceInbox(e) }; }
            if (e.kind === 'ai_task') {
               window.saraReplaying = catchUp;       // phone chat: don't re-add old replies
               setAiResponse(e.message);
               window.saraReplaying = false;
               aiBrain.style.boxShadow = "inset 0 0 30px rgba(59, 130, 246, 0.2)";
               setTimeout(() => aiBrain.style.boxShadow = "inset 0 0 20px rgba(59, 130, 246, 0.05)", 1000);
            }
            logsEl.textContent += `[${e.kind.toUpperCase()}] ${e.message}\\n`;
            logsEl.scrollTop = logsEl.scrollHeight;
          }
          return got;
        } catch { return false; }
      }

      // --- System Logs: BACKEND pane (server requests + Python warnings/errors) ---
      (() => {
        const box = document.getElementById("beLogs");
        if (!box) return;
        const onlyIssues = document.getElementById("beOnlyIssues");
        const warnEl = document.getElementById("beWarn"), errEl = document.getElementById("beErr");
        let after = 0, warns = 0, errs = 0;
        const MAX_ROWS = 300;
        const two = (n) => String(n).padStart(2, "0");
        function badges() {
          warnEl.hidden = !warns; warnEl.textContent = warns + " WARN";
          errEl.hidden = !errs; errEl.textContent = errs + " ERR";
        }
        function row(e) {
          const d = new Date(e.ts * 1000);
          const r = document.createElement("div");
          r.className = "be-row " + e.level.toLowerCase();
          const t = document.createElement("span"); t.className = "t";
          t.textContent = two(d.getHours()) + ":" + two(d.getMinutes()) + ":" + two(d.getSeconds());
          const lv = document.createElement("span"); lv.className = "lv";
          lv.textContent = e.level === "WARNING" ? "WARN" : e.level === "ERROR" ? "ERR" : e.source === "http" ? "HTTP" : "INFO";
          const m = document.createElement("span"); m.className = "m"; m.title = e.message;
          const hit = e.source === "http" ? e.message.match(/^(.* )([0-9]{3})( [0-9]+ms)$/) : null;
          if (hit) {
            const code = Number(hit[2]);
            const c = document.createElement("span"); c.className = code >= 500 ? "e" : code >= 400 ? "w" : "ok"; c.textContent = hit[2];
            const ms = document.createElement("span"); ms.textContent = hit[3];
            if (parseInt(hit[3], 10) > 1000) ms.className = "w";      // slow request
            m.append(hit[1], c, ms);
          } else {
            if (e.source !== "http") { const s = document.createElement("span"); s.className = "src"; s.textContent = e.source + ": "; m.append(s); }
            m.append(e.message);
          }
          r.append(t, lv, m);
          r.hidden = onlyIssues.checked && e.level === "INFO";
          return r;
        }
        async function poll() {
          try {
            const d = await (await fetch("/logs/backend?after=" + after)).json();
            if (!d.logs || !d.logs.length) return;
            const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 40;
            box.querySelector(".be-empty")?.remove();
            for (const e of d.logs) {
              after = Math.max(after, e.id);
              if (e.level === "WARNING") warns++; else if (e.level === "ERROR") errs++;
              box.append(row(e));
            }
            while (box.childElementCount > MAX_ROWS) box.firstElementChild.remove();
            badges();
            if (stick) box.scrollTop = box.scrollHeight;
          } catch (e) {}
        }
        onlyIssues.addEventListener("change", () => {
          box.querySelectorAll(".be-row.info").forEach(r => { r.hidden = onlyIssues.checked; });
          box.scrollTop = box.scrollHeight;
        });
        document.getElementById("beClear").addEventListener("click", () => {
          box.replaceChildren(); warns = 0; errs = 0; badges();
        });
        const empty = document.createElement("div"); empty.className = "be-empty"; empty.textContent = "Backend se jud rahe hain…";
        box.append(empty);
        saraPoller(async () => { const before = after; await poll(); return after !== before; }, 2000,
          { idleMs: 6000, idleAfter: 10, when: () => box.getClientRects().length > 0 });
      })();
      document.getElementById("actClear")?.addEventListener("click", () => { logsEl.textContent = ""; });

      async function loadCameras() {
        try {
          const devices = await navigator.mediaDevices.enumerateDevices();
          const videoDevices = devices.filter(device => device.kind === 'videoinput');
          const currentVal = cameraSelect.value;
          
          cameraSelect.innerHTML = '<option value="">Default Camera</option>';
          videoDevices.forEach((device, index) => {
            const option = document.createElement('option');
            option.value = device.deviceId;
            option.text = device.label || `Camera ${index + 1}`;
            cameraSelect.appendChild(option);
          });
          cameraSelect.value = currentVal;
        } catch (e) {}
      }

      // --- Target tracking: MediaPipe face + object detectors (native
      // FaceDetector as a fallback) drive animated AF lock-on boxes drawn over
      // the live feed. Faces run every frame; objects a few times a second. ---
      const faceTrack = (() => {
        const MP = "https://cdn.jsdelivr.net/npm/@mediapipe/tasks-vision@0.10.14";
        const FACE_MODEL = "https://storage.googleapis.com/mediapipe-models/face_detector/blaze_face_short_range/float16/1/blaze_face_short_range.tflite";
        const OBJECT_MODEL = "https://storage.googleapis.com/mediapipe-models/object_detector/efficientdet_lite0/float16/1/efficientdet_lite0.tflite";
        const MESH_MODEL = "https://storage.googleapis.com/mediapipe-models/face_landmarker/face_landmarker/float16/1/face_landmarker.task";
        const OBJECT_EVERY_MS = 300, MESH_EVERY_MS = 50;
        // Sparse subset of the 478 face landmarks for the "scan mesh" look:
        // face outline, brows, eyes, nose, cheeks, lips, chin.
        const MESH_IDX = [10, 338, 332, 389, 454, 361, 397, 378, 152, 149, 172, 132, 234, 162, 103, 109,
          151, 9, 70, 105, 107, 336, 334, 300, 33, 133, 159, 145, 362, 263, 386, 374,
          168, 6, 1, 98, 327, 50, 280, 205, 425, 61, 291, 0, 17, 199, 58, 288];
        let meshes = [];        // latest landmark sets, in video pixels
        let meshEdges = null;   // [i, j] pairs, built once from the first face
        const wrap = document.querySelector(".video-wrap");
        const canvas = document.getElementById("faceCanvas");
        const ctx = canvas.getContext("2d");
        const trackEl = document.getElementById("hudTrack");
        const facesEl = document.getElementById("hudFaces");
        const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        let detect = null;      // (video, now) => [{label, x, y, w, h, score, points}] in video pixels
        let loading = null;
        let running = false, rafId = null, busy = false, lastVideoTime = -1;
        let tracks = [], nextId = 1;
        let detectErrors = 0;   // face-detector failures in a row (shown in the HUD)

        // --- Detection notifications --------------------------------------
        // Each kind of object (face, person, cell phone...) is announced ONE
        // time per camera session: a row in "Live detections" plus a spoken
        // line. Turning the camera off and on again starts a fresh session.
        const NOTIFY = {
          face:   { title: "Face detected",   icon: '<circle cx="12" cy="10" r="4"/><path d="M3 7V5a2 2 0 0 1 2-2h2M17 3h2a2 2 0 0 1 2 2v2M21 17v2a2 2 0 0 1-2 2h-2M7 21H5a2 2 0 0 1-2-2v-2"/><path d="M8 18c1-1.5 2.5-2 4-2s3 .5 4 2"/>' },
          person: { title: "Person detected", icon: '<circle cx="12" cy="5" r="3"/><path d="M12 8v7M8 11h8M9 22l3-7 3 7"/>' },
        };
        const OBJECT_ICON = '<path d="M21 8 12 3 3 8v8l9 5 9-5z"/><path d="m3 8 9 5 9-5M12 13v8"/>';
        const HINDI_NAMES = {
          face: "चेहरा", person: "व्यक्ति", "cell phone": "मोबाइल फ़ोन", laptop: "लैपटॉप", cup: "कप",
          bottle: "बोतल", chair: "कुर्सी", book: "किताब", keyboard: "कीबोर्ड", mouse: "माउस",
          tv: "टीवी", remote: "रिमोट", dog: "कुत्ता", cat: "बिल्ली", backpack: "बैग", clock: "घड़ी",
        };
        const MIN_OBJECT_SCORE = 0.6;   // ignore shaky object guesses
        const announced = new Set();    // kinds already announced this session
        let voiceQueue = [], lastQueued = 0;
        function notifyCfg(kind) {
          return NOTIFY[kind] || { title: kind.charAt(0).toUpperCase() + kind.slice(1) + " detected", icon: OBJECT_ICON };
        }
        const toastBox = document.getElementById("detectToasts");
        const detectBox = document.getElementById("detectBox");
        const detectCount = document.getElementById("detectCount");
        const EMPTY_HTML = '<li class="detect-empty">No detections yet. Turn on the camera to start.</li>';
        const MAX_ROWS = 40;    // the list scrolls; snapshots are also saved on disk
        let detectTotal = 0;

        function showEmptyIfNone() {
          if (toastBox && !toastBox.querySelector(".detect-toast")) toastBox.innerHTML = EMPTY_HTML;
        }
        const clearBtn = document.getElementById("detectClear");
        if (clearBtn) clearBtn.addEventListener("click", () => {
          detectTotal = 0;
          if (detectCount) detectCount.textContent = "0";
          if (toastBox) toastBox.innerHTML = EMPTY_HTML;
        });

        // Add a row to the "Live detections" box (newest on top).
        function showDetectToast(kind, track, count, thumb) {
          if (!toastBox) return;
          const cfg = notifyCfg(kind);
          const empty = toastBox.querySelector(".detect-empty");
          if (empty) empty.remove();
          toastBox.querySelectorAll(".detect-toast.fresh").forEach(r => r.classList.remove("fresh"));

          const el = document.createElement("li");
          el.className = "detect-toast fresh " + (NOTIFY[kind] ? kind : "object");
          const pct = track.score != null ? Math.round(track.score * 100) : null;
          const time = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
          el.innerHTML =
            '<div class="dt-icon"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">' + cfg.icon + '</svg></div>' +
            '<div class="dt-main"><div class="dt-title"><span class="dt-name"></span><span class="dt-time"></span></div>' +
            '<div class="dt-meta"><span class="dt-id"></span>' +
            (pct != null ? '<span class="dt-conf" title="Confidence"><i style="width:' + pct + '%"></i></span><span>' + pct + '%</span>' : '') +
            '</div></div>' +
            '<button class="dt-close" type="button" aria-label="Remove">×</button>';
          if (thumb) {
            const icon = el.querySelector(".dt-icon");
            icon.classList.add("has-thumb");
            icon.innerHTML = "";
            const img = document.createElement("img");
            img.src = thumb; img.alt = "Face capture";
            icon.appendChild(img);
          }
          el.querySelector(".dt-name").textContent = cfg.title + (count > 1 ? " (" + count + ")" : "");
          el.querySelector(".dt-time").textContent = time;
          el.querySelector(".dt-id").textContent = kind.toUpperCase().replace(/ +/g, "_") + "_" + String(track.id).padStart(2, "0");
          el.querySelector(".dt-close").addEventListener("click", () => {
            el.classList.add("leaving");
            setTimeout(() => { el.remove(); showEmptyIfNone(); }, 250);
          });
          toastBox.prepend(el);
          while (toastBox.querySelectorAll(".detect-toast").length > MAX_ROWS) toastBox.lastElementChild.remove();
          toastBox.scrollTop = 0;
          detectTotal += 1;
          if (detectCount) detectCount.textContent = String(detectTotal);
          return el;
        }

        function checkNotify(now) {
          // Only count targets that have finished locking on (~550 ms); other
          // objects also need a confident score.
          const ready = tracks.filter(t => now - t.born >= 550 &&
            (NOTIFY[t.label] || (t.score || 0) >= MIN_OBJECT_SCORE));

          // Faces: EVERY appearance is logged with a snapshot (new face, or the
          // face back after >= 3 s away; at most one row per 10 s while it
          // flickers). Spoken only once per camera session (below).
          const faces = ready.filter(t => t.label === "face");
          for (const f of faces) {
            if (loggedFaces.has(f.id)) continue;
            loggedFaces.add(f.id);
            if (now - faceLastSeen > FACE_AWAY_MS || now - lastFaceLog > FACE_MIN_GAP_MS) {
              lastFaceLog = now;
              logFace(f, now, faces.length);
            }
          }
          if (faces.length) faceLastSeen = now;

          // Persons / objects: one row + voice per kind per camera session.
          for (const kind of new Set(ready.map(t => t.label))) {
            if (announced.has(kind)) continue;
            announced.add(kind);
            if (kind !== "face") {
              const same = ready.filter(t => t.label === kind);
              const best = same.reduce((a, b) => ((b.score || 0) > (a.score || 0) ? b : a));
              showDetectToast(kind, best, same.length, null);
            }
            voiceQueue.push(kind);
            lastQueued = now;
          }
          flushVoice(now);
        }

        const FACE_AWAY_MS = 3000, FACE_MIN_GAP_MS = 10000;
        const loggedFaces = new Set();
        let lastFaceLog = -Infinity, faceLastSeen = -Infinity, faceLogCount = 0;

        // Snapshot (>= 20% confidence, 20% margin) -> detections row, System
        // Logs line, and a JPEG saved on the laptop in captures/<date>/.
        function logFace(f, now, count) {
          let thumb = null;
          if ((f.score || 0) >= CAPTURE_MIN_SCORE) {
            const cap = makeCapture(f, now);
            if (cap) { thumb = cap.img.toDataURL("image/jpeg", 0.85); capture = cap; }
          }
          const row = showDetectToast("face", f, count, thumb);
          faceLogCount++;
          const id = "FACE_" + String(f.id).padStart(2, "0");
          const pct = f.score != null ? Math.round(f.score * 100) + "%" : "";
          const stamp = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
          if (!thumb) {
            logsEl.textContent += "[FACE] " + id + " " + pct + " · " + stamp + " (no snapshot: low confidence)\\n";
            return;
          }
          fetch("/captures/save", {
            method: "POST", headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ image: thumb, label: id, score: f.score }),
          }).then(r => r.json()).then(d => {
            logsEl.textContent += "[FACE] " + id + " " + pct + " · " + stamp + (d.ok ? " · saved " + d.path : " · not saved") + "\\n";
            logsEl.scrollTop = logsEl.scrollHeight;
            // Click the thumbnail to open the full-size snapshot.
            const icon = row && row.querySelector(".dt-icon.has-thumb");
            if (d.ok && icon) {
              icon.style.cursor = "zoom-in";
              icon.title = "Open snapshot · " + d.path;
              icon.addEventListener("click", () => window.open(d.url, "_blank", "noopener"));
            }
          }).catch(() => {});
        }

        // Speak queued detections as one short line, only when Sara is idle
        // (not listening, thinking or already talking) and no song is playing.
        // Things seen within ~1s of each other are grouped together.
        function flushVoice(now) {
          if (!voiceQueue.length || now - lastQueued < 1000) return;
          let busy = aiVisual.state !== "idle";
          try { busy = busy || (mediaPlayer && mediaPlayer.playing) || !!window.quranPlaying || !!window.radioPlaying; } catch (e) {}
          if (busy) return;
          const kinds = voiceQueue.splice(0);
          const hindi = isHindiUI();
          const names = kinds.map(k => hindi ? (HINDI_NAMES[k] || k) : k);
          const list = names.length > 1
            ? names.slice(0, -1).join(", ") + (hindi ? " और " : " and ") + names[names.length - 1]
            : names[0];
          speakOut(hindi ? list + " डिटेक्ट हुआ।" : "Detected " + list + ".");
        }

        function rgba(hex, a) {
          const n = parseInt(hex.slice(1), 16);
          return "rgba(" + ((n >> 16) & 255) + "," + ((n >> 8) & 255) + "," + (n & 255) + "," + a + ")";
        }

        async function load() {
          try {
            const { FilesetResolver, FaceDetector, ObjectDetector, FaceLandmarker } = await import(MP + "/vision_bundle.mjs");
            const fileset = await FilesetResolver.forVisionTasks(MP + "/wasm");
            // CPU delegate: the GPU path returns garbage boxes on some
            // graphics drivers, and these small models are fast enough on CPU.
            const fd = await FaceDetector.createFromOptions(fileset, {
              baseOptions: { modelAssetPath: FACE_MODEL, delegate: "CPU" },
              runningMode: "VIDEO",
              minDetectionConfidence: 0.6,
            });
            // Objects are optional: if that model fails, keep tracking faces.
            const od = await ObjectDetector.createFromOptions(fileset, {
              baseOptions: { modelAssetPath: OBJECT_MODEL, delegate: "CPU" },
              runningMode: "VIDEO",
              scoreThreshold: 0.5,
              maxResults: 8,
            }).catch(() => null);
            // Face mesh is optional too: without it faces fall back to boxes.
            const fl = await FaceLandmarker.createFromOptions(fileset, {
              baseOptions: { modelAssetPath: MESH_MODEL, delegate: "CPU" },
              runningMode: "VIDEO",
              numFaces: 3,
            }).catch(() => null);
            let objects = [], lastObjects = -Infinity, lastMesh = -Infinity;
            // Each model runs in its own try: a failing mesh / object frame
            // must never stop face detection (that made faces "disappear").
            let meshFails = 0, lastTs = 0;
            return (video, now) => {
              const ts = Math.max(now, lastTs + 1);   // MediaPipe needs increasing timestamps
              lastTs = ts;
              let faces = [];
              try {
                faces = fd.detectForVideo(video, ts).detections.map(d => ({
                  label: "face",
                  x: d.boundingBox.originX, y: d.boundingBox.originY,
                  w: d.boundingBox.width, h: d.boundingBox.height,
                  score: d.categories[0] ? d.categories[0].score : null,
                  points: (d.keypoints || []).map(k => ({ x: k.x * video.videoWidth, y: k.y * video.videoHeight })),
                }));
                detectErrors = 0;
              } catch (e) {
                detectErrors++;
              }
              if (fl && meshFails < 20 && now - lastMesh >= MESH_EVERY_MS) {
                lastMesh = now;
                try {
                  const vw = video.videoWidth, vh = video.videoHeight;
                  meshes = (fl.detectForVideo(video, ts).faceLandmarks || []).map(lm =>
                    MESH_IDX.map(i => ({ x: lm[i].x * vw, y: lm[i].y * vh })));
                  meshFails = 0;
                } catch (e) {
                  meshes = [];
                  meshFails++;                         // after 20 failures in a row: boxes only
                }
              }
              if (od && now - lastObjects >= OBJECT_EVERY_MS) {
                lastObjects = now;
                try {
                  objects = od.detectForVideo(video, ts).detections.map(d => ({
                    label: (d.categories[0] && d.categories[0].categoryName) || "object",
                    x: d.boundingBox.originX, y: d.boundingBox.originY,
                    w: d.boundingBox.width, h: d.boundingBox.height,
                    score: d.categories[0] ? d.categories[0].score : null,
                    points: [],
                  }));
                } catch (e) { objects = []; }
              }
              return faces.concat(objects);
            };
          } catch (e) {
            // Offline / CDN blocked: fall back to the browser's own detector if present.
            if (!("FaceDetector" in window)) return null;
            const fd = new window.FaceDetector({ fastMode: true, maxDetectedFaces: 5 });
            return async video => (await fd.detect(video)).map(f => ({
              label: "face",
              x: f.boundingBox.x, y: f.boundingBox.y, w: f.boundingBox.width, h: f.boundingBox.height,
              score: null, points: (f.landmarks || []).flatMap(l => l.locations || []),
            }));
          }
        }

        // Drop degenerate detections: tiny, off-frame or non-numeric boxes
        // (and, for faces, implausible shapes).
        function valid(f) {
          const vw = videoEl.videoWidth, vh = videoEl.videoHeight;
          const isFace = f.label === "face";
          const minSide = Math.min(vw, vh) * (isFace ? 0.06 : 0.04);
          return [f.x, f.y, f.w, f.h].every(Number.isFinite) &&
            f.w >= minSide && f.h >= minSide &&
            f.x + f.w > 0 && f.y + f.h > 0 && f.x < vw && f.y < vh &&
            (!isFace || (f.w / f.h > 0.5 && f.w / f.h < 2));
        }

        // Match new detections to existing tracks of the same kind (nearest
        // centre) so each target keeps its id and its box glides instead of jumping.
        function update(found, now) {
          found = found.filter(valid).slice(0, 12);
          const used = new Set();
          for (const f of found) {
            const cx = f.x + f.w / 2, cy = f.y + f.h / 2;
            let best = null, bestD = Infinity;
            for (const t of tracks) {
              if (used.has(t) || t.label !== f.label) continue;
              const d = Math.hypot(t.tx + t.tw / 2 - cx, t.ty + t.th / 2 - cy);
              if (d < bestD && d < Math.max(f.w, t.tw) * 0.8) { best = t; bestD = d; }
            }
            if (!best) {
              best = { id: nextId++, label: f.label, born: now, x: f.x, y: f.y, w: f.w, h: f.h };
              tracks.push(best);
            }
            used.add(best);
            Object.assign(best, { tx: f.x, ty: f.y, tw: f.w, th: f.h, score: f.score, points: f.points, seen: now });
          }
        }

        // --- Portrait-scan mode (live camera, not staged) ----------------------
        let scanMode = false, scanR = 0, gaugeVal = 0;
        const CY = "#22d3ee", MG = "#e879f9";

        // Mesh whose centre falls inside this face track's box.
        function matchMesh(t) {
          for (const m of meshes) {
            let mx = 0, my = 0;
            for (const p of m) { mx += p.x; my += p.y; }
            mx /= m.length; my /= m.length;
            if (mx > t.tx - t.tw * 0.2 && mx < t.tx + t.tw * 1.2 &&
                my > t.ty - t.th * 0.3 && my < t.ty + t.th * 1.3) return m;
          }
          return null;
        }

        // Join each landmark to its 3 nearest neighbours (built once, so the
        // wireframe keeps the same shape while the face moves).
        function buildEdges(m) {
          const seen = new Set(), edges = [];
          m.forEach((p, i) => {
            m.map((q, j) => [j, Math.hypot(p.x - q.x, p.y - q.y)])
              .filter(([j]) => j !== i)
              .sort((a, b) => a[1] - b[1])
              .slice(0, 3)
              .forEach(([j]) => {
                const key = Math.min(i, j) + "-" + Math.max(i, j);
                if (!seen.has(key)) { seen.add(key); edges.push([i, j]); }
              });
          });
          return edges;
        }

        function drawMesh(t, m, now, s, ox, oy, fade, e, locked) {
          if (!meshEdges) meshEdges = buildEdges(m);
          const k = reduceMotion ? 1 : 0.5;
          if (!t.mesh || t.mesh.length !== m.length) t.mesh = m.map(p => ({ x: p.x, y: p.y }));
          else t.mesh.forEach((p, i) => { p.x += (m[i].x - p.x) * k; p.y += (m[i].y - p.y) * k; });
          const P = t.mesh.map(p => ({ x: ox + p.x * s, y: oy + p.y * s }));
          ctx.globalAlpha = fade * (0.35 + 0.65 * e);

          // Wireframe draws itself in while locking on.
          const shown = Math.ceil(meshEdges.length * e);
          ctx.strokeStyle = "rgba(255, 255, 255, 0.55)";
          ctx.lineWidth = 1;
          ctx.beginPath();
          for (let i = 0; i < shown; i++) {
            const [a, b] = meshEdges[i];
            ctx.moveTo(P[a].x, P[a].y); ctx.lineTo(P[b].x, P[b].y);
          }
          ctx.stroke();

          ctx.shadowColor = CY; ctx.shadowBlur = 8; ctx.fillStyle = "#ffffff";
          P.forEach((p, i) => {
            const r = reduceMotion ? 2.5 : 2 + 0.9 * (1 + Math.sin(now / 280 + i * 1.7)) / 2;
            ctx.beginPath(); ctx.arc(p.x, p.y, r, 0, Math.PI * 2); ctx.fill();
          });
          ctx.shadowBlur = 0;

          // Scan line sweeping over the face + status tag above it.
          let x0 = Infinity, x1 = -Infinity, y0 = Infinity, y1 = -Infinity;
          for (const p of P) { x0 = Math.min(x0, p.x); x1 = Math.max(x1, p.x); y0 = Math.min(y0, p.y); y1 = Math.max(y1, p.y); }
          if (!reduceMotion) {
            const sy = y0 + ((Math.sin(now / 500) + 1) / 2) * (y1 - y0);
            const g = ctx.createLinearGradient(x0, 0, x1, 0);
            g.addColorStop(0, rgba(CY, 0)); g.addColorStop(0.5, rgba(CY, 0.8)); g.addColorStop(1, rgba(CY, 0));
            ctx.fillStyle = g; ctx.fillRect(x0, sy, x1 - x0, 1.5);
          }
          const tag = "FACE_" + String(t.id).padStart(2, "0") + "  " + (locked ? "MESH LOCKED" : "MAPPING...");
          ctx.font = "700 10px 'JetBrains Mono', monospace"; ctx.textBaseline = "middle";
          const tw = ctx.measureText(tag).width + 14, tx = (x0 + x1) / 2 - tw / 2, ty = Math.max(4, y0 - 30);
          ctx.fillStyle = "rgba(15, 23, 42, 0.7)"; ctx.fillRect(tx, ty, tw, 17);
          ctx.fillStyle = locked ? CY : "#fbbf24"; ctx.fillRect(tx, ty, 2, 17);
          ctx.fillText(tag, tx + 8, ty + 9);
          ctx.globalAlpha = 1;
        }

        function ring(x, y, r) { ctx.beginPath(); ctx.arc(x, y, r, 0, Math.PI * 2); }

        // A track counts once it has been visible for a moment (avoids flicker).
        function now0(t) { return performance.now() - t.born > 300; }

        // --- Face capture ---------------------------------------------------
        // Snapshot of a detected face (confidence >= 20%) with a 20% margin,
        // cropped square from the live video. Kept in memory only.
        const CAPTURE_MIN_SCORE = 0.2, CAPTURE_MARGIN = 0.2, CAPTURE_EVERY_MS = 3000;
        let capture = null;   // { img: canvas, id, score, time, at }
        function grabFace(t) {
          const vw = videoEl.videoWidth, vh = videoEl.videoHeight;
          if (!vw || !vh) return null;
          const side = Math.min(Math.max(t.tw, t.th) * (1 + CAPTURE_MARGIN * 2), vw, vh);
          const sx = Math.max(0, Math.min(vw - side, t.tx + t.tw / 2 - side / 2));
          const sy = Math.max(0, Math.min(vh - side, t.ty + t.th / 2 - side / 2));
          const c = document.createElement("canvas");
          c.width = c.height = 160;
          try { c.getContext("2d").drawImage(videoEl, sx, sy, side, side, 0, 0, 160, 160); } catch (e) { return null; }
          return { c, sx, sy, side };
        }
        // Snapshot + the face-mesh points (0..1 inside the photo) for the scan panel.
        function makeCapture(t, now) {
          const crop = grabFace(t);
          if (!crop) return null;
          const m = matchMesh(t);
          if (m && !meshEdges) meshEdges = buildEdges(m);
          return {
            img: crop.c, id: t.id, score: t.score, at: now,
            pts: m ? m.map(q => ({ x: (q.x - crop.sx) / crop.side, y: (q.y - crop.sy) / crop.side })) : [],
            time: new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }),
          };
        }
        // --- Scan quality (0..1) for the best face, with a hint for the weakest
        // factor. 100% = detector sure + good distance + centred + good light +
        // sharp. Checked every 300 ms on a 64x64 copy of the face.
        let quality = { at: -Infinity, value: 0, tip: "", perfect: false };
        const qCanvas = document.createElement("canvas");
        qCanvas.width = qCanvas.height = 64;
        const qCtx = qCanvas.getContext("2d", { willReadFrequently: true });
        function scanQuality(now) {
          if (now - quality.at < 300) return quality;
          const faces = tracks.filter(t => t.label === "face" && t.score != null && t.tw);
          const vw = videoEl.videoWidth, vh = videoEl.videoHeight;
          if (!faces.length || !vw || !vh) { quality = { at: now, value: 0, tip: "", perfect: false }; return quality; }
          const f = faces.reduce((a, b) => ((b.score || 0) > (a.score || 0) ? b : a));
          const clamp = v => Math.max(0, Math.min(1, v));

          const conf = clamp((f.score - 0.6) / 0.35);                       // 95%+ detector score = full marks
          const rel = f.th / vh;                                             // face height share of the frame
          const size = rel < 0.2 ? clamp(rel / 0.2) : rel > 0.7 ? clamp(1 - (rel - 0.7) / 0.25) : 1;
          const dist = Math.hypot((f.tx + f.tw / 2) / vw - 0.5, (f.ty + f.th / 2) / vh - 0.45);
          const center = dist < 0.1 ? 1 : clamp(1 - (dist - 0.1) / 0.25);

          let mean = 128, lap = 100;
          try {
            qCtx.drawImage(videoEl, f.tx, f.ty, f.tw, f.th, 0, 0, 64, 64);
            const d = qCtx.getImageData(0, 0, 64, 64).data;
            const g = new Float32Array(64 * 64);
            let sum = 0;
            for (let i = 0, j = 0; i < d.length; i += 4, j++) { g[j] = 0.299 * d[i] + 0.587 * d[i + 1] + 0.114 * d[i + 2]; sum += g[j]; }
            mean = sum / g.length;
            let s1 = 0, s2 = 0, n = 0;                                       // Laplacian variance = sharpness
            for (let y = 1; y < 63; y++) for (let x = 1; x < 63; x++) {
              const k = y * 64 + x;
              const v = 4 * g[k] - g[k - 1] - g[k + 1] - g[k - 64] - g[k + 64];
              s1 += v; s2 += v * v; n++;
            }
            lap = s2 / n - (s1 / n) * (s1 / n);
          } catch (e) {}
          const light = mean < 85 ? clamp(mean / 85) : mean > 195 ? clamp(1 - (mean - 195) / 45) : 1;
          const sharp = clamp(lap / 60);

          let value = conf * 0.3 + size * 0.2 + center * 0.15 + light * 0.2 + sharp * 0.15;
          const parts = [
            [conf, "Seedha camera ki taraf dekhiye"],
            [size, rel < 0.2 ? "Thoda paas aaiye" : "Thoda peeche hatiye"],
            [center, "Chehra beech mein laaiye"],
            [light, mean < 85 ? "Roshni badhaiye" : "Roshni thodi kam kijiye"],
            [sharp, "Hiliye mat, camera lens saaf kijiye"],
          ].sort((a, b) => a[0] - b[0]);
          const perfect = value >= 0.97;
          if (perfect) value = 1;
          quality = { at: now, value, perfect, tip: perfect ? "✓ PERFECT SCAN" : parts[0][1] };
          return quality;
        }

        function bestFace() {
          const faces = tracks.filter(t => t.label === "face" && (t.score || 0) >= CAPTURE_MIN_SCORE && now0(t));
          return faces.length ? faces.reduce((a, b) => ((b.score || 0) > (a.score || 0) ? b : a)) : null;
        }
        function refreshCapture(now) {
          if (capture && now - capture.at < CAPTURE_EVERY_MS) return;
          const f = bestFace();
          if (!f) return;
          const cap = makeCapture(f, now);
          if (cap) capture = cap;
        }

        // Face-scan panel, centred in the left column: the latest capture is
        // swept by a scan beam; mesh points and links light up as it passes.
        // Each new capture (every 3 s) gets a fresh 2 s scan, then "complete".
        const SCAN_MS = 2000;
        function drawFaceScan(T, now, lx, cy, colW, colH) {
          const s = Math.min(colW - 40, colH * 0.62, 190);
          if (s < 70) return;
          const x0 = lx - s / 2, y0 = cy - colH / 2 - 14;
          const live = !!capture && now - capture.at < CAPTURE_EVERY_MS * 3;
          const col = live ? CY : "#94a3b8";
          const pad = 10, L = 12;
          const prog = capture ? Math.min(1, (now - capture.at) / SCAN_MS) : 0;
          const done = live && prog >= 1;

          ctx.strokeStyle = rgba(col, 0.7); ctx.lineWidth = 1.5;
          [[x0 - pad, y0 - pad, 1, 1], [x0 + s + pad, y0 - pad, -1, 1],
           [x0 - pad, y0 + s + pad, 1, -1], [x0 + s + pad, y0 + s + pad, -1, -1]].forEach(([x, y, dx, dy]) => {
            ctx.beginPath(); ctx.moveTo(x, y + dy * L); ctx.lineTo(x, y); ctx.lineTo(x + dx * L, y); ctx.stroke();
          });
          ctx.font = "700 9px 'JetBrains Mono', monospace"; ctx.textAlign = "left"; ctx.textBaseline = "alphabetic";
          ctx.fillStyle = rgba(col, 0.9);
          ctx.fillText("FACE_SCAN", x0 - pad, y0 - pad - 8);

          ctx.save();
          ctx.beginPath(); ctx.roundRect ? ctx.roundRect(x0, y0, s, s, 8) : ctx.rect(x0, y0, s, s); ctx.clip();
          if (capture) {
            // Holographic duotone of the photo.
            ctx.globalAlpha = live ? 1 : 0.4;
            ctx.drawImage(capture.img, x0, y0, s, s);
            ctx.globalAlpha = 1;
            ctx.globalCompositeOperation = "color";
            ctx.fillStyle = "rgba(34, 211, 238, 0.55)"; ctx.fillRect(x0, y0, s, s);
            ctx.globalCompositeOperation = "source-over";
            ctx.fillStyle = "rgba(4, 18, 32, 0.28)"; ctx.fillRect(x0, y0, s, s);
            // Measurement grid.
            ctx.strokeStyle = rgba(CY, 0.12); ctx.lineWidth = 1;
            ctx.beginPath();
            for (let i = 1; i < 8; i++) {
              ctx.moveTo(x0 + i * s / 8, y0); ctx.lineTo(x0 + i * s / 8, y0 + s);
              ctx.moveTo(x0, y0 + i * s / 8); ctx.lineTo(x0 + s, y0 + i * s / 8);
            }
            ctx.stroke();

            const beamY = y0 + prog * s;
            // Not yet scanned: darker.
            if (!done) { ctx.fillStyle = "rgba(2, 8, 20, 0.45)"; ctx.fillRect(x0, beamY, s, y0 + s - beamY); }

            // Mesh on the photo: links + points revealed above the beam.
            const P = capture.pts.map(q => ({ x: x0 + q.x * s, y: y0 + q.y * s }));
            if (P.length && meshEdges) {
              ctx.strokeStyle = "rgba(255, 255, 255, 0.5)"; ctx.lineWidth = 0.8;
              ctx.beginPath();
              for (const [i, j] of meshEdges) {
                if (!P[i] || !P[j] || Math.max(P[i].y, P[j].y) > beamY) continue;
                ctx.moveTo(P[i].x, P[i].y); ctx.lineTo(P[j].x, P[j].y);
              }
              ctx.stroke();
              for (const q of P) {
                if (q.y > beamY + 2) continue;
                const near = done ? 0 : Math.max(0, 1 - Math.abs(q.y - beamY) / 14);
                ctx.fillStyle = near > 0 ? CY : "#ffffff";
                ring(q.x, q.y, 1.5 + near * 1.6); ctx.fill();
              }
            }

            if (!done) {
              // Beam with a soft trail.
              const g = ctx.createLinearGradient(0, beamY - 28, 0, beamY);
              g.addColorStop(0, rgba(CY, 0)); g.addColorStop(1, rgba(CY, 0.35));
              ctx.fillStyle = g; ctx.fillRect(x0, beamY - 28, s, 28);
              ctx.strokeStyle = CY; ctx.lineWidth = 1.5; ctx.shadowColor = CY; ctx.shadowBlur = 10;
              ctx.beginPath(); ctx.moveTo(x0, beamY); ctx.lineTo(x0 + s, beamY); ctx.stroke();
              ctx.shadowBlur = 0;
            }
          } else {
            // Waiting: dark tile with a slow spinning reticle.
            ctx.fillStyle = "rgba(15, 23, 42, 0.55)"; ctx.fillRect(x0, y0, s, s);
            ctx.strokeStyle = rgba(col, 0.4); ctx.lineWidth = 1.2;
            ctx.beginPath(); ctx.arc(lx, y0 + s / 2, s * 0.22, T / 900, T / 900 + 4.2); ctx.stroke();
            ctx.beginPath(); ctx.arc(lx, y0 + s / 2, s * 0.14, -T / 600, -T / 600 + 2.4); ctx.stroke();
          }
          ctx.restore();
          ctx.strokeStyle = done ? rgba(CY, 0.55 + 0.35 * Math.sin(T / 300)) : rgba(col, 0.35);
          ctx.lineWidth = done ? 1.5 : 1;
          if (ctx.roundRect) { ctx.beginPath(); ctx.roundRect(x0, y0, s, s, 8); ctx.stroke(); } else ctx.strokeRect(x0, y0, s, s);

          const ry = y0 + s + pad + 18;
          ctx.font = "700 10px 'JetBrains Mono', monospace"; ctx.fillStyle = live ? "#fff" : rgba(col, 0.8);
          ctx.fillText(!capture ? "WAITING FOR FACE" : done ? "SCAN COMPLETE" : live ? "ANALYZING " + Math.round(prog * 100) + "%" : "LAST SCAN", x0 - pad, ry);
          ctx.fillStyle = rgba(col, 0.2); ctx.fillRect(x0 - pad, ry + 7, s + pad * 2, 3);
          ctx.fillStyle = col; ctx.fillRect(x0 - pad, ry + 7, (s + pad * 2) * prog, 3);
          ctx.font = "600 9px 'JetBrains Mono', monospace"; ctx.fillStyle = rgba(col, 0.75);
          ctx.fillText(capture ? "FACE_" + String(capture.id).padStart(2, "0") + " · " +
                                 (capture.pts.length ? capture.pts.length + " LANDMARKS" : "MESH N/A")
                               : "MIN CONF " + Math.round(CAPTURE_MIN_SCORE * 100) + "%", x0 - pad, ry + 22);
        }

        // Face-capture panel, centred in the right column (rx = column centre).
        function drawFaceCapture(T, now, rx, cy, colW, colH) {
          const s = Math.min(colW - 40, colH * 0.62, 190);
          if (s < 70) return;
          // Same top edge as the human scan, so both labels line up.
          const x0 = rx - s / 2, y0 = cy - colH / 2 - 14;
          const live = !!capture && now - capture.at < CAPTURE_EVERY_MS * 3;
          const col = live ? CY : "#94a3b8";
          const pad = 10, L = 12;

          ctx.strokeStyle = rgba(col, 0.7); ctx.lineWidth = 1.5;
          [[x0 - pad, y0 - pad, 1, 1], [x0 + s + pad, y0 - pad, -1, 1],
           [x0 - pad, y0 + s + pad, 1, -1], [x0 + s + pad, y0 + s + pad, -1, -1]].forEach(([x, y, dx, dy]) => {
            ctx.beginPath(); ctx.moveTo(x, y + dy * L); ctx.lineTo(x, y); ctx.lineTo(x + dx * L, y); ctx.stroke();
          });
          ctx.font = "700 9px 'JetBrains Mono', monospace"; ctx.textAlign = "left"; ctx.textBaseline = "alphabetic";
          ctx.fillStyle = rgba(col, 0.9);
          ctx.fillText("FACE_CAPTURE", x0 - pad, y0 - pad - 8);

          ctx.save();
          ctx.beginPath(); ctx.roundRect ? ctx.roundRect(x0, y0, s, s, 8) : ctx.rect(x0, y0, s, s); ctx.clip();
          if (capture) {
            ctx.globalAlpha = live ? 1 : 0.45;
            ctx.drawImage(capture.img, x0, y0, s, s);
            ctx.globalAlpha = 1;
            // Cyan tint + raster lines for the HUD look.
            ctx.fillStyle = rgba(CY, 0.08); ctx.fillRect(x0, y0, s, s);
            ctx.fillStyle = "rgba(0, 0, 0, 0.12)";
            for (let y = y0; y < y0 + s; y += 3) ctx.fillRect(x0, y, s, 1);
            // Shutter flash right after a new capture.
            const since = now - capture.at;
            if (since < 350) { ctx.fillStyle = "rgba(255,255,255," + (0.6 * (1 - since / 350)) + ")"; ctx.fillRect(x0, y0, s, s); }
          } else {
            ctx.fillStyle = "rgba(15, 23, 42, 0.55)"; ctx.fillRect(x0, y0, s, s);
            ctx.strokeStyle = rgba(col, 0.35); ctx.lineWidth = 1.2;
            ring(rx, y0 + s * 0.4, s * 0.16); ctx.stroke();
            ctx.beginPath(); ctx.arc(rx, y0 + s * 0.95, s * 0.32, Math.PI, Math.PI * 2); ctx.stroke();
          }
          ctx.restore();
          ctx.strokeStyle = rgba(col, 0.35); ctx.lineWidth = 1;
          if (ctx.roundRect) { ctx.beginPath(); ctx.roundRect(x0, y0, s, s, 8); ctx.stroke(); } else ctx.strokeRect(x0, y0, s, s);
          // Small centre crosshair.
          ctx.strokeStyle = rgba(col, 0.6);
          ctx.beginPath(); ctx.moveTo(rx - 6, y0 + s / 2); ctx.lineTo(rx + 6, y0 + s / 2);
          ctx.moveTo(rx, y0 + s / 2 - 6); ctx.lineTo(rx, y0 + s / 2 + 6); ctx.stroke();

          const ry = y0 + s + pad + 18;
          ctx.font = "700 10px 'JetBrains Mono', monospace"; ctx.fillStyle = live ? "#fff" : rgba(col, 0.8);
          ctx.fillText(capture ? (live ? "FACE CAPTURED" : "LAST CAPTURE") : "WAITING FOR FACE", x0 - pad, ry);
          const sc = capture ? capture.score || 0 : 0;
          ctx.fillStyle = rgba(col, 0.2); ctx.fillRect(x0 - pad, ry + 7, s + pad * 2, 3);
          ctx.fillStyle = col; ctx.fillRect(x0 - pad, ry + 7, (s + pad * 2) * sc, 3);
          ctx.font = "600 9px 'JetBrains Mono', monospace"; ctx.fillStyle = rgba(col, 0.75);
          ctx.fillText(capture ? "FACE_" + String(capture.id).padStart(2, "0") + " · " + Math.round(sc * 100) + "% · " + capture.time
                               : "MIN CONF " + Math.round(CAPTURE_MIN_SCORE * 100) + "%", x0 - pad, ry + 22);
        }

        // While an info card is open, the portrait moves left so the card
        // sits beside the face instead of over it (eased, in px).
        let scanShift = 0, scanFrame = null, scanKey = "";
        function drawScanDecor(now, W, H) {
          const card = wrap.classList.contains("has-card");
          const room = card ? Math.max(W * 0.55, W - 340) : W;
          const want = card ? room / 2 - W / 2 : 0;
          scanShift += (want - scanShift) * (reduceMotion ? 1 : 0.12);
          if (Math.abs(want - scanShift) < 0.5) scanShift = want;
          wrap.style.setProperty("--scan-shift", scanShift.toFixed(1) + "px");
          const cx = W / 2 + scanShift, cy = H / 2;
          const R = Math.min(room, H) * 0.36;
          // Full camera photo (nothing cropped) inside the circle: the photo's
          // corners touch the ring; a blurred copy of the feed fills the rest.
          const aspect = videoEl.videoWidth && videoEl.videoHeight ? videoEl.videoWidth / videoEl.videoHeight : 4 / 3;
          const diag = 2 * R * 0.985;
          const fw = diag * aspect / Math.sqrt(1 + aspect * aspect), fh = fw / aspect;
          const fx = cx - fw / 2, fy = cy - fh / 2;
          scanFrame = { x: fx, y: fy, w: fw, h: fh };
          const key = [fx, fy, fw, fh, R].map(v => v.toFixed(0)).join(",");
          if (key !== scanKey) {
            scanKey = key;
            wrap.style.setProperty("--fx", (fx - scanShift) + "px");   // video moves via --scan-shift
            wrap.style.setProperty("--fy", fy + "px");
            wrap.style.setProperty("--fw", fw + "px");
            wrap.style.setProperty("--fh", fh + "px");
            wrap.style.setProperty("--cx", (cx - scanShift) + "px");
            wrap.style.setProperty("--cy", cy + "px");
            wrap.style.setProperty("--cr", R + "px");
          }
          const T = reduceMotion ? 0 : now;

          // Layout: two side columns in the free space left / right of the
          // heptagon, both vertically centred on the portrait. Human scan on
          // the left, face capture on the right (hidden while a card is open).
          const clear = R * 1.32;
          const leftW = cx - clear - 16, rightW = W - (cx + clear) - 16;
          const lx = 16 + leftW / 2, rx = cx + clear + rightW / 2;
          const showLeft = leftW > 110, showRight = !card && rightW > 110;
          const colH = Math.min(H * 0.42, 320);
          const colTop = cy - colH / 2 - 14;
          const gridY = colTop + colH + 70;

          // Twinkling dot grids under each column.
          ctx.fillStyle = CY;
          for (let i = 0; i < 6; i++) for (let j = 0; j < 3; j++) {
            ctx.globalAlpha = 0.15 + 0.35 * Math.abs(Math.sin(T / 900 + i * 1.3 + j));
            if (showLeft && gridY + 28 < H - 20) { ring(lx - 35 + i * 14, gridY + j * 14, 1.4); ctx.fill(); }
            if (showRight && gridY + 28 < H - 50) { ring(rx - 35 + i * 14, gridY + j * 14, 1.6); ctx.fill(); }
          }
          ctx.globalAlpha = 1;

          // "+" marks above the capture column.
          // (Only when there's room under the 🔍 search button.)
          if (showRight && colTop - 64 > 200) {
            ctx.strokeStyle = rgba(MG, 0.55); ctx.lineWidth = 2;
            for (let i = 0; i < 3; i++) {
              const px = rx - 28 + i * 28, py = colTop - 64;
              ctx.beginPath(); ctx.moveTo(px - 7, py); ctx.lineTo(px + 7, py); ctx.moveTo(px, py - 7); ctx.lineTo(px, py + 7); ctx.stroke();
            }
          }

          // Circuit lines running in from the left edge above the human scan.
          if (showLeft && colTop - 70 > 70) {
            ctx.lineWidth = 1.5;
            [[-72, 0.7], [-58, 1], [-44, 0.45]].forEach(([dy, k], i) => {
              const yy = colTop + dy, x2 = Math.max(40, (lx + 20) * k);
              ctx.strokeStyle = rgba(CY, 0.7);
              ctx.beginPath(); ctx.moveTo(0, yy); ctx.lineTo(x2, yy); ctx.stroke();
              ring(x2 + 5, yy, 5); ctx.stroke();
              ctx.fillStyle = "#fff";
              ring(((T / 1400 + i * 0.33) % 1) * x2, yy, 2); ctx.fill();
            });
          }

          // Rotating neon heptagon around the portrait.
          const rot = T / 40000 - Math.PI / 2, HR = R * 1.24;
          const V = Array.from({ length: 7 }, (_, i) => {
            const a = rot + i * Math.PI * 2 / 7;
            return { x: cx + Math.cos(a) * HR, y: cy + Math.sin(a) * HR, a };
          });
          const grad = ctx.createLinearGradient(cx - HR, cy - HR, cx + HR, cy + HR);
          grad.addColorStop(0, CY); grad.addColorStop(0.5, "#818cf8"); grad.addColorStop(1, MG);
          ctx.strokeStyle = grad; ctx.lineWidth = 2; ctx.shadowColor = "#818cf8"; ctx.shadowBlur = 12;
          ctx.beginPath();
          V.forEach((p, i) => (i ? ctx.lineTo(p.x, p.y) : ctx.moveTo(p.x, p.y)));
          ctx.closePath(); ctx.stroke();
          ctx.lineWidth = 1; ctx.globalAlpha = 0.45;
          ctx.beginPath();
          V.forEach((p, i) => {
            if (i % 2) return;
            ctx.moveTo(p.x, p.y);
            ctx.lineTo(cx + Math.cos(p.a) * R * 1.04, cy + Math.sin(p.a) * R * 1.04);
          });
          ctx.stroke();
          ctx.globalAlpha = 1;
          V.forEach((p, i) => {
            const pr = 5 + 1.5 * Math.sin(T / 500 + i), col = i % 3 === 0 ? MG : CY;
            ctx.fillStyle = col; ctx.shadowColor = col; ctx.shadowBlur = 16;
            ring(p.x, p.y, pr); ctx.fill();
            ctx.shadowBlur = 0; ctx.fillStyle = "#fff";
            ring(p.x, p.y, pr * 0.4); ctx.fill();
          });

          // Thin glowing edge around the full photo, then the portrait ring.
          ctx.lineWidth = 1.2; ctx.strokeStyle = rgba(CY, 0.45);
          if (ctx.roundRect) { ctx.beginPath(); ctx.roundRect(fx, fy, fw, fh, 10); ctx.stroke(); } else ctx.strokeRect(fx, fy, fw, fh);
          ctx.lineWidth = 3; ctx.strokeStyle = rgba(CY, 0.9); ctx.shadowColor = CY; ctx.shadowBlur = 20;
          ring(cx, cy, R); ctx.stroke(); ctx.shadowBlur = 0;
          ctx.save(); ctx.translate(cx, cy); ctx.rotate(T / 6000);
          ctx.setLineDash([4, 10]); ctx.lineWidth = 1.5; ctx.strokeStyle = rgba(MG, 0.6);
          ring(0, 0, R * 1.07); ctx.stroke();
          ctx.setLineDash([]); ctx.restore();

          // Scan-quality gauge (spins while searching) + a hint to reach 100%.
          const faces = tracks.filter(t => t.label === "face" && t.score != null);
          const q = scanQuality(now);
          gaugeVal += (q.value - gaugeVal) * 0.1;
          if (q.perfect && gaugeVal > 0.995) gaugeVal = 1;
          // In the circle's free band above the photo (never over the face).
          const gr = R * 0.12, gx = cx - R * 0.36, gy = cy - R * 0.78;
          const good = faces.length && q.perfect;
          ctx.fillStyle = good ? "rgba(6, 78, 59, 0.6)" : "rgba(15, 23, 42, 0.5)"; ring(gx, gy, gr); ctx.fill();
          ctx.lineWidth = 2; ctx.strokeStyle = "rgba(255, 255, 255, 0.25)"; ring(gx, gy, gr); ctx.stroke();
          ctx.lineWidth = 3; ctx.strokeStyle = good ? "#34d399" : "#fff"; ctx.lineCap = "round";
          if (good) { ctx.shadowColor = "#34d399"; ctx.shadowBlur = 14; }
          ctx.beginPath();
          if (faces.length) ctx.arc(gx, gy, gr, -Math.PI / 2, -Math.PI / 2 + gaugeVal * Math.PI * 2);
          else ctx.arc(gx, gy, gr, T / 300, T / 300 + 1.2);
          ctx.stroke(); ctx.lineCap = "butt"; ctx.shadowBlur = 0;
          ctx.fillStyle = "#fff"; ctx.textAlign = "center"; ctx.textBaseline = "middle";
          ctx.font = "700 " + Math.round(gr * 0.5) + "px 'JetBrains Mono', monospace";
          ctx.fillText(faces.length ? Math.round(gaugeVal * 100) + "%" : "--", gx, gy - gr * 0.08);
          ctx.font = "600 " + Math.max(7, Math.round(gr * 0.2)) + "px 'JetBrains Mono', monospace";
          ctx.fillStyle = good ? "#a7f3d0" : rgba(CY, 0.9);
          ctx.fillText("QUALITY", gx, gy + gr * 0.4);
          // Hint beside the gauge: what to change to reach 100%.
          if (faces.length && q.tip) {
            ctx.textAlign = "left";
            ctx.font = "700 " + Math.max(10, Math.round(gr * 0.24)) + "px 'JetBrains Mono', monospace";
            const tx = gx + gr + 12, ty = gy;
            const tw = ctx.measureText(q.tip).width;
            ctx.fillStyle = "rgba(15, 23, 42, 0.7)";
            if (ctx.roundRect) { ctx.beginPath(); ctx.roundRect(tx - 8, ty - 12, tw + 16, 24, 12); ctx.fill(); }
            ctx.fillStyle = q.perfect ? "#34d399" : "#fbbf24";
            ctx.fillText(q.tip, tx, ty + 1);
          }

          // Rotating dials (right side).
          // Dials in the free band below the photo.
          [[cx + R * 0.36, cy + R * 0.79, R * 0.11, 1], [cx - R * 0.36, cy + R * 0.8, R * 0.08, -1.6],
           [cx + R * 0.62, cy + R * 0.68, R * 0.05, 2.4]].forEach(([dx, dy, dr, sp]) => {
            ctx.strokeStyle = "rgba(255, 255, 255, 0.55)"; ctx.lineWidth = 1;
            ring(dx, dy, dr); ctx.stroke();
            ctx.strokeStyle = "rgba(255, 255, 255, 0.9)"; ctx.lineWidth = 2;
            const a = T / 1000 * sp;
            ctx.beginPath(); ctx.arc(dx, dy, dr * 0.72, a, a + 1.6); ctx.stroke();
            ctx.beginPath(); ctx.arc(dx, dy, dr * 0.72, a + Math.PI, a + Math.PI + 0.8); ctx.stroke();
            ctx.fillStyle = "#fff"; ring(dx, dy, 1.5); ctx.fill();
          });

          refreshCapture(now);
          if (showLeft) drawFaceScan(T, now, lx, cy, leftW, colH);
          if (showRight) drawFaceCapture(T, now, rx, cy, rightW, colH);

          // Status line under the portrait.
          ctx.font = "600 10px 'JetBrains Mono', monospace";
          ctx.fillStyle = rgba(CY, 0.85);
          const hasFace = tracks.some(t => t.label === "face");
          ctx.fillText("FACE_SCAN // " + (hasFace ? "TARGET ACQUIRED" : "SEARCHING..."), cx, Math.min(H - 14, cy + R * 1.3));
          ctx.textAlign = "start"; ctx.textBaseline = "alphabetic";
        }

        function drawTrack(t, now, s, ox, oy, W, H) {
          const isFace = t.label === "face";
          const k = reduceMotion ? 1 : (isFace ? 0.35 : 0.2);
          t.x += (t.tx - t.x) * k; t.y += (t.ty - t.y) * k;
          t.w += (t.tw - t.w) * k; t.h += (t.th - t.h) * k;
          const lock = reduceMotion ? 1 : Math.min(1, (now - t.born) / 550);
          const e = 1 - Math.pow(1 - lock, 3);
          // Objects refresh less often, so they get a longer grace period.
          const hold = isFace ? 150 : 450;
          const fade = Math.max(0, Math.min(1, 1 - (now - t.seen - hold) / 450));
          const locked = lock >= 1;
          const c = !locked ? "#fbbf24" : isFace ? "#22d3ee" : "#4ade80";

          if (scanMode) {
            // The portrait circle already frames the person; faces get the mesh.
            if (t.label === "person") return;
            if (isFace) {
              const m = matchMesh(t);
              if (m) { drawMesh(t, m, now, s, ox, oy, fade, e, locked); return; }
            }
          }

          // Pad face boxes so they frame the whole head; while locking on the
          // box starts oversized and snaps in.
          const pad = isFace ? 0.12 : 0.02, grow = (1 - e) * 0.5;
          let bw = t.w * s * (1 + pad * 2), bh = t.h * s * (1 + pad * 2);
          let bx = ox + (t.x - t.w * pad) * s, by = oy + (t.y - t.h * pad) * s;
          bx -= bw * grow / 2; by -= bh * grow / 2; bw *= 1 + grow; bh *= 1 + grow;
          ctx.globalAlpha = fade * (0.4 + 0.6 * e);

          // Guide lines out to the panel edges (faces only, to limit clutter).
          if (isFace) {
            ctx.strokeStyle = rgba(c, 0.22); ctx.lineWidth = 1; ctx.setLineDash([2, 6]);
            ctx.beginPath();
            ctx.moveTo(0, by + bh / 2); ctx.lineTo(bx, by + bh / 2);
            ctx.moveTo(bx + bw, by + bh / 2); ctx.lineTo(W, by + bh / 2);
            ctx.moveTo(bx + bw / 2, 0); ctx.lineTo(bx + bw / 2, by);
            ctx.moveTo(bx + bw / 2, by + bh); ctx.lineTo(bx + bw / 2, H);
            ctx.stroke(); ctx.setLineDash([]);
          }

          // Faint frame + glowing corner brackets.
          ctx.lineWidth = 1;
          ctx.strokeStyle = rgba(c, 0.3); ctx.strokeRect(bx, by, bw, bh);
          const L = Math.min(bw, bh) * 0.22;
          // Brief "focus confirmed" pulse right after locking, like a camera AF.
          const since = now - t.born - 550;
          const pulse = locked && since < 350 && !reduceMotion ? 1 - since / 350 : 0;
          ctx.strokeStyle = c; ctx.lineWidth = 2.5 + pulse * 2.5; ctx.shadowColor = c; ctx.shadowBlur = 10 + pulse * 20;
          ctx.beginPath();
          ctx.moveTo(bx, by + L); ctx.lineTo(bx, by); ctx.lineTo(bx + L, by);
          ctx.moveTo(bx + bw - L, by); ctx.lineTo(bx + bw, by); ctx.lineTo(bx + bw, by + L);
          ctx.moveTo(bx + bw, by + bh - L); ctx.lineTo(bx + bw, by + bh); ctx.lineTo(bx + bw - L, by + bh);
          ctx.moveTo(bx + L, by + bh); ctx.lineTo(bx, by + bh); ctx.lineTo(bx, by + bh - L);
          ctx.stroke(); ctx.shadowBlur = 0;

          // Centre focus point.
          const fx = bx + bw / 2, fy = by + bh / 2, fr = Math.max(6, Math.min(bw, bh) * 0.05);
          ctx.lineWidth = 1.5;
          ctx.beginPath();
          ctx.moveTo(fx - fr, fy); ctx.lineTo(fx + fr, fy);
          ctx.moveTo(fx, fy - fr); ctx.lineTo(fx, fy + fr);
          ctx.stroke();

          // Scan line sweeping inside face boxes.
          if (isFace && !reduceMotion) {
            const sy = by + ((Math.sin(now / 450) + 1) / 2) * bh;
            const g = ctx.createLinearGradient(bx, 0, bx + bw, 0);
            g.addColorStop(0, rgba(c, 0)); g.addColorStop(0.5, rgba(c, 0.7)); g.addColorStop(1, rgba(c, 0));
            ctx.fillStyle = g; ctx.fillRect(bx, sy, bw, 1.5);
          }

          // Landmarks (eyes, nose, mouth, ears), shifted with the smoothed box.
          ctx.fillStyle = rgba(c, 0.9);
          for (const p of t.points || []) {
            ctx.beginPath();
            ctx.arc(ox + (p.x + t.x - t.tx) * s, oy + (p.y + t.y - t.ty) * s, 2, 0, Math.PI * 2);
            ctx.fill();
          }

          // Name / status tag above the box, position readout below face boxes.
          const name = t.label.toUpperCase().replace(/ +/g, "_");
          const tag = name + "_" + String(t.id).padStart(2, "0") + "  " + (locked ? "AF LOCKED" : "FOCUSING") +
            (t.score != null ? "  " + Math.round(t.score * 100) + "%" : "");
          ctx.font = "700 10px 'JetBrains Mono', monospace"; ctx.textBaseline = "middle";
          const ly = by - 20 >= 0 ? by - 20 : by + 2;
          ctx.fillStyle = rgba(c, 0.85); ctx.fillRect(bx, ly, ctx.measureText(tag).width + 12, 16);
          ctx.fillStyle = "#04121a"; ctx.fillText(tag, bx + 6, ly + 8);
          if (isFace) {
            const vw = videoEl.videoWidth, vh = videoEl.videoHeight;
            ctx.font = "10px 'JetBrains Mono', monospace"; ctx.fillStyle = rgba(c, 0.8);
            ctx.fillText("X " + ((t.x + t.w / 2) / vw).toFixed(2) + "  Y " + ((t.y + t.h / 2) / vh).toFixed(2) +
              "  " + Math.round(t.w) + "PX", bx, Math.min(H - 8, by + bh + 12));
          }
          ctx.globalAlpha = 1;
        }

        function draw(now) {
          const W = canvas.clientWidth, H = canvas.clientHeight;
          const dpr = Math.min(window.devicePixelRatio || 1, 2);
          if (canvas.width !== Math.round(W * dpr) || canvas.height !== Math.round(H * dpr)) {
            canvas.width = Math.round(W * dpr); canvas.height = Math.round(H * dpr);
          }
          ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
          ctx.clearRect(0, 0, W, H);
          tracks = tracks.filter(t => now - t.seen < (t.label === "face" ? 600 : 900));
          wrap.classList.toggle("tracking", tracks.length > 0);
          try { checkNotify(now); } catch (e) { console.warn("detections log:", e); }
          if (detect) {
            trackEl.textContent = detectErrors > 30 ? "DETECTOR ERROR · RELOAD PAGE"
              : tracks.length ? "TRACKING" : "SEARCHING...";
            facesEl.textContent = "TARGETS: " + tracks.length;
          }
          scanMode = wrap.classList.contains("is-live") && !wrap.classList.contains("staged");
          if (scanMode) {
            try { drawScanDecor(now, W, H); } catch (e) { console.warn("scan decor:", e); }
          }
          const vw = videoEl.videoWidth, vh = videoEl.videoHeight;
          if (!vw || !vh) return;
          // Map video pixels to the panel: "cover" in scan mode (cropped to
          // fill the circle), otherwise "contain" (letterboxed).
          // Scan mode: the whole video is shown inside scanFrame (nothing cropped).
          const sf = scanMode && scanFrame;
          const s = sf ? Math.min(sf.w / vw, sf.h / vh) : Math.min(W / vw, H / vh);
          const ox = sf ? sf.x + (sf.w - vw * s) / 2 : (W - vw * s) / 2;
          const oy = sf ? sf.y + (sf.h - vh * s) / 2 : (H - vh * s) / 2;
          // Big objects first so faces and small items draw on top.
          tracks.sort((a, b) => b.w * b.h - a.w * a.h);
          for (const t of tracks) {
            try { drawTrack(t, now, s, ox, oy, W, H); } catch (e) { ctx.globalAlpha = 1; ctx.shadowBlur = 0; }
          }
        }

        function loop() {
          rafId = null;
          if (!running) return;
          if (!busy && detect && videoEl.readyState >= 2 && videoEl.currentTime !== lastVideoTime) {
            lastVideoTime = videoEl.currentTime;
            busy = true;
            Promise.resolve()
              .then(() => detect(videoEl, performance.now()))
              .then(faces => { if (running) update(faces, performance.now()); })
              .catch(() => {})
              .finally(() => { busy = false; });
          }
          // Keep the loop alive whatever happens while drawing.
          try { draw(performance.now()); } catch (e) { console.warn("face overlay:", e); }
          rafId = requestAnimationFrame(loop);
        }

        function start() {
          running = true;
          if (detectBox) detectBox.classList.add("live");
          announced.clear();   // new camera session: announce everything once again
          voiceQueue = [];
          loggedFaces.clear(); faceLastSeen = -Infinity; lastFaceLog = -Infinity;
          trackEl.textContent = detect ? "SEARCHING..." : "MODEL: LOADING...";
          if (!loading) {
            loading = load().then(d => {
              detect = d;
              if (!d && running) trackEl.textContent = "TRACKING: N/A";
            });
          }
          if (rafId === null) rafId = requestAnimationFrame(loop);
        }

        function stop() {
          running = false;
          if (detectBox) detectBox.classList.remove("live");
          if (rafId !== null) cancelAnimationFrame(rafId);
          rafId = null;
          tracks = [];
          meshes = [];
          capture = null;
          nextId = 1;
          lastVideoTime = -1;
          ctx.setTransform(1, 0, 0, 1, 0, 0);
          ctx.clearRect(0, 0, canvas.width, canvas.height);
          wrap.classList.remove("tracking");
          trackEl.textContent = "";
          facesEl.textContent = "";
        }

        return { start, stop };
      })();

      // --- Geotag: date/time stamp, IP addresses and location on the feed ---
      // Location comes from the public IP first (via /netinfo), then is
      // upgraded to the browser's own position if the user allows it.
      // Real place name for a precise position (server-side OpenStreetMap
      // lookup, cached ~10 m). Resolves to null if unavailable.
      const placeCache = new Map();
      function placeFor(lat, lon) {
        const key = lat.toFixed(4) + "," + lon.toFixed(4);
        if (!placeCache.has(key)) {
          placeCache.set(key, fetch("/geo/reverse?lat=" + lat + "&lon=" + lon)
            .then(r => r.json()).then(a => (a && a.ok ? a : null)).catch(() => null));
        }
        return placeCache.get(key);
      }

      const geoTag = (() => {
        const stampEl = document.getElementById("hudStamp");
        const ipEl = document.getElementById("hudIp");
        const geoEl = document.getElementById("hudGeo");
        const placeEl = document.getElementById("hudPlace");
        const pad = n => String(n).padStart(2, "0");
        const coord = (v, pos, neg) => Math.abs(v).toFixed(4) + "°" + (v >= 0 ? pos : neg);

        function stamp() {
          const d = new Date();
          stampEl.textContent = d.getFullYear() + "-" + pad(d.getMonth() + 1) + "-" + pad(d.getDate()) +
            " " + pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
        }
        function showCoords(lat, lon, source) {
          geoEl.textContent = coord(lat, "N", "S") + " " + coord(lon, "E", "W") + " · " + source;
        }

        async function locate() {
          try {
            const n = await (await fetch("/netinfo")).json();
            ipEl.textContent = [n.lan_ip, n.public_ip && "PUB " + n.public_ip].filter(Boolean).join(" · ") || "--";
            if (n.lat != null && n.lon != null) showCoords(n.lat, n.lon, "IP-GEO");
            else geoEl.textContent = "UNAVAILABLE";
            placeEl.textContent = [n.city, n.country_code].filter(Boolean).join(", ").toUpperCase();
          } catch (e) {
            geoEl.textContent = "OFFLINE";
          }
          if (navigator.geolocation) {
            navigator.geolocation.getCurrentPosition(
              async p => {
                showCoords(p.coords.latitude, p.coords.longitude, "GPS ±" + Math.round(p.coords.accuracy) + "M");
                // Replace the IP city with the real place name.
                const a = await placeFor(p.coords.latitude, p.coords.longitude);
                if (a) placeEl.textContent = (a.short + (a.country_code ? ", " + a.country_code : "")).toUpperCase();
              },
              () => {},  // denied / unavailable: keep the IP-based position
              { enableHighAccuracy: true, timeout: 10000, maximumAge: 300000 },
            );
          }
        }

        return {
          start() {
            stamp();
            locate();  // cheap: the server caches the IP lookup
          },
          tick: stamp,
        };
      })();

      // --- Feed HUD: live/standby state, uptime clock, resolution readout ---
      const feedHud = (() => {
        const wrap = document.querySelector(".video-wrap");
        const modeEl = document.getElementById("hudMode");
        const clockEl = document.getElementById("hudClock");
        const resEl = document.getElementById("hudRes");
        let started = 0, timer = null;
        const pad = n => String(n).padStart(2, "0");
        function tick() {
          const s = Math.floor((Date.now() - started) / 1000);
          clockEl.textContent = pad(Math.floor(s / 3600)) + ":" + pad(Math.floor(s / 60) % 60) + ":" + pad(s % 60);
          geoTag.tick();
        }
        // The scan beam travels the panel's real height.
        new ResizeObserver(() => wrap.style.setProperty("--feed-h", wrap.clientHeight + "px")).observe(wrap);
        return {
          live(track) {
            wrap.classList.add("is-live");
            wrap.classList.remove("booting");
            void wrap.offsetWidth; // restart the boot animation
            wrap.classList.add("booting");
            setTimeout(() => wrap.classList.remove("booting"), 950);
            modeEl.textContent = "LIVE · CAM_01";
            const st = track && track.getSettings ? track.getSettings() : {};
            resEl.textContent = st.width ? `${st.width}x${st.height} · ${Math.round(st.frameRate || 30)}FPS` : "SIGNAL_OK";
            started = Date.now();
            clearInterval(timer);
            tick();
            timer = setInterval(tick, 1000);
            faceTrack.start();
            geoTag.start();
          },
          standby() {
            faceTrack.stop();
            wrap.classList.remove("is-live", "booting");
            modeEl.textContent = "STANDBY";
            resEl.textContent = "NO_SIGNAL";
            clearInterval(timer);
            clockEl.textContent = "--:--:--";
          },
        };
      })();

      // The camera stays on until the user turns it off (Camera Power / Camera
      // Off / "camera band karo"). That choice is remembered, so a page reload
      // re-opens it, and a dropped webcam (sleep, driver hiccup) reconnects.
      const CAM_KEY = "saraCameraOn";
      function cameraWanted() {
        try { return localStorage.getItem(CAM_KEY) === "1"; } catch (e) { return false; }
      }
      function setCameraWanted(on) {
        try { localStorage.setItem(CAM_KEY, on ? "1" : "0"); } catch (e) {}
      }
      let camRetry = null;

      // Resolves true once the camera is live, false if permission was denied
      // or no camera is available.
      async function startWebcamInPage(opts) {
        opts = opts || {};
        clearTimeout(camRetry);
        window.saraCamError = "";
        try {
          if (stream) { stream.getTracks().forEach(track => track.stop()); stream = null; }   // release the old camera first
          if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) throw Object.assign(new Error("unsupported"), { name: "unsupported" });

          const constraints = { video: true, audio: false };
          if (opts.deviceId) constraints.video = { deviceId: { exact: opts.deviceId } };
          else if (opts.facingMode) constraints.video = { facingMode: { ideal: opts.facingMode }, width: { ideal: 1280 }, height: { ideal: 720 } };
          else if (cameraSelect.value) {
            constraints.video = { deviceId: { exact: cameraSelect.value } };
          }

          stream = await navigator.mediaDevices.getUserMedia(constraints);
          const track = stream.getVideoTracks()[0];
          videoEl.srcObject = stream;
          const vb = document.getElementById("videoBlur"); if (vb) { vb.srcObject = stream; vb.play().catch(() => {}); }
          videoEl.style.display = "block";
          if (noSignal) noSignal.style.display = "none";
          camToggle.checked = true;
          setCameraWanted(true);
          feedHud.live(track);
          statusEl.textContent = "SIGNAL_ACQUIRED: Camera active.";

          // Lost the device without the user asking? Reconnect.
          track.addEventListener("ended", () => {
            if (!cameraWanted() || !stream || stream.getVideoTracks()[0] !== track) return;
            statusEl.textContent = "SIGNAL_LOST: Reconnecting camera...";
            camRetry = setTimeout(startWebcamInPage, 2000);
          });

          loadCameras(); // Get actual labels once permission is granted
          window.dispatchEvent(new CustomEvent("sara:camera", { detail: { on: true } }));
          return true;
        } catch (e) {
          window.saraCamError = (e && e.name) || "unknown";
          window.dispatchEvent(new CustomEvent("sara:camera", { detail: { on: false, error: window.saraCamError } }));
          const denied = e && (e.name === "NotAllowedError" || e.name === "SecurityError");
          statusEl.textContent = denied
            ? "ERROR: Camera permission denied. Allow it from the address bar."
            : "ERROR: Camera unavailable (" + ((e && e.name) || "unknown") + ").";
          camToggle.checked = false;
          if (denied) setCameraWanted(false);
          else if (cameraWanted()) camRetry = setTimeout(startWebcamInPage, 5000);  // busy? try again
          return false;
        }
      }

      // Only called when the user explicitly turns the camera off.
      function stopWebcamInPage() {
        clearTimeout(camRetry);
        setCameraWanted(false);
        if (stream) {
          stream.getTracks().forEach(track => track.stop());
          stream = null;
          videoEl.srcObject = null;
          const vb0 = document.getElementById("videoBlur"); if (vb0) vb0.srcObject = null;
          videoEl.style.display = "none";
          if (noSignal) noSignal.style.display = "block";
          camToggle.checked = false;
          feedHud.standby();
          statusEl.textContent = "SIGNAL_LOST: Camera offline.";
        }
        window.dispatchEvent(new CustomEvent("sara:camera", { detail: { on: false } }));
      }
      window.saraCamStream = () => (stream && stream.active ? stream : null);

      camToggle.addEventListener("change", (e) => {
        if (e.target.checked) {
          startWebcamInPage();
        } else {
          stopWebcamInPage();
        }
      });

      // Dedicated "Camera Off" button — stops the in-page camera and the
      // server-side (OpenCV) camera window if one is running.
      const camOffBtn = document.getElementById("camOffBtn");
      if (camOffBtn) {
        camOffBtn.addEventListener("click", () => {
          stopWebcamInPage();
          fetch(`/run?text=${encodeURIComponent("close camera")}`, { method: "POST" }).catch(() => {});
          statusEl.textContent = "SIGNAL_LOST: Camera turned off.";
        });
      }

      cameraSelect.addEventListener("change", () => {
        camToggle.checked = true;
        startWebcamInPage();
      });
      loadCameras();

      // Re-open the camera after a reload if it was left on: desktop only, where the
      // feed is on screen. On phones the camera starts only from a visible camera screen.
      if (cameraWanted() && !window.matchMedia("(max-width: 767px), (orientation: landscape) and (max-width: 1000px) and (max-height: 500px)").matches) startWebcamInPage();

      // --- Voice output (browser text-to-speech) ---
      const voiceToggle = document.getElementById("voiceToggle");
      let voiceOut = localStorage.getItem("voiceOut") !== "off";
      function paintVoiceToggle() {
        voiceToggle.textContent = voiceOut ? "🔊" : "🔇";
        voiceToggle.removeAttribute("title");
        voiceToggle.dataset.tip = voiceOut
          ? "Sara ki awaaz ON: jawab bolkar sunati hai. Click = awaaz band (sirf text dikhega)."
          : "Sara ki awaaz OFF: jawab sirf screen par likha aata hai. Click = awaaz ON.";
      }
      paintVoiceToggle();
      voiceToggle.addEventListener("click", () => {
        voiceOut = !voiceOut;
        localStorage.setItem("voiceOut", voiceOut ? "on" : "off");
        if (!voiceOut) stopSpeaking();
        paintVoiceToggle();
      });

      // --- Auto Mic: hands-free conversation ---------------------------------
      // When ON, the mic opens on its own and re-opens after every answer, once
      // Sara has finished speaking (so she never hears herself). It turns off
      // when you say "stop listening" / "bas karo", press Stop, or stay silent
      // three times in a row.
      // --- Audio session: exactly one module owns the mic and the speaker -------
      // ASSISTANT_MODE: the dashboard assistant (Auto Mic, spoken replies, notices).
      // FRIEND_MODE / FRIEND_CAMERA_MODE: SARA Friend (camera in front or not).
      // IDLE: nobody (logout / page hidden). Switching owner suspends the old one
      // (speech cancelled, mic aborted) and bumps an epoch, so a reply or timer
      // started under the old owner can never speak or listen afterwards.
      // Media players (radio, Quran, music) are not voices and are left alone.
      const saraAudio = (() => {
        let mode = "ASSISTANT_MODE", epoch = 0;
        const handlers = {};
        const ownerOf = (m) => (m === "ASSISTANT_MODE" ? "assistant" : m === "IDLE" ? null : "friend");
        function enter(next) {
          if (next === mode) return;
          const before = ownerOf(mode), after = ownerOf(next);
          mode = next; epoch++;
          document.documentElement.dataset.audio = next;
          if (before !== after) {
            if (before && handlers[before]) { try { handlers[before].suspend(); } catch (e) {} }
            if (after && handlers[after] && handlers[after].resume) { try { handlers[after].resume(); } catch (e) {} }
          }
          window.dispatchEvent(new CustomEvent("sara:audio", { detail: { mode: next } }));
        }
        return {
          get mode() { return mode; }, get epoch() { return epoch; },
          owns: (who) => ownerOf(mode) === who,
          valid: (who, tok) => ownerOf(mode) === who && tok === epoch,
          register: (who, h) => { handlers[who] = h; },
          enter,
        };
      })();
      window.saraAudio = saraAudio;
      document.documentElement.dataset.audio = saraAudio.mode;
      // Logging out or leaving the page: nobody keeps the mic or speaker.
      document.addEventListener("click", (e) => { if (e.target.closest && e.target.closest('a[href="/logout"]')) saraAudio.enter("IDLE"); }, true);
      window.addEventListener("pagehide", () => saraAudio.enter("IDLE"));
      window.addEventListener("pageshow", (e) => {
        if (!e.persisted) return;
        const fw = document.getElementById("friendWin");
        saraAudio.enter(fw && (!fw.hidden || fw.dataset.parked) ? "FRIEND_MODE" : "ASSISTANT_MODE");
      });

      const autoMicToggle = document.getElementById("autoMicToggle");
      // ON by default: after every result Sara listens again, like a live
      // voice conversation. Stays off only if the user turned it off.
      let autoMic = localStorage.getItem("autoMic") !== "off";
      let startListening = () => false;  // replaced by the voice-input block below
      // Auto Mic as a clear ON/OFF switch with an explanation on hover.
      function paintAutoMic() {
        autoMicToggle.innerHTML =
          '<svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4"/></svg>' +
          '<span class="am-label">Auto Mic</span>' +
          '<span class="am-switch' + (autoMic ? " on" : "") + '"><i></i></span>' +
          '<span class="am-state">' + (autoMic ? "ON" : "OFF") + '</span>';
        autoMicToggle.classList.toggle("am-on", autoMic);
        autoMicToggle.setAttribute("role", "switch");
        autoMicToggle.setAttribute("aria-checked", String(autoMic));
        autoMicToggle.dataset.tip = autoMic
          ? "Auto Mic ON: Sara har jawab ke baad khud sunna shuru karti hai. Mic dabane ki zaroorat nahi, bas boliye. 'Stop' bolne par band. Click = OFF."
          : "Auto Mic OFF: Sara tabhi sunti hai jab aap mic button dabate hain. Click karke ON kijiye taaki bina dabaye baat kar sakein.";
        autoMicToggle.removeAttribute("title");
      }
      function setAutoMic(on, msg) {
        autoMic = on;
        localStorage.setItem("autoMic", on ? "on" : "off");
        paintAutoMic();
        if (msg) statusEl.textContent = msg;
      }
      // Called after each answer: listen again if Auto Mic is on.
      function resumeAutoMic() {
        // Not while a song plays: the mic would hear the lyrics as commands.
        if (!saraAudio.owns("assistant")) return;
        const tok = saraAudio.epoch;
        if (autoMic && !mediaPlayer.playing && !window.quranPlaying && !window.radioPlaying)
          setTimeout(() => { if (saraAudio.valid("assistant", tok)) startListening(); }, 400);
      }
      paintAutoMic();
      autoMicToggle.addEventListener("click", () => {
        setAutoMic(!autoMic, autoMic ? "AUTO MIC: off." : "AUTO MIC: on — speak any time.");
        if (autoMic) { stopSpeaking(); startListening(); }
      });

      // --- User profile (name + gender) -------------------------------------
      // Sara speaks in the OPPOSITE gender voice: male user -> female voice,
      // female user -> male voice.
      const PROFILE_KEY = "saraProfile";
      function loadProfile() {
        try { return JSON.parse(localStorage.getItem(PROFILE_KEY) || "null"); }
        catch (e) { return null; }
      }
      function saveProfile(p) { localStorage.setItem(PROFILE_KEY, JSON.stringify(p)); }
      let profile = loadProfile();

      function assistantGender() {
        // Opposite of the user. Default to female when unknown.
        return (profile && profile.gender === "female") ? "male" : "female";
      }

      // Name hints used to pick a clearly-gendered, good-quality system voice.
      const FEMALE_HINTS = ["female", "zira", "samantha", "susan", "linda", "heera",
        "kalpana", "swara", "neerja", "aria", "jenny", "google uk english female",
        "google us english", "woman", "girl", "eva", "hazel"];
      const MALE_HINTS = ["male", "david", "mark", "george", "ravi", "hemant",
        "prabhat", "madhur", "guy", "google uk english male", "man", "boy",
        "alex", "fred", "daniel"];

      function pickVoice(langPrefix, gender) {
        const all = (window.speechSynthesis && window.speechSynthesis.getVoices()) || [];
        const byLang = all.filter(v => (v.lang || "").toLowerCase().startsWith(langPrefix));
        const pool = byLang.length ? byLang : all;
        const hints = gender === "male" ? MALE_HINTS : FEMALE_HINTS;
        const anti = gender === "male" ? FEMALE_HINTS : MALE_HINTS;
        const named = v => (v.name || "").toLowerCase();
        // 1. A voice whose name matches the desired gender. Prefer "natural"/Google ones.
        const wanted = pool.filter(v => hints.some(h => named(v).includes(h)));
        if (wanted.length) {
          return wanted.find(v => /google|natural|online|premium/.test(named(v))) || wanted[0];
        }
        // 2. Otherwise avoid voices that clearly sound like the wrong gender.
        const neutral = pool.find(v => !anti.some(h => named(v).includes(h)));
        return neutral || pool[0] || null;
      }

      // Built-in browser voices (fallback when neural TTS is unavailable).
      // Resolves when the sentence has finished (so Auto Mic never hears Sara).
      function speakBrowser(text, tok) {
        return new Promise((resolve) => {
          if (!window.speechSynthesis) return resolve();
          if (tok !== undefined && !saraAudio.valid("assistant", tok)) return resolve();   // owner changed meanwhile
          try {
            window.speechSynthesis.cancel();
            const isHindi = /[ऀ-ॿ]/.test(text);
            const isArabic = /[؀-ۿ]/.test(text) && !isHindi;
            const gender = assistantGender();
            const u = new SpeechSynthesisUtterance(text);
            u.lang = isArabic ? "ar-SA" : isHindi ? "hi-IN" : "en-IN";
            const v = pickVoice(isArabic ? "ar" : isHindi ? "hi" : "en", gender);
            if (v) u.voice = v;
            // Tuning for a clearer, more natural read.
            u.rate = isArabic ? 0.9 : 1.25;   // Arabic calm; otherwise the 1.25x pace
            u.pitch = gender === "female" ? 1.15 : 0.85;
            u.volume = 1.0;
            u.onend = resolve;
            u.onerror = resolve;
            // Some browsers never fire onend; don't wait forever.
            setTimeout(resolve, Math.min(60000, 2000 + text.length * 120));
            window.speechSynthesis.speak(u);
          } catch (e) { resolve(); }
        });
      }

      // Neural TTS: fetch a high-quality MP3 from the server and play it.
      let currentAudio = null;
      const voiceAudios = new Set();       // every <audio> the assistant voice created (never radio / Quran)
      const ttsFetches = new Set();        // AbortControllers of /tts requests still in flight
      function stopSpeaking(force) {
        // speechSynthesis is shared with SARA Friend: only cancel it when it's ours.
        try { if (window.speechSynthesis && (force || saraAudio.owns("assistant"))) window.speechSynthesis.cancel(); } catch (e) {}
        if (force) {
          // Ownership moved away: also abort downloads still in flight and silence every voice element.
          ttsFetches.forEach((c) => { try { c.abort(); window.__ttsAborted = (window.__ttsAborted || 0) + 1; } catch (e) {} });
          ttsFetches.clear();
          voiceAudios.forEach((a) => { try { a.pause(); } catch (e) {} });
        }
        if (currentAudio) {
          try { currentAudio.pause(); } catch (e) {}
          try { URL.revokeObjectURL(currentAudio.src); } catch (e) {}
          currentAudio = null;
        }
      }
      // Safety net: whatever race produced it, assistant voice never plays while another owner has the speaker.
      // On the element itself: a new Audio() is not in the document, so its media events never reach document.
      function guardVoice(a) {
        a.addEventListener("play", () => { if (!saraAudio.owns("assistant")) { try { a.pause(); } catch (err) {} window.__voiceBlocked = (window.__voiceBlocked || 0) + 1; } });
        a.addEventListener("playing", () => { if (!saraAudio.owns("assistant")) { try { a.pause(); } catch (err) {} } });
      }
      async function speakNeural(text, lang, gender, tok) {
        const url = `/tts?text=${encodeURIComponent(text)}&lang=${lang}&gender=${gender}`;
        const ctl = new AbortController();
        ttsFetches.add(ctl);
        let blob;
        try {
          const r = await fetch(url, { signal: ctl.signal });
          if (!r.ok) throw new Error("tts " + r.status);
          blob = await r.blob();
        } finally { ttsFetches.delete(ctl); }
        if (!blob || blob.size === 0) throw new Error("empty audio");
        if (tok !== undefined && !saraAudio.valid("assistant", tok)) return;   // SARA Friend took over: stay quiet
        stopSpeaking();
        const audio = new Audio(URL.createObjectURL(blob));
        guardVoice(audio);
        voiceAudios.add(audio);
        currentAudio = audio;
        await aiVisual.attachAudio(audio);  // wave follows the real voice (may wait for the AudioContext)
        const finished = new Promise((resolve) => {
          audio.addEventListener("ended", resolve);
          audio.addEventListener("pause", resolve);  // stopSpeaking() pauses
          audio.addEventListener("error", resolve);
        });
        audio.onended = () => { if (currentAudio === audio) stopSpeaking(); };
        try {
          // The owner may have changed while the AudioContext was waking up: never start late.
          if (tok !== undefined && !saraAudio.valid("assistant", tok)) { try { URL.revokeObjectURL(audio.src); } catch (e) {} return; }
          await audio.play();
          if (tok !== undefined && !saraAudio.valid("assistant", tok)) { audio.pause(); return; }
          await finished;  // resolve only once Sara has finished talking
        } finally {
          voiceAudios.delete(audio);
        }
      }

      // Speak a reply. Returns a promise that resolves when speech is over.
      function speakOut(text) {
        if (!voiceOut || !text) return Promise.resolve();
        if (!saraAudio.owns("assistant")) return Promise.resolve();   // SARA Friend owns the speaker
        const tok = saraAudio.epoch;
        const isHindi = /[ऀ-ॿ]/.test(text);
        const isArabic = /[؀-ۿ]/.test(text) && !isHindi;   // e.g. Bismillah before a recitation
        const lang = isArabic ? "ar" : isHindi ? "hi" : "en";
        const gender = assistantGender();
        // Prefer neural TTS; fall back to the browser's built-in voices.
        aiVisual.setState("speaking");
        return speakNeural(text, lang, gender, tok)
          .catch(() => speakBrowser(text, tok))
          .finally(() => {
            aiVisual.detachAudio();
            if (aiVisual.state === "speaking") aiVisual.setState("idle");
          });
      }
      // Voice list loads async in some browsers — warm it up.
      if (window.speechSynthesis) {
        window.speechSynthesis.getVoices();
        window.speechSynthesis.onvoiceschanged = () => window.speechSynthesis.getVoices();
      }

      // --- Professional voice replies --------------------------------------
      // Tasks get a formal wrapper: a "please wait" line when the job is slow,
      // then a completion (or apology) line before the details. Chat and info
      // answers are spoken as-is.
      const DEVANAGARI = /[ऀ-ॿ]/;
      function honorific(hindi) {
        const female = profile && profile.gender === "female";
        return hindi ? (female ? "मैडम" : "सर") : (female ? "Ma'am" : "Sir");
      }
      function pleaseWaitLine(hindi) {
        const h = honorific(hindi);
        const will = assistantGender() === "female" ? "करूँगी" : "करूँगा";
        return hindi
          ? `जी ${h}, कृपया थोड़ा इंतज़ार करें। काम पूरा होते ही मैं आपको अपडेट ${will}।`
          : `Please wait a moment, ${h}. I will update you as soon as it is complete.`;
      }
      function taskDoneLine(ok, hindi) {
        const h = honorific(hindi);
        if (ok) return hindi ? `${h}, आपका काम पूरा हो गया है।` : `I have completed your task, ${h}.`;
        return hindi ? `माफ़ कीजिए ${h}, आपका काम पूरा नहीं हो पाया।` : `I'm sorry, ${h}. I could not complete your task.`;
      }
      function professionalReply(data) {
        if (data.kind !== "task") return data.message;
        const hindi = DEVANAGARI.test(data.message || "");
        const msg = (data.message || "").replace(/\\.\\.\\.$/, hindi ? "।" : ".");
        return taskDoneLine(data.ok, hindi) + " " + msg;
      }

      // Camera commands switch the dashboard's own camera (the browser asks
      // for permission the first time); everything else gets the professional
      // wrapper. Returns the line Sara should speak.
      async function replyFor(data, hindi) {
        if (data.kind === "camera_open") {
          const ok = stream ? true : await startWebcamInPage();
          return taskDoneLine(ok, hindi) + " " + (ok
            ? (hindi ? "कैमरा चालू है।" : "The camera is now on.")
            : (hindi ? "कृपया ब्राउज़र में कैमरे की अनुमति दें।" : "Please allow camera access in the browser."));
        }
        if (data.kind === "stop_all") {
          stopSpeaking();
          mediaPlayer.hideMenu();
          mediaPlayer.stop();
          if (window.quranBox) window.quranBox.stop();
          if (window.radioBox) window.radioBox.stop();
          return honorific(DEVANAGARI.test(data.message)) + ", " + data.message;
        }
        if (data.kind === "radio" && window.radioBox) {
          const r = data.data || {};
          if (r.action === "stop") window.radioBox.stop();
          else window.radioBox.open();                   // tune after Sara speaks (afterSpeech)
          return honorific(DEVANAGARI.test(data.message)) + ", " + data.message;
        }
        if (data.kind === "media_menu" && data.data && data.data.category === "quran" && window.quranBox) {
          window.quranBox.open();                        // Quran gets its own window
          const hindi = DEVANAGARI.test(data.message);
          return honorific(hindi) + ", " + (hindi ? "क़ुरआन की तिलावत खोल दी है। कोई सूरह चुनिए।" : "The Quran recitations are open. Please choose a surah.");
        }
        if (data.kind === "media_menu") {
          mediaPlayer.showMenu(data.data && data.data.songs, data.data && data.data.category);
          // Speak just the intro line; the numbered list is on screen.
          const hindi = DEVANAGARI.test(data.message);
          const first = data.message.split("\\n")[0].replace(/[:।]$/, hindi ? "।" : ".");
          return honorific(hindi) + ", " + first;
        }
        if (data.kind === "media_play" || data.kind === "media_stop") {
          mediaPlayer.hideMenu();
          if (data.kind === "media_stop") { mediaPlayer.stop(); if (window.quranBox) window.quranBox.stop(); }
          if (data.kind === "media_play" && window.quranBox && data.data && (data.data.surah || window.quranBox.has(data.data.video_id))) {
            window.quranBox.open();                      // show the window now; play after Sara speaks
          }
          // Match the reply's language (Hinglish commands get Hindi replies).
          return taskDoneLine(true, DEVANAGARI.test(data.message)) + " " + data.message;
        }
        if ((data.kind || "").startsWith("stage")) {
          const d = data.data || {};
          if (data.kind === "stage_close") stage.close();
          else if (data.kind === "stage_max" && !(await stage.setMax(true))) {
            return DEVANAGARI.test(data.message)
              ? "ब्राउज़र आवाज़ से फ़ुल स्क्रीन नहीं करने देता। कृपया ⛶ बटन दबाइए या F11 दबाइए।"
              : "The browser won't go full screen from a voice command. Please click the ⛶ button or press F11.";
          }
          else if (data.kind === "stage_restore") await stage.setMax(false);
          else if (d.type === "news") { stage.news(d); return data.message; }  // read the headlines
          return taskDoneLine(true, DEVANAGARI.test(data.message)) + " " + data.message;
        }
        if (data.kind && data.kind.indexOf("map_") === 0 && window.mapsBox) {
          window.mapsBox.handle(data);
          if (data.kind === "map_close" && typeof stage !== "undefined" && stage.close) stage.close();
          return honorific(DEVANAGARI.test(data.message)) + ", " + data.message;
        }
        if (data.kind === "skills_open") {
          if (window.skillsBox) window.skillsBox.open();
          return honorific(DEVANAGARI.test(data.message)) + ", " + data.message;
        }
        if (data.kind === "notebook_open") {
          if (notebook) notebook.show(data.data && data.data.name);
          return honorific(DEVANAGARI.test(data.message)) + ", " + data.message;
        }
        if (data.kind === "calc_open") {
          if (window.saraCalc) window.saraCalc.show(data.data && data.data.expr);
          return honorific(DEVANAGARI.test(data.message)) + ", " + data.message;
        }
        if (data.kind === "ac_open") {
          acScreen.open();
          return honorific(DEVANAGARI.test(data.message)) + ", " + data.message;
        }
        if (data.kind === "bt_open") {
          btScreen.open(false);  // the server already started the search
          return honorific(DEVANAGARI.test(data.message)) + ", " + data.message;
        }
        if (data.kind === "camera_close") {
          stopWebcamInPage();
          return taskDoneLine(true, hindi) + " " + (hindi ? "कैमरा बंद कर दिया है।" : "The camera is now off.");
        }
        return professionalReply(data);
      }

      // Things that should start only once Sara has finished speaking, so her
      // voice doesn't talk over the music/video.
      function afterSpeech(data) {
        if (data.kind === "radio" && window.radioBox && data.data && data.data.action === "play") {
          window.radioBox.tune(data.data.query);
        }
        if (data.kind === "media_play") {
          if (window.radioBox && window.radioBox.playing) window.radioBox.stop();
          // A surah plays in the Quran window, everything else in the media panel.
          if (window.quranBox && data.data && data.data.surah) window.quranBox.playSurah(data.data.surah);
          else if (window.quranBox && data.data && window.quranBox.has(data.data.video_id)) window.quranBox.playVideo(data.data.video_id);
          else mediaPlayer.play(data.data);
        }
      }

      async function runCustomCommand() {
        const text = cmdInput.value.trim();
        if (!text) return;
        const hindiCmd = DEVANAGARI.test(text) || isHindiUI();

        // Echo the typed command into the System Logs, then clear the input.
        logsEl.textContent += "> " + text + "\\n";
        logsEl.scrollTop = logsEl.scrollHeight;
        cmdInput.value = "";
        window.saraChatHook && window.saraChatHook("user", text);

        // Camera commands run in the browser's camera workspace (always visible).
        const camOp = window.saraCam && window.saraCam.intent(text);
        if (camOp) {
          statusEl.innerHTML = thinkingHTML("Camera");
          const said = await window.saraCam.command(camOp, text, { lang: hindiCmd ? "hi" : "auto" });
          statusEl.textContent = "RESULT: " + (said || "");
          if (said) { setAiResponse(said); speakOut(said).then(resumeAutoMic); } else resumeAutoMic();
          return;
        }

        // Picking from the open playlist menu ("2", "teesra") is handled here.
        if (await mediaPlayer.chooseFromText(text)) { resumeAutoMic(); return; }

        // "hindi mein baat karo" / "english mein baat karo"
        const switched = languageSwitch(text);
        if (switched) {
          statusEl.textContent = "RESULT: " + switched;
          setAiResponse(switched);
          speakOut(switched).then(resumeAutoMic);
          return;
        }

        statusEl.innerHTML = thinkingHTML("Executing");
        showThinking("Processing");  // animate the output panel for every command

        // Slow job? Tell the user to hold on instead of going silent.
        let waitSpeech = null;
        const waitTimer = setTimeout(() => { waitSpeech = speakOut(pleaseWaitLine(hindiCmd)); }, 1500);

        try {
          const resp = await fetch(`/run?text=${encodeURIComponent(text)}&in_page=true&reply_lang=${replyLangParam()}`, { method: "POST" });
          const data = await resp.json();
          clearTimeout(waitTimer);
          statusEl.textContent = `RESULT: ${data.message}`;
          setAiResponse(data.message);  // typewriter the result into the output panel
          cmdInput.focus();  // ready for the next command (already cleared above)
          if (waitSpeech) await waitSpeech;  // let the "please wait" line finish

          await speakOut(await replyFor(data, hindiCmd));  // wait until Sara finishes talking...
          afterSpeech(data);  // music/video after her voice
          resumeAutoMic();               // ...then listen for the next question
        } catch (e) {
          clearTimeout(waitTimer);
          if (procBar) procBar.classList.remove("active");
          aiBrain.classList.remove("type-caret");
          statusEl.textContent = "ERROR: Comm link failed.";
          aiBrain.textContent = "Error: Comm link lost.";
          window.saraChatHook && window.saraChatHook("error", "Connection problem. Please check your internet and try again.");
          resumeAutoMic();
        }
      }

      // --- Today_News panel: headlines in English / Hindi -------------------
      const newsPanel = (() => {
        const list = document.getElementById("newsList");
        const updatedEl = document.getElementById("newsUpdated");
        const refreshBtn = document.getElementById("newsRefresh");
        const tabs = [...document.querySelectorAll(".news-tabs button")];
        const NEWS_KEY = "saraNewsLang";
        let lang;
        try { lang = localStorage.getItem(NEWS_KEY); } catch (e) {}
        if (lang !== "en" && lang !== "hi") lang = isHindiUI() ? "hi" : "en";

        function render(items) {
          const hindi = lang === "hi";
          if (!items.length) {
            const li = document.createElement("li");
            li.className = "news-empty";
            li.textContent = hindi ? "अभी खबरें उपलब्ध नहीं हैं।" : "No headlines available right now.";
            list.replaceChildren(li);
            return;
          }
          list.replaceChildren(...items.map((n, i) => {
            const li = document.createElement("li");
            li.className = "news-item";
            const a = document.createElement("a");
            a.href = n.link;
            a.target = "_blank";
            a.rel = "noopener";
            a.style.animationDelay = (i * 45) + "ms";
            const t = document.createElement("div");
            t.className = "news-title";
            t.textContent = n.title;
            const meta = document.createElement("div");
            meta.className = "news-meta";
            const src = document.createElement("b");
            src.textContent = n.source || "";
            const when = timeAgo(n.published, hindi);
            meta.append(src, when ? " · " + when : "");
            a.append(t, meta);
            stage.openInReader(a, n, { items, lang, topic: "" });
            li.append(a);
            return li;
          }));
          list.scrollTop = 0;
        }

        async function load() {
          tabs.forEach(b => {
            const on = b.dataset.lang === lang;
            b.classList.toggle("active", on);
            b.setAttribute("aria-selected", on);
          });
          refreshBtn.classList.add("spin");
          try {
            const r = await fetch("/news/headlines?lang=" + lang);
            const d = await r.json();
            render(d.items || []);
            const t = new Date();
            updatedEl.textContent = (lang === "hi" ? "अपडेट: " : "UPDATED ") +
              String(t.getHours()).padStart(2, "0") + ":" + String(t.getMinutes()).padStart(2, "0") +
              (d.stale ? (lang === "hi" ? " (पुरानी)" : " (CACHED)") : "");
          } catch (e) {
            updatedEl.textContent = lang === "hi" ? "कनेक्शन नहीं" : "OFFLINE";
          } finally {
            refreshBtn.classList.remove("spin");
          }
        }

        tabs.forEach(b => b.addEventListener("click", () => {
          if (b.dataset.lang === lang) return;
          lang = b.dataset.lang;
          try { localStorage.setItem(NEWS_KEY, lang); } catch (e) {}
          load();
        }));
        refreshBtn.addEventListener("click", load);
        setInterval(load, 10 * 60 * 1000);

        // Ticker: step to the next headline every 5 s (paused on hover/focus),
        // wrapping back to the top at the end.
        let paused = false;
        list.addEventListener("mouseenter", () => { paused = true; });
        list.addEventListener("mouseleave", () => { paused = false; });
        list.addEventListener("focusin", () => { paused = true; });
        list.addEventListener("focusout", () => { paused = false; });
        const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        setInterval(() => {
          if (paused || reduceMotion || document.hidden) return;
          if (list.scrollHeight <= list.clientHeight + 2) return;  // everything fits
          const items = [...list.children];
          const next = items.find(li => li.offsetTop - list.offsetTop > list.scrollTop + 2);
          const atEnd = list.scrollTop + list.clientHeight >= list.scrollHeight - 2;
          list.scrollTo({ top: atEnd || !next ? 0 : next.offsetTop - list.offsetTop, behavior: "smooth" });
        }, 5000);
        load();
        return { load };
      })();

      // --- Bluetooth screen -------------------------------------------------
      // Polls /bluetooth/state once a second while open. Paired devices show
      // instantly; the nearby search takes ~30 s (Windows' inquiry time).
      const btScreen = (() => {
        const screen = document.getElementById("btScreen");
        const radioEl = document.getElementById("btRadio");
        const scanBtn = document.getElementById("btScan");
        const bar = document.getElementById("btBar");
        const statusEl = document.getElementById("btStatus");
        const promptEl = document.getElementById("btPrompt");
        const pairedEl = document.getElementById("btPaired");
        const nearbyEl = document.getElementById("btNearby");
        const countEl = document.getElementById("btNearbyCount");
        const ICONS = { audio: "🎧", phone: "📱", computer: "💻", input: "⌨️", wearable: "⌚", tv: "📺", other: "🔷" };
        let timer = null, last = "", busy = null, lastPairStage = null, lastFocus = null, lastAuto = [];

        async function call(path) {
          try { return await (await fetch(path, { method: "POST" })).json(); }
          catch (e) { return { ok: false }; }
        }
        function el(tag, cls, text) {
          const e = document.createElement(tag);
          if (cls) e.className = cls;
          if (text != null) e.textContent = text;
          return e;
        }
        function signal(rssi) {
          const s = el("span", "bt-sig");
          const n = rssi == null ? 0 : rssi > -60 ? 4 : rssi > -70 ? 3 : rssi > -80 ? 2 : 1;
          for (let i = 0; i < 4; i++) {
            const b = el("i", i < n ? "lit" : "");
            b.style.height = (3 + i * 2) + "px";
            s.append(b);
          }
          s.title = rssi == null ? "" : rssi + " dBm";
          return s;
        }
        function button(label, cls, handler) {
          const b = el("button", "bt-act" + (cls ? " " + cls : ""), label);
          b.type = "button";
          b.addEventListener("click", async () => {
            b.disabled = true;
            busy = b;
            await handler();
            busy = null;
            refresh(true);
          });
          return b;
        }

        function row(d) {
          const li = el("li", "bt-item" + (d.connected ? " connected" : ""));
          li.append(el("span", "bt-ico", ICONS[d.kind] || ICONS.other));
          const info = el("div", "bt-info");
          info.append(el("div", "bt-name", d.name));
          const sub = el("div", "bt-sub");
          if (d.connected) sub.append(el("span", "bt-chip on", "CONNECTED"));
          else if (d.paired) sub.append(el("span", "bt-chip paired", "PAIRED"));
          if (!d.paired) sub.append(signal(d.rssi));
          sub.append(el("span", "", d.mac.toUpperCase() + (d.le ? " · LE" : "")));
          info.append(sub);
          const actions = el("div", "bt-row-actions");
          if (d.paired) {
            if (d.audio) {
              actions.append(d.connected
                ? button("Disconnect", "", () => call("/bluetooth/connect?on=false&mac=" + encodeURIComponent(d.mac)))
                : button("Connect", "", async () => {
                    statusEl.textContent = "Connecting to " + d.name + "... make sure it's on and nearby.";
                    await call("/bluetooth/connect?on=true&mac=" + encodeURIComponent(d.mac));
                  }));
            }
            if (d.audio) {
              // ★ Auto-connect: reconnect whenever it's switched on nearby.
              const isAuto = (lastAuto || []).includes(d.mac);
              const star = button(isAuto ? "★ Auto" : "☆ Auto", isAuto ? "auto on" : "auto", async () => {
                const r = await call("/bluetooth/auto?on=" + !isAuto + "&mac=" + encodeURIComponent(d.mac) +
                                     "&name=" + encodeURIComponent(d.name));
                statusEl.textContent = r.ok
                  ? (isAuto ? "Auto-connect off for " : "Auto-connect on: Sara will connect ") + d.name +
                    (isAuto ? "." : " whenever it's switched on nearby.")
                  : "Couldn't save auto-connect.";
              });
              star.title = isAuto ? "Auto-connect is on (click to turn off)" : "Auto-connect when it comes in range";
              star.setAttribute("aria-pressed", String(isAuto));
              actions.prepend(star);
            }
            actions.append(button("Forget", "ghost", async () => {
              if (confirm("Forget " + d.name + "? You'll need to pair it again.")) {
                await call("/bluetooth/unpair?id=" + encodeURIComponent(d.id));
              }
            }));
          } else {
            actions.append(button("Pair", "", () => call("/bluetooth/pair?id=" + encodeURIComponent(d.id))));
          }
          li.append(info, actions);
          return li;
        }

        function list(target, items, empty) {
          if (!items.length) { target.replaceChildren(el("li", "bt-empty", empty)); return; }
          target.replaceChildren(...items.map(row));
        }

        function renderPrompt(p, st) {
          const name = ((st.nearby || []).concat(st.paired || []).find(d => d.id === p.id) || {}).name || "the device";
          if (!p.stage || p.stage === "done" || p.stage === "failed") {
            promptEl.hidden = true;
            if (p.stage && p.stage !== lastPairStage) {
              statusEl.textContent = p.stage === "done" ? "Paired with " + name + "." : "Pairing failed (" + (p.status || "error") + ").";
            }
            lastPairStage = p.stage;
            return;
          }
          if (p.stage === lastPairStage && p.stage === "pairing" && !promptEl.hidden) return;
          lastPairStage = p.stage;
          promptEl.hidden = false;
          promptEl.replaceChildren();
          if (p.stage === "pairing") {
            promptEl.append(el("span", "", "Pairing with " + name + "... accept on the device if it asks."));
          } else if (p.stage === "display_pin") {
            promptEl.append(el("span", "", "Type this PIN on " + name + " and press Enter:"), el("b", "bt-pin", p.pin));
          } else if (p.stage === "confirm_pin") {
            const acts = el("div", "bt-row-actions");
            acts.append(
              button("Yes, it matches", "", () => call("/bluetooth/pair/respond?answer=yes")),
              button("No", "ghost", () => call("/bluetooth/pair/respond?answer=no")));
            promptEl.append(el("span", "", "Does " + name + " show this PIN?"), el("b", "bt-pin", p.pin), acts);
          } else if (p.stage === "provide_pin") {
            const input = el("input");
            input.placeholder = "PIN (often 0000)";
            input.setAttribute("aria-label", "PIN");
            const acts = el("div", "bt-row-actions");
            acts.append(input, button("OK", "", () => call("/bluetooth/pair/respond?answer=" + encodeURIComponent(input.value))));
            promptEl.append(el("span", "", "Enter the PIN for " + name + ":"), acts);
            setTimeout(() => input.focus(), 50);
          }
        }

        function render(st) {
          if (!st.available) {
            statusEl.textContent = "Bluetooth support isn't installed on the server. Install the project's bluetooth extra and restart.";
            scanBtn.disabled = true;
            return;
          }
          radioEl.checked = !!st.radio;
          scanBtn.disabled = st.scanning || st.radio === false;
          scanBtn.textContent = st.scanning ? "Searching..." : "⟳ Search";
          bar.style.width = (st.scanning ? Math.round(st.progress * 100) : 0) + "%";
          if (st.radio === false) statusEl.textContent = "Bluetooth is off. Turn it on to see devices.";
          else if (st.scanning) statusEl.textContent = "Searching for nearby devices... (about 30 seconds)";
          else if (!lastPairStage || lastPairStage === "pairing") statusEl.textContent = "Tap Connect or Pair on a device. ☆ Auto = connect it automatically when it's switched on nearby.";
          if (busy) return;  // don't swap buttons out from under a click
          lastAuto = st.auto || [];
          list(pairedEl, st.paired || [], st.radio === false ? "—" : "No paired devices yet.");
          list(nearbyEl, st.nearby || [], st.scanning ? "Looking..." : "Nothing found. Put the device in pairing mode and tap Search.");
          countEl.textContent = st.nearby && st.nearby.length ? "(" + st.nearby.length + ")" : "";
          renderPrompt(st.pairing || {}, st);
        }

        async function refresh(force) {
          let st;
          try { st = await (await fetch("/bluetooth/state")).json(); } catch (e) { return; }
          if (st.mode === "cloud" && timer) { clearInterval(timer); timer = null; }   // desktop-only: nothing will change
          const key = JSON.stringify(st);
          if (!force && key === last) return;
          last = key;
          render(st);
        }

        function open(scan) {
          if (!screen.hidden) { if (scan) call("/bluetooth/scan"); return; }
          lastFocus = document.activeElement;
          screen.hidden = false;
          last = "";
          statusEl.textContent = "Loading devices...";
          if (scan) call("/bluetooth/scan");
          refresh(true);
          timer = setInterval(refresh, 1000);
          setTimeout(() => scanBtn.focus(), 50);
        }
        function close() {
          screen.hidden = true;
          clearInterval(timer);
          timer = null;
          if (lastFocus) lastFocus.focus();
        }

        scanBtn.addEventListener("click", async () => { await call("/bluetooth/scan"); refresh(true); });
        radioEl.addEventListener("change", async () => {
          statusEl.textContent = radioEl.checked ? "Turning Bluetooth on..." : "Turning Bluetooth off...";
          await call("/bluetooth/radio?on=" + radioEl.checked);
          refresh(true);
        });
        document.getElementById("btClose").addEventListener("click", close);
        screen.addEventListener("click", (e) => { if (e.target === screen) close(); });
        document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !screen.hidden) close(); });
        document.getElementById("btBtn").addEventListener("click", () => open(true));
        return { open, close };
      })();
      // --- AC screen: Blue Star Smart AC ("ac kholo", or the ❄ header button) ---
      const acScreen = (() => {
        const $ = (id) => document.getElementById(id);
        const screen = $("acScreen"), app = $("acCard"), setupEl = $("acSetup"), mainEl = $("acMain");
        const msgEl = $("acMsg"), pick = $("acPick"), live = $("acLive"), hero = $("acSecHero");
        const MIN = 16, MAX = 30;
        const MODES = [["cool", "❄️", "Cool", "Best for hot days"], ["dry", "💧", "Dry", "Reduces humidity"],
                       ["fan", "🌀", "Fan", "Air circulation"], ["auto", "✨", "Auto", "Smart comfort"]];
        const FANS = [["auto", "A", "Auto", "Adjusts itself"], ["low", "▂", "Low", "Quiet"], ["medium", "▄", "Medium", "Balanced"],
                      ["high", "▆", "High", "Strong airflow"], ["turbo", "█", "Turbo", "Maximum"]];
        const SWINGS = [["off", "▬", "Off", "Fixed"], ["auto", "≋", "Swing", "Up and down"], ["1", "1", "Level 1", "Top"],
                        ["2", "2", "Level 2", ""], ["3", "3", "Level 3", "Middle"], ["4", "4", "Level 4", ""], ["5", "5", "Level 5", "Down"]];
        const TIMERS = [[0, "⏻", "Off", "No timer"], [30, "⏱", "30 min", "Switch off"], [60, "⏱", "1 hour", "Switch off"],
                        [120, "⏱", "2 hours", "Switch off"], [240, "⏱", "4 hours", "Switch off"], [480, "⏱", "8 hours", "Switch off"]];
        const FEATS = [["turbo", "🚀", "Turbo", "Fastest cooling"], ["sleep", "🌙", "Sleep", "Night comfort"], ["display", "💡", "Display", "Panel light"],
                       ["buzzer", "🔔", "Beep", "Button sound"], ["hswing", "↔️", "H-Swing", "Side to side"], ["clean", "🧼", "Self clean", "Dry the coil"]];
        const ECOS = ["40", "60", "80", "100", "110"];
        const TABS = [["mode", "Mode"], ["fan", "Fan"], ["swing", "Swing"], ["timer", "Timer"], ["more", "More"]];
        let devs = [], curId = "", cur = null, timer = null, lastFocus = null, tab = "mode";
        let inflight = 0, tempTimer = null, pendingTemp = null, updatedAt = 0, timerSecs = null;
        let enDays = 1, hiDays = 1, repDays = 7, welcomed = false, tick = 0, setupKey = "";
        const hist = {}, reports = {};

        function el(tag, cls, text) {
          const e = document.createElement(tag);
          if (cls) e.className = cls;
          if (text != null) e.textContent = text;
          return e;
        }
        function say(text, err) { msgEl.textContent = text || ""; msgEl.classList.toggle("err", !!err); }
        async function post(path) {
          try { return await (await fetch(path, { method: "POST" })).json(); }
          catch (e) { return { ok: false, error: "Can't reach Sara's server." }; }
        }
        function fmtMin(m) { return m >= 60 ? Math.floor(m / 60) + " h " + (m % 60) + " min" : m + " min"; }
        function fmtLeft(s) { const m = Math.ceil(s / 60); return m >= 60 ? Math.floor(m / 60) + "h " + (m % 60) + "m" : m + " min"; }

        (() => {
          const g = $("acTicks");
          for (let t = MIN; t <= MAX; t++) {
            const a = (135 + (t - MIN) / (MAX - MIN) * 270) * Math.PI / 180;
            const r1 = t % 2 === 0 ? 80 : 83, r2 = 88;
            const line = document.createElementNS("http://www.w3.org/2000/svg", "line");
            line.setAttribute("x1", 120 + r1 * Math.cos(a)); line.setAttribute("y1", 120 + r1 * Math.sin(a));
            line.setAttribute("x2", 120 + r2 * Math.cos(a)); line.setAttribute("y2", 120 + r2 * Math.sin(a));
            line.setAttribute("class", "tick"); line.setAttribute("stroke-width", t % 2 === 0 ? 2 : 1);
            g.append(line);
          }
        })();

        // ---- commands ----
        async function send(path, patch, label) {
          if (!cur) return;
          cur = Object.assign({}, cur, patch);
          render();
          inflight++;
          say("Sending · " + label + "...");
          const r = await post(path + (path.includes("?") ? "&" : "?") + "id=" + encodeURIComponent(cur.id));
          inflight--;
          if (r.ok) { if (r.device) cur = r.device; say("✓ " + label); render(); }
          else { say(r.error || "The AC didn't accept that.", true); refresh(true); }
        }
        const doMode = (v) => send("/ac/mode?value=" + v, { mode: v, power: true }, "Mode: " + v);
        const doFan = (v) => send("/ac/fan?value=" + v, { fan: v }, "Fan: " + v);
        const doSwing = (v) => send("/ac/swing?value=" + v, { vswing: v }, "Swing: " + (v === "off" ? "off" : v));
        const doEco = (v) => send("/ac/eco?value=" + v, { eco: v }, v === "off" ? "Eco off" : "Eco " + v + "%");
        const doFeat = (name, label) => {
          const on = !(cur && cur[name]);
          send("/ac/feature?name=" + name + "&on=" + on, { [name]: on }, label + (on ? " on" : " off"));
        };
        async function doTimer(min) {
          const r = await post("/ac/timer?minutes=" + min);
          if (r.ok) { timerSecs = r.timer_secs; say(min ? "✓ AC will switch off in " + fmtMin(min) : "✓ Timer cleared"); render(); }
          else say("Couldn't set the timer.", true);
        }
        function changeTemp(step) {
          if (!cur) return;
          const base = pendingTemp != null ? pendingTemp : Math.round(cur.target || 24);
          pendingTemp = Math.max(MIN, Math.min(MAX, base + step));
          render();
          clearTimeout(tempTimer);
          tempTimer = setTimeout(() => {
            const t = pendingTemp;
            pendingTemp = null;
            send("/ac/temp?value=" + t, { target: t, power: true }, "Temperature " + t + "°C");
          }, 600);
        }
        const cycle = (list, now) => list[(Math.max(0, list.indexOf(now)) + 1) % list.length];

        // ---- control tabs / tiles ----
        function tile(icon, title, sub, pressed, onClick, disabled) {
          const b = el("button", "ac-tile");
          b.type = "button";
          b.append(el("span", "ic", icon), el("b", "", title));
          if (sub) b.append(el("small", "", sub));
          b.setAttribute("aria-pressed", String(!!pressed));
          b.disabled = !!disabled;
          b.addEventListener("click", onClick);
          return b;
        }
        function renderTabs() {
          const box = $("acTabs");
          if (box.childElementCount) {
            for (const b of box.children) b.setAttribute("aria-selected", String(b.dataset.tab === tab));
            return;
          }
          for (const [id, label] of TABS) {
            const b = el("button", "", label);
            b.type = "button"; b.dataset.tab = id; b.setAttribute("role", "tab");
            b.addEventListener("click", () => { tab = id; renderTabs(); renderTiles(); });
            box.append(b);
          }
          renderTabs();
        }
        function renderTiles() {
          const d = cur, box = $("acTiles"), off = !d.online;
          box.replaceChildren();
          box.className = "ac-tiles" + (tab === "more" || tab === "timer" ? " n3" : "");
          if (tab === "mode") for (const [v, i, t, s] of MODES) box.append(tile(i, t, s, d.power && d.mode === v, () => doMode(v), off));
          else if (tab === "fan") for (const [v, i, t, s] of FANS) box.append(tile(i, t, s, d.fan === v, () => doFan(v), off));
          else if (tab === "swing") for (const [v, i, t, s] of SWINGS) box.append(tile(i, t, s, d.vswing === v, () => doSwing(v), off));
          else if (tab === "timer") for (const [m, i, t, s] of TIMERS) box.append(tile(i, t, s, m === 0 ? !timerSecs : false, () => doTimer(m), false));
          else {
            for (const [n, i, t, s] of FEATS) box.append(tile(i, t, s, d[n], () => doFeat(n, t), off));
            for (const v of ECOS) box.append(tile("🌿", "Eco " + v + "%", "Convertible", d.eco === v, () => doEco(d.eco === v ? "off" : v), off));
          }
        }

        // ---- render ----
        function greeting() {
          const h = new Date().getHours();
          return h < 12 ? "Good Morning" : h < 17 ? "Good Afternoon" : "Good Evening";
        }
        function render() {
          if (!cur) return;
          const d = cur;
          const target = pendingTemp != null ? pendingTemp : Math.round(d.target || 24);
          app.classList.toggle("is-off", !d.power);
          hero.classList.toggle("on", !!(d.power && d.online));
          $("acTitle").textContent = greeting() + ",";
          $("acSub").textContent = !d.online ? d.name + " is offline. Check its power and Wi-Fi."
            : d.power ? d.name + " is keeping you comfortable." : d.name + " is on standby.";
          $("acTarget").textContent = target;
          $("acArc").setAttribute("stroke-dasharray", (75 * (target - MIN) / (MAX - MIN)).toFixed(2) + " 100");
          $("acOnText").textContent = !d.online ? "AC is OFFLINE" : d.power ? "AC is ON" : "AC is OFF";
          $("acModeText").textContent = d.power ? { cool: "Cooling Mode", dry: "Dry Mode", fan: "Fan Mode", auto: "Auto Mode" }[d.mode] || d.mode : "Standby";
          const room = d.room;
          $("acRoom").textContent = room != null ? room.toFixed(1) + "°C" : "--";
          const rn = $("acRoomNote");
          rn.textContent = room == null ? "--" : room <= 26 ? "Comfortable" : room <= 30 ? "Warm" : "Hot";
          rn.className = room != null && room > 26 ? "warn" : "";
          const gap = room != null ? room - target : null;
          $("acGap").textContent = gap == null || !d.power ? "--" : Math.abs(gap).toFixed(1) + "°";
          $("acGapNote").textContent = !d.power ? "AC is off" : gap == null ? "--" : gap > 0.5 ? "to reach target" : "Target reached";
          $("acMinus").disabled = !d.online || target <= MIN;
          $("acPlus").disabled = !d.online || target >= MAX;
          // quick bar
          $("qPowerV").textContent = d.power ? "On" : "Off";
          $("qModeV").textContent = d.mode;
          $("qFanV").textContent = d.fan;
          $("qSwingV").textContent = d.vswing === "off" ? "Off" : d.vswing === "auto" ? "Auto" : "Level " + d.vswing;
          $("qTimerV").textContent = timerSecs ? fmtLeft(timerSecs) : "Off";
          for (const b of $("acQuick").children) b.disabled = !d.online;
          // device info
          const rows = [["Brand", "Blue Star"], ["Name", d.name], ["Model", d.model || "--"], ["Serial No.", d.id || "--"],
                        ["MAC Address", d.mac || "--"], ["Firmware", d.version || "--"],
                        ["Wi-Fi", d.rssi == null ? "--" : (d.rssi > -60 ? "Strong" : d.rssi > -75 ? "Good" : "Weak") + " (" + d.rssi + " dBm)"],
                        ["Compressor", d.run_hours == null ? "--" : Number(d.run_hours).toLocaleString() + " h run"]];
          const dl = $("acDevList");
          dl.replaceChildren();
          for (const [k, v] of rows) { const r = el("div"); r.append(el("dt", "", k), el("dd", "", String(v))); r.lastChild.title = String(v); dl.append(r); }
          const bad = !d.online || !!d.error;
          $("acHealth").classList.toggle("bad", bad);
          $("acHealthT").textContent = !d.online ? "AC Offline" : d.error ? "Fault " + d.error : "Working Perfectly";
          $("acHealthS").textContent = !d.online ? "Check power / Wi-Fi" : d.error ? "Contact Blue Star service" : "No issues detected";
          $("acUpd").textContent = updatedAt ? "Updated " + new Date(updatedAt).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" }) : "";
          live.className = "ac-live " + (d.online ? "on" : "off");
          live.querySelector("b").textContent = d.online ? "Connected" : "Offline";
          renderTabs();
          renderTiles();
        }

        // ---- energy + history ----
        function makeRange(box, get, set) {
          for (const [days, label] of [[1, "Today"], [7, "7 Days"], [30, "30 Days"]]) {
            const b = el("button", "", label);
            b.type = "button";
            b.setAttribute("aria-pressed", String(get() === days));
            b.addEventListener("click", () => {
              set(days);
              for (const x of box.children) x.setAttribute("aria-pressed", String(x === b));
              paintHistory();
              loadHistory(days);
            });
            box.append(b);
          }
        }
        async function loadHistory(days) {
          try { hist[days] = await (await fetch("/ac/history?days=" + days)).json(); } catch (e) { return; }
          paintHistory();
        }
        function paintHistory() {
          const en = hist[enDays], hi = hist[hiDays];
          if (en) {
            $("acEnKwh").textContent = en.kwh.toFixed(1);
            $("acEnArc").setAttribute("stroke-dasharray", Math.min(100, en.on_minutes / (enDays * 1440) * 100).toFixed(1) + " 100");
            $("acEnCost").textContent = "₹ " + en.cost.toFixed(1);
            $("acEnAvg").textContent = en.avg_daily_kwh.toFixed(1) + " kWh";
            $("acEnEff").textContent = !en.on_minutes ? "--" : en.avg_target >= 24 ? "Good" : en.avg_target >= 22 ? "Fair" : "High use";
            const note = $("acEnNote");
            $("acEnArc").style.opacity = en.on_minutes ? 1 : 0;
            if (!en.since) note.textContent = "No usage recorded yet. Sara logs the AC every 5 minutes while she is running.";
            else if (!en.on_minutes) note.textContent = "Recording since " + new Date(en.since * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit" }) + ". The AC hasn't been ON in this period.";
            else note.textContent = "Estimate: run time × " + en.watts + " W × ₹" + en.rate + "/kWh. Set BLUESTAR_WATTS / BLUESTAR_RATE in .env to match your AC.";
          }
          if (hi) {
            $("acSumOn").textContent = hi.on_minutes >= 60 ? Math.floor(hi.on_minutes / 60) + "h " + (hi.on_minutes % 60) + "m" : hi.on_minutes + "m";
            $("acSumTemp").textContent = hi.avg_target != null ? hi.avg_target.toFixed(0) + "°C" : "--";
            $("acSumKwh").textContent = hi.kwh.toFixed(1) + " kWh";
            drawChart(hi);
          }
        }
        function svgEl(tag, attrs) {
          const e = document.createElementNS("http://www.w3.org/2000/svg", tag);
          for (const k in attrs) e.setAttribute(k, attrs[k]);
          return e;
        }
        function smoothPath(p, lo, hi) {
          let d = "M" + p[0][0].toFixed(1) + " " + p[0][1].toFixed(1);
          const cl = (v) => Math.max(lo, Math.min(hi, v));
          for (let i = 0; i < p.length - 1; i++) {
            const p0 = p[i - 1] || p[i], p1 = p[i], p2 = p[i + 1], p3 = p[i + 2] || p2;
            const c = [p1[0] + (p2[0] - p0[0]) / 6, cl(p1[1] + (p2[1] - p0[1]) / 6), p2[0] - (p3[0] - p1[0]) / 6, cl(p2[1] - (p3[1] - p1[1]) / 6), p2[0], p2[1]];
            d += " C" + c.map((v) => v.toFixed(1)).join(" ");
          }
          return d;
        }
        function drawChart(h) {
          const box = $("acChartBox");
          box.replaceChildren();
          const W = Math.max(260, Math.round(box.clientWidth) || 340), H = Math.max(150, Math.min(300, Math.round(W * 0.5)));
          const L = 46, R = 12, T = 12, B = 28;
          const day = h.days <= 1;
          const tEnd = day ? h.t0 + 86400 : h.t1;
          const pts = h.points.filter((p) => p[1] != null);
          let lo = 16, hi = 32;
          if (pts.length) {
            const vs = pts.map((p) => p[1]);
            lo = Math.floor((Math.min.apply(null, vs) - 0.01) / 4) * 4;
            hi = Math.ceil((Math.max.apply(null, vs) + 0.01) / 4) * 4;
            if (hi - lo < 8) hi = lo + 8;
          }
          const x = (t) => L + (t - h.t0) / Math.max(1, tEnd - h.t0) * (W - L - R);
          const y = (v) => T + (hi - v) / (hi - lo) * (H - T - B);
          const svg = svgEl("svg", { viewBox: "0 0 " + W + " " + H, class: "ac-chart hist", role: "img", "aria-label": "Room temperature history" });
          const defs = svgEl("defs", {});
          const grad = svgEl("linearGradient", { id: "acHistGrad", x1: 0, y1: 0, x2: 0, y2: 1 });
          grad.append(svgEl("stop", { offset: 0, style: "stop-color: var(--ac-accent); stop-opacity: .5" }),
                      svgEl("stop", { offset: 1, style: "stop-color: var(--ac-accent); stop-opacity: 0" }));
          defs.append(grad);
          svg.append(defs);
          for (let v = lo; v <= hi; v += 4) {
            svg.append(svgEl("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "grid" }));
            const tx = svgEl("text", { x: L - 6, y: y(v) + 4, "text-anchor": "end" });
            tx.textContent = v + "°C";
            svg.append(tx);
          }
          const ticks = day ? 6 : 4;
          for (let k = 0; k <= ticks; k++) {
            const t = h.t0 + (tEnd - h.t0) * k / ticks;
            let label;
            if (day) { const hr = (k * 4) % 24; label = (hr % 12 || 12) + (hr < 12 ? " AM" : " PM"); }
            else label = new Date(t * 1000).toLocaleDateString([], { month: "short", day: "numeric" });
            const tx = svgEl("text", { x: x(t), y: H - 7, "text-anchor": k === ticks ? "end" : "middle" });
            tx.textContent = label;
            svg.append(tx);
          }
          const gap = day ? 2700 : h.days <= 7 ? 10800 : 21600;
          const segs = [];
          for (const p of pts) {
            const last = segs[segs.length - 1];
            if (last && p[0] - last[last.length - 1][2] <= gap) last.push([x(p[0]), y(p[1]), p[0]]);
            else segs.push([[x(p[0]), y(p[1]), p[0]]]);
          }
          const base = H - B;
          for (const sg of segs) {
            if (sg.length < 2) continue;
            const line = smoothPath(sg, T, base);
            svg.append(svgEl("path", { d: line + " L" + sg[sg.length - 1][0].toFixed(1) + " " + base + " L" + sg[0][0].toFixed(1) + " " + base + " Z", fill: "url(#acHistGrad)" }));
            svg.append(svgEl("path", { d: line, class: "hline" }));
          }
          if (pts.length) {
            const lastSeg = segs[segs.length - 1], lp = lastSeg[lastSeg.length - 1];
            svg.append(svgEl("circle", { cx: lp[0], cy: lp[1], r: 3.2, class: "hdot" }));
          } else {
            const tx = svgEl("text", { x: (L + W - R) / 2, y: (T + H - B) / 2, class: "hnote" });
            tx.textContent = "No data yet. Sara records every 5 minutes.";
            svg.append(tx);
          }
          box.append(svg);
        }

        // ---- daily report ----
        async function loadReport(days) {
          try { reports[days] = await (await fetch("/ac/report?days=" + days)).json(); } catch (e) { return; }
          paintReport();
        }
        function makeReportRange() {
          const box = $("acRepRange");
          for (const [days, label] of [[7, "7 Days"], [14, "14 Days"], [30, "30 Days"]]) {
            const b = el("button", "", label);
            b.type = "button";
            b.setAttribute("aria-pressed", String(days === repDays));
            b.addEventListener("click", () => {
              repDays = days;
              for (const x of box.children) x.setAttribute("aria-pressed", String(x === b));
              paintReport();
              loadReport(days);
            });
            box.append(b);
          }
          $("acRepCsv").addEventListener("click", () => { window.location.href = "/ac/report.csv?days=" + repDays; });
        }
        function drawBars(r) {
          const box = $("acRepChart");
          box.replaceChildren();
          const n = r.days.length, W = 600, H = 240, L = 34, R = 8, T = 22, B = 32;
          const hrs = r.days.map((d) => d.on_minutes / 60);
          const top = Math.max(1, Math.ceil(Math.max.apply(null, hrs)));
          const step = top <= 4 ? 1 : Math.ceil(top / 4);
          const y = (v) => T + (top - v) / top * (H - T - B);
          const slot = (W - L - R) / n, bw = Math.max(4, slot * 0.62);
          const svg = svgEl("svg", { viewBox: "0 0 " + W + " " + H, class: "ac-chart rep", role: "img", "aria-label": "Hours the AC ran each day" });
          for (let v = 0; v <= top; v += step) {
            svg.append(svgEl("line", { x1: L, x2: W - R, y1: y(v), y2: y(v), class: "grid" }));
            const tx = svgEl("text", { x: L - 5, y: y(v) + 4, "text-anchor": "end" });
            tx.textContent = v + "h";
            svg.append(tx);
          }
          const every = Math.ceil(n / 8);
          r.days.forEach((d, i) => {
            const cx = L + (i + 0.5) * slot, h = hrs[i];
            const top0 = h > 0 ? Math.min(y(h), H - B - 2) : H - B;
            const bar = svgEl("rect", { x: cx - bw / 2, y: top0, width: bw, height: H - B - top0, rx: 4, class: "bar" + (i === n - 1 ? " today" : "") });
            const tip = svgEl("title", {});
            tip.textContent = d.label + ": " + fmtMin(d.on_minutes) + " · " + d.kwh + " kWh";
            bar.append(tip);
            svg.append(bar);
            if (h > 0 && n <= 14) {
              const v = svgEl("text", { x: cx, y: top0 - 5, class: "bval" });
              v.textContent = h.toFixed(1) + "h";
              svg.append(v);
            }
            if (i === n - 1 || (i % every === 0 && n - 1 - i >= Math.ceil(every / 2))) {
              const t = svgEl("text", { x: cx, y: H - 10, "text-anchor": "middle" });
              t.textContent = d.label.slice(0, 6);
              svg.append(t);
            }
          });
          box.append(svg);
        }
        function paintReport() {
          const r = reports[repDays];
          if (!r) return;
          $("acRepOn").textContent = fmtMin(r.total_minutes);
          $("acRepAvg").textContent = fmtMin(r.avg_minutes);
          $("acRepKwh").textContent = r.total_kwh.toFixed(1) + " kWh";
          $("acRepCost").textContent = "₹ " + r.total_cost.toFixed(1);
          const body = $("acRepBody");
          body.replaceChildren();
          for (const d of r.days.slice().reverse()) {
            const tr = el("tr", d === r.days[r.days.length - 1] ? "today" : "");
            const zero = d.on_minutes === 0;
            const cells = [d.label + (tr.className ? " (today)" : ""), zero ? "—" : fmtMin(d.on_minutes), zero ? "—" : d.kwh.toFixed(1) + " kWh",
                           zero ? "—" : "₹ " + d.cost.toFixed(1), d.avg_target != null ? d.avg_target.toFixed(0) + "°C" : "—",
                           d.min_room != null ? d.min_room.toFixed(0) + "–" + d.max_room.toFixed(0) + "°C" : "—"];
            cells.forEach((c, i) => tr.append(el("td", zero && i > 0 ? "zero" : "", c)));
            body.append(tr);
          }
          if (!r.total_minutes) {
            $("acRepChart").replaceChildren(el("div", "ac-empty", "No AC run-time recorded in this period yet. Sara logs the AC every 5 minutes while she is running and the AC is ON."));
          } else drawBars(r);
          $("acRepNote").textContent = !r.since ? "Nothing is recorded yet."
            : "Estimate: run time × " + r.watts + " W × ₹" + r.rate + "/kWh (set BLUESTAR_WATTS / BLUESTAR_RATE in .env). Days when Sara wasn't running are not recorded.";
        }

        // ---- schedule ----
        function renderRules(rules) {
          const ul = $("acRules");
          ul.replaceChildren();
          if (!rules.length) { ul.append(el("li", "ac-empty", "No schedules yet.")); return; }
          for (const r of rules) {
            const h = parseInt(r.start, 10);
            const li = el("li", "ac-rule");
            li.append(el("span", "ri", h >= 5 && h < 12 ? "☀️" : h >= 12 && h < 18 ? "🌇" : "🌙"));
            const info = el("div");
            info.append(el("b", "", r.name), el("small", "", r.start + " - " + r.end + "  |  " + r.temp + "°C · " + r.mode));
            const sw = el("label", "ac-sw");
            const cb = el("input");
            cb.type = "checkbox"; cb.checked = !!r.enabled; cb.setAttribute("aria-label", "Enable " + r.name);
            cb.addEventListener("change", async () => { renderRules((await post("/ac/schedule/toggle?id=" + r.id + "&on=" + cb.checked)).rules || rules); });
            sw.append(cb, el("span"));
            const del = el("button", "del", "✕");
            del.type = "button"; del.title = "Delete"; del.setAttribute("aria-label", "Delete " + r.name);
            del.addEventListener("click", async () => { renderRules((await post("/ac/schedule/delete?id=" + r.id)).rules || []); });
            li.append(info, sw, del);
            ul.append(li);
          }
        }
        async function loadRules() {
          try { renderRules((await (await fetch("/ac/schedule")).json()).rules || []); } catch (e) { /* offline */ }
        }

        // ---- assistant ----
        function bubble(text, cls) {
          const log = $("acLog");
          log.append(el("div", "ac-b" + (cls ? " " + cls : ""), text));
          log.scrollTop = log.scrollHeight;
        }
        function tips(d) {
          const out = [];
          if (!d.online) return ["The AC is offline. Check that it has power and is on Wi-Fi."];
          if (d.error) out.push("The AC reports fault code " + d.error + ". If it keeps showing, call Blue Star service with this code.");
          if (d.power && d.room != null && d.room - d.target > 0.5 && (d.mode === "cool" || d.mode === "auto"))
            out.push("Cooling from " + d.room.toFixed(1) + "° to " + Math.round(d.target) + "°.");
          if (d.power && d.target < 24) out.push("24°C is the BEE recommended setting; each degree higher saves about 6% power.");
          if (!d.power && d.room != null && d.room >= 28) out.push("It's " + d.room.toFixed(1) + "° inside. Say 'AC 24 pe chalao' to cool down.");
          return out;
        }
        // "sara ai", "back", "wapas jao", "ac screen band"... leave the AC screen for Sara AI.
        // (Plain "ac band karo" is not here: that still switches the AC off.)
        function wantsHome(text) {
          const t = " " + text.toLowerCase().replace(/[.!?,]/g, " ").split(" ").filter(Boolean).join(" ") + " ";
          const has = (...ws) => ws.some((w) => t.includes(" " + w + " "));
          if (has("sara", "sarah", "सारा") && !(has("ac", "एसी") && has("on", "off", "band", "chalu", "बंद", "चालू"))) return true;
          if (/[0-9]/.test(t)) return false;
          if (has("home", "back", "exit", "wapas", "vapas", "peeche", "होम", "वापस", "पीछे", "बाहर")) return true;
          return has("screen", "स्क्रीन") && has("band", "close", "hatao", "बंद");
        }
        async function ask(text) {
          text = text.trim();
          if (!text) return;
          bubble(text, "me");
          if (wantsHome(text)) { close(); return; }
          let r;
          try { r = await (await fetch("/ac/ask?text=" + encodeURIComponent(text), { method: "POST" })).json(); }
          catch (e) { r = { ok: false, message: "Can't reach Sara's server." }; }
          bubble(r.message || "Sorry, I didn't get that.", r.ok ? "" : "err");
          if (r.ok) refresh(true);
        }
        for (const q of ["Set temperature to 22°C", "Turn the AC off", "Show energy usage this week", "AC ka status batao"]) {
          const b = el("button", "", "✦ " + q);
          b.type = "button";
          b.addEventListener("click", () => ask(q));
          $("acChips").append(b);
        }
        const SRc = window.SpeechRecognition || window.webkitSpeechRecognition;
        const mic = $("acMic");
        if (!SRc) mic.hidden = true;
        else {
          let rec = null;
          mic.addEventListener("click", () => {
            if (rec) { rec.stop(); return; }
            rec = new SRc();
            const sel = document.getElementById("langSelect");
            rec.lang = (sel && sel.value) || "en-IN";
            rec.interimResults = false;
            mic.classList.add("rec");
            say("Listening...");
            rec.onresult = (e) => { say(""); ask(e.results[0][0].transcript); };
            rec.onerror = (e) => say(e.error === "not-allowed" ? "Allow the microphone to speak a command." : "Didn't catch that. Try again.", true);
            rec.onend = () => { rec = null; mic.classList.remove("rec"); };
            try { rec.start(); } catch (x) { rec = null; mic.classList.remove("rec"); }
          });
        }
        $("acAsk").addEventListener("submit", (e) => { e.preventDefault(); const i = $("acAskIn"); const v = i.value; i.value = ""; ask(v); });

        // ---- data ----
        function showSetup(st) {
          const key = (st.configured ? "1" : "0") + "|" + (st.error || "");
          if (key === setupKey && !setupEl.hidden && setupEl.querySelector("form")) return;
          setupKey = key;
          mainEl.hidden = true;
          setupEl.hidden = false;
          live.className = "ac-live off";
          live.querySelector("b").textContent = "Not linked";
          $("acTitle").textContent = greeting() + ",";
          $("acSub").textContent = "Link your Blue Star AC to start controlling it.";
          setupEl.replaceChildren();
          setupEl.append(el("h4", "", st.configured ? "Couldn't reach your AC" : "Link your Blue Star AC"));
          setupEl.append(el("p", "", st.configured ? (st.error || "No AC was found on this Blue Star account.")
            : "Log in with the same phone number (or email) and password you use in the Blue Star Smart app."));
          const form = el("form", "ac-login");
          const l1 = el("label", "", "Phone number or email");
          const user = el("input");
          user.id = "acUser"; user.type = "text"; user.autocomplete = "username"; user.maxLength = 80; user.required = true;
          user.placeholder = "9876543210 or name@email.com";
          l1.append(user);
          const l2 = el("label", "", "Password");
          const wrap = el("div", "ac-pw");
          const pass = el("input");
          pass.id = "acPass"; pass.type = "password"; pass.autocomplete = "current-password"; pass.maxLength = 100; pass.required = true;
          pass.placeholder = "Blue Star app password";
          const eye = el("button", "", "Show");
          eye.type = "button";
          eye.addEventListener("click", () => {
            const show = pass.type === "password";
            pass.type = show ? "text" : "password";
            eye.textContent = show ? "Hide" : "Show";
          });
          wrap.append(pass, eye);
          l2.append(wrap);
          const err = el("p", "err");
          err.setAttribute("role", "alert");
          const go = el("button", "go", "Connect AC");
          go.type = "submit";
          form.append(l1, l2, err, go);
          form.addEventListener("submit", async (e) => {
            e.preventDefault();
            go.disabled = true; go.textContent = "Connecting...";
            err.textContent = "";
            let r;
            try {
              r = await (await fetch("/ac/login", { method: "POST", headers: { "Content-Type": "application/json" },
                body: JSON.stringify({ user: user.value, password: pass.value }) })).json();
            } catch (x) { r = { ok: false, error: "Can't reach Sara's server." }; }
            if (r.ok) { welcomed = false; say("✓ AC linked"); await refresh(true); loadExtras(); }
            else { err.textContent = r.error || "Login failed."; go.disabled = false; go.textContent = "Connect AC"; }
          });
          setupEl.append(form);
          setupEl.append(el("p", "note", "Your login is saved in this project's .env file on this computer and is only sent to Blue Star's login server."));
          if (st.configured) {
            const retry = el("button", "", "⟳ Try again");
            retry.type = "button";
            retry.addEventListener("click", () => { say("Connecting..."); refresh(true); });
            setupEl.append(retry);
          }
          setTimeout(() => user.focus(), 50);
        }
        async function refresh(force) {
          if (inflight || (pendingTemp != null && !force)) return;
          let st;
          try { st = await (await fetch("/ac/state")).json(); }
          catch (e) { say("Can't reach Sara's server.", true); return; }
          if (inflight) return;
          if (!st.configured || !st.devices || !st.devices.length) { cur = null; showSetup(st); return; }
          setupEl.hidden = true;
          setupKey = "";
          mainEl.hidden = false;
          devs = st.devices;
          timerSecs = st.timer_secs || null;
          updatedAt = Date.now();
          pick.hidden = devs.length < 2;
          if (devs.length > 1 && pick.options.length !== devs.length) {
            pick.replaceChildren(...devs.map((d) => { const o = el("option", "", d.name); o.value = d.id; return o; }));
          }
          cur = devs.find((d) => d.id === curId) || devs[0];
          curId = cur.id;
          pick.value = curId;
          if (st.error) say(st.error, true);
          render();
          if (!welcomed) {
            welcomed = true;
            bubble("Hi! I'm your Blue Star AI assistant. Ask me to change the temperature, mode or fan, or about usage.");
            for (const t of tips(cur)) bubble(t);
          }
        }
        function loadExtras() { loadHistory(enDays); if (hiDays !== enDays) loadHistory(hiDays); loadRules(); loadReport(repDays); }

        // ---- open / close ----
        function open() {
          if (!screen.hidden) { refresh(true); return; }
          lastFocus = document.activeElement;
          screen.hidden = false;
          screen.scrollTop = 0;
          document.body.style.overflow = "hidden";
          $("acTitle").textContent = greeting() + ",";
          say("Connecting to Blue Star...");
          refresh(true).then(() => { if (!msgEl.classList.contains("err")) say(""); });
          loadExtras();
          tick = 0;
          timer = setInterval(() => { refresh(); if (++tick % 20 === 0) loadExtras(); }, 3000);
          setTimeout(() => $("acClose").focus(), 50);
        }
        function close() {
          screen.hidden = true;
          document.body.style.overflow = "";
          clearInterval(timer);
          timer = null;
          if (lastFocus) lastFocus.focus();
        }

        makeRange($("acEnRange"), () => enDays, (d) => { enDays = d; });
        $("acHiSel").addEventListener("change", (e) => { hiDays = +e.target.value; paintHistory(); loadHistory(hiDays); });
        makeReportRange();
        $("acMinus").addEventListener("click", () => changeTemp(-1));
        $("acPlus").addEventListener("click", () => changeTemp(1));
        $("qPower").addEventListener("click", () => { if (cur) { const on = !cur.power; send("/ac/power?on=" + on, { power: on }, on ? "Power on" : "Power off"); } });
        $("qMode").addEventListener("click", () => { if (cur) doMode(cycle(MODES.map((m) => m[0]), cur.mode)); });
        $("qFan").addEventListener("click", () => { if (cur) doFan(cycle(FANS.map((m) => m[0]), cur.fan)); });
        $("qSwing").addEventListener("click", () => { if (cur) doSwing(cur.vswing === "off" ? "auto" : "off"); });
        $("qTimer").addEventListener("click", () => { tab = "timer"; renderTabs(); if (cur) renderTiles(); if (mainEl.dataset.view !== "all") setView("ctl"); });
        function setView(v) {
          mainEl.dataset.view = v;
          for (const x of $("acNav").children) x.classList.toggle("on", x.dataset.view === v);
          screen.scrollTop = 0;
          paintHistory();
          paintReport();
        }
        for (const b of $("acNav").children) b.addEventListener("click", () => setView(b.dataset.view));
        $("acAskGo").addEventListener("click", () => { setView("ai"); $("acAskIn").focus(); });
        $("acAddBtn").addEventListener("click", () => { $("acForm").hidden = false; $("acAddBtn").hidden = true; $("fName").focus(); });
        $("fCancel").addEventListener("click", () => { $("acForm").hidden = true; $("acAddBtn").hidden = false; });
        $("acForm").addEventListener("submit", async (e) => {
          e.preventDefault();
          const q = "name=" + encodeURIComponent($("fName").value) + "&start=" + $("fStart").value + "&end=" + $("fEnd").value +
                    "&temp=" + $("fTemp").value + "&mode=" + $("fMode").value;
          const r = await post("/ac/schedule/add?" + q);
          if (r.ok) { renderRules(r.rules); $("acForm").hidden = true; $("acAddBtn").hidden = false; $("fName").value = ""; say("✓ Schedule saved"); }
          else say(r.error || "Couldn't save the schedule.", true);
        });
        pick.addEventListener("change", () => { curId = pick.value; cur = devs.find((d) => d.id === curId) || cur; render(); });
        $("acClose").addEventListener("click", close);
        $("acHome").addEventListener("click", close);
        document.addEventListener("keydown", (e) => {
          if (screen.hidden) return;
          if (e.key === "Escape") close();
          else if ((e.key === "ArrowUp" || e.key === "ArrowDown") && !/^(INPUT|SELECT|TEXTAREA)$/.test(e.target.tagName)) {
            e.preventDefault();
            changeTemp(e.key === "ArrowUp" ? 1 : -1);
          }
        });
        $("acBtn").addEventListener("click", open);
        return { open, close, refresh };
      })();
      async function startFlow() {
        if (pollTimer) return;                    // one events poller per page
        logsEl.textContent = "OS_INIT: Establishing secure connection...\\n";
        afterId = 0;
        pollTimer = saraPoller(pollLogs, 1000, { idleMs: 3000, idleAfter: 20 });
      }

      // --- Connectivity Check ---
      const connStatus = document.getElementById("connStatus");
      const connDot = document.getElementById("connDot");
      setInterval(async () => {
        if (document.hidden) return;
        try {
          const r = await fetch("/health");
          if (r.ok) {
            connStatus.style.color = "var(--neon-green)";
            connStatus.textContent = "ONLINE";
            connDot.style.backgroundColor = "var(--neon-green)";
            connDot.style.boxShadow = "0 0 8px var(--neon-green)";
          }
        } catch (e) {
          connStatus.style.color = "var(--alert-red)";
          connStatus.textContent = "OFFLINE";
          connDot.style.backgroundColor = "var(--alert-red)";
          connDot.style.boxShadow = "0 0 8px var(--alert-red)";
        }
      }, 5000);

      async function runAiTask() {
        const text = aiInput.value.trim();
        if (!text) return;
        window.saraChatHook && window.saraChatHook("user", text);
        showThinking("AI is thinking");
        let waitSpeech = null;
        const waitTimer = setTimeout(() => {
          waitSpeech = speakOut(pleaseWaitLine(DEVANAGARI.test(text) || isHindiUI()));
        }, 1500);
        try {
          const resp = await fetch(`/run?text=${encodeURIComponent(text)}&in_page=true&reply_lang=${replyLangParam()}`, { method: "POST" });
          const data = await resp.json();
          clearTimeout(waitTimer);
          setAiResponse(data.message);
          aiInput.value = "";
          aiInput.focus();  // ready for the next question
          if (waitSpeech) await waitSpeech;
          await speakOut(await replyFor(data, DEVANAGARI.test(text) || isHindiUI()));
          afterSpeech(data);
          resumeAutoMic();
        } catch (e) {
          clearTimeout(waitTimer);
          if (procBar) procBar.classList.remove("active");
          aiBrain.classList.remove("type-caret");
          aiBrain.textContent = "Error: AI link lost.";
          window.saraChatHook && window.saraChatHook("error", "Connection problem. Please check your internet and try again.");
        }
      }

      runBtn.addEventListener("click", runCustomCommand);
      cmdInput.addEventListener("keypress", (e) => { if (e.key === "Enter") runCustomCommand(); });
      aiBtn.addEventListener("click", runAiTask);
      aiInput.addEventListener("keypress", (e) => { if (e.key === "Enter") runAiTask(); });

      // --- Voice Search ---
      const langSelect = document.getElementById("langSelect");
      const voiceOverlay = document.getElementById("voiceOverlay");
      const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;

      function endVoiceUI(msg) {
        voiceBtn.classList.remove("pulse");
        headerPanel.classList.remove("blur");
        mainPanel.classList.remove("blur");
        voiceOverlay.classList.remove("active");
        if (msg) statusEl.textContent = msg;
      }

      if (Recognition) {
        const recognition = new Recognition();
        let micTimeout;
        let listening = false;
        let heardSomething = false;  // did this listening round produce text?
        let userStopped = false;     // Stop button / mic click ends the round
        let silentRounds = 0;        // Auto Mic pauses after 3 silent rounds

        // Saying one of these turns Auto Mic off instead of running a command.
        const STOP_PHRASES = [
          "stop", "stop listening", "stop mic", "mic off", "mic band karo",
          "mic band kar do", "bas", "bas karo", "bas kar do", "chup", "chup ho jao",
          "ruk jao", "sunna band karo", "goodbye", "bye", "बस", "बस करो",
          "माइक बंद करो", "रुक जाओ", "चुप",
        ];
        function isStopPhrase(text) {
          const t = text.toLowerCase().replace(/[.,!?।]/g, "").trim();
          return STOP_PHRASES.includes(t);
        }

        // Notebook dictation needs the browser's speech engine to itself:
        // pause Sara's listening while it runs (resumed afterwards).
        window.saraVoice = {
          // Abort even before "onstart" has fired: a round that is still starting must stop too.
          pause() { userStopped = true; clearTimeout(micTimeout); try { recognition.abort(); } catch (e) {} },
          resume() { resumeAutoMic(); },
        };
        startListening = () => {
          if (window.noteDictating) return false;
          if (!saraAudio.owns("assistant")) return false;   // SARA Friend owns the mic
          if (listening) return true;
          userStopped = false;
          heardSomething = false;
          recognition.lang = langSelect.value;
          try {
            recognition.start();
            return true;
          } catch (e) {
            endVoiceUI("ERROR: could not start mic — " + e.message);
            return false;
          }
        };

        recognition.onresult = (e) => {
          const said = e.results[0][0].transcript;
          heardSomething = true;
          silentRounds = 0;
          if (autoMic && isStopPhrase(said)) {
            setAutoMic(false, "AUTO MIC: off (you said stop).");
            speakOut(isHindiUI() ? "ठीक है, माइक बंद कर दिया।" : "Okay, auto mic is off.");
            return;
          }
          cmdInput.value = said;
          runCustomCommand();  // re-opens the mic after the answer (Auto Mic)
        };

        recognition.onstart = () => {
          listening = true;
          aiVisual.setState("listening");
          voiceBtn.classList.add("pulse");
          // In the continuous Auto Mic conversation the avatar shows
          // "LISTENING"; skip the full-screen overlay so the page never blurs.
          if (!autoMic) {
            headerPanel.classList.add("blur");
            mainPanel.classList.add("blur");
            const langOpt = langSelect.options[langSelect.selectedIndex];
            const voiceLang = document.getElementById("voiceLang");
            if (voiceLang) voiceLang.textContent = "Mic live · " + (langOpt ? langOpt.text : langSelect.value);
            voiceOverlay.classList.add("active");
          }
          statusEl.textContent = autoMic
            ? "LISTENING... (auto mic — say 'stop' to end)"
            : "LISTENING... (speak now)";
          micTimeout = setTimeout(() => { try { recognition.stop(); } catch (e) {} }, 8000);
        };

        recognition.onend = () => {
          listening = false;
          clearTimeout(micTimeout);
          if (aiVisual.state === "listening") aiVisual.setState("idle");
          const wasListening = statusEl.textContent.includes("LISTENING");
          endVoiceUI(wasListening ? "SYS_READY: Awaiting input..." : null);
          // Auto Mic: nothing was said this round -> try again, but pause after
          // three silent rounds so the mic is not left on forever.
          if (autoMic && !heardSomething && !userStopped) {
            silentRounds += 1;
            if (silentRounds >= 3) {
              silentRounds = 0;
              statusEl.textContent = "AUTO MIC paused (no speech). Click the mic to talk again.";
            } else {
              setTimeout(() => startListening(), 300);
            }
          }
        };

        recognition.onerror = (e) => {
          listening = false;
          clearTimeout(micTimeout);
          // An "aborted" event means the user stopped on purpose (Stop button or
          // mic toggle) — that's a normal stop, not an error.
          if (e.error === "aborted") {
            endVoiceUI("SYS_READY: Voice input stopped.");
            return;
          }
          // Silence is normal in Auto Mic mode; onend decides whether to retry.
          if (e.error === "no-speech" && autoMic) return;
          if (e.error !== "no-speech") userStopped = true;  // real error: don't loop
          const reasons = {
            "not-allowed": "MIC BLOCKED: allow microphone access (click the padlock icon in the address bar).",
            "service-not-allowed": "MIC BLOCKED: allow microphone access in the browser.",
            "no-speech": "NO SPEECH HEARD: click the mic, then speak.",
            "audio-capture": "NO MIC FOUND: check your microphone is connected.",
            "network": "NETWORK ERROR: browser speech needs an internet connection.",
          };
          endVoiceUI("ERROR: " + (reasons[e.error] || ("voice failed (" + e.error + ").")));
        };

        voiceBtn.addEventListener("click", () => {
          if (listening) {
            userStopped = true;
            try { recognition.stop(); } catch (e) {}
            return;
          }
          if (!saraAudio.owns("assistant")) {
            statusEl.textContent = isHindiUI() ? "SARA Friend abhi mic use kar rahi hai. Dashboard mic ke liye Friend band karein."
                                               : "SARA Friend is using the mic. Close Friend to talk to the dashboard assistant.";
            return;
          }
          stopSpeaking();  // interrupt Sara so she isn't heard by the mic
          silentRounds = 0;
          startListening();
        });

        // Dedicated Stop button on the listening overlay. Also turns Auto Mic
        // off, since the user clearly wants the mic closed.
        const voiceStopBtn = document.getElementById("voiceStopBtn");
        if (voiceStopBtn) {
          voiceStopBtn.addEventListener("click", () => {
            userStopped = true;
            try { recognition.abort(); } catch (e) {}
            endVoiceUI("SYS_READY: Voice input stopped.");
            if (autoMic) setAutoMic(false, "AUTO MIC: off.");
          });
          document.addEventListener("keydown", (e) => {
            if (e.key === "Escape" && voiceOverlay.classList.contains("active")) voiceStopBtn.click();
          });
        }

      } else {
        voiceBtn.title = "Voice not supported in this browser";
        voiceBtn.addEventListener("click", () => {
          statusEl.textContent = "VOICE UNSUPPORTED: use Chrome or Edge (not Firefox) for the mic button.";
        });
      }

      // The assistant gives up the mic and speaker while SARA Friend owns them,
      // and gets them back (same Voice / Auto Mic settings) when Friend closes.
      saraAudio.register("assistant", {
        suspend() {
          stopSpeaking(true);                           // current + queued speech
          if (window.saraVoice) window.saraVoice.pause();   // abort recognition, no Auto Mic retry
          endVoiceUI();
          if (aiVisual.state === "listening" || aiVisual.state === "speaking") aiVisual.setState("idle");
          if (saraAudio.mode !== "IDLE") statusEl.textContent = "SARA FRIEND ACTIVE: assistant voice paused.";
        },
        resume() {
          statusEl.textContent = autoMic ? "SYS_READY: assistant voice back. Auto Mic is on: tap the mic or speak after the next answer."
                                         : "SYS_READY: assistant voice back.";
        },
      });

      // --- Onboarding: ask name + gender, then greet --------------------------
      const onboardOverlay = document.getElementById("onboardOverlay");
      const onboardName = document.getElementById("onboardName");
      const onboardStart = document.getElementById("onboardStart");
      const onboardErr = document.getElementById("onboardErr");
      const genderMale = document.getElementById("genderMale");
      const genderFemale = document.getElementById("genderFemale");
      const brandTitle = document.getElementById("brandTitle");
      let pickedGender = null;

      function selectGender(g) {
        pickedGender = g;
        genderMale.classList.toggle("selected", g === "male");
        genderFemale.classList.toggle("selected", g === "female");
        genderMale.setAttribute("aria-checked", String(g === "male"));
        genderFemale.setAttribute("aria-checked", String(g === "female"));
        onboardErr.textContent = "";
        updateOnboardReady();
      }
      // Dim the Initialize button until both name and gender are filled in.
      function updateOnboardReady() {
        const ready = onboardName.value.trim() && pickedGender;
        onboardStart.classList.toggle("is-disabled", !ready);
      }
      genderMale.addEventListener("click", () => selectGender("male"));
      genderFemale.addEventListener("click", () => selectGender("female"));
      onboardName.addEventListener("input", () => { onboardErr.textContent = ""; updateOnboardReady(); });

      // Time-of-day greeting based on the local hour.
      function timeGreeting() {
        const h = new Date().getHours();
        if (h >= 5 && h < 12) return { en: "Good morning", hi: "सुप्रभात" };
        if (h >= 12 && h < 17) return { en: "Good afternoon", hi: "नमस्कार" };
        return { en: "Good evening", hi: "शुभ संध्या" }; // 17:00–04:59
      }

      // "Sara ki bhasha": Hindi (default) / English / Auto. Hindi or English
      // forces every reply into that language; Auto follows the command.
      const replyLangSel = document.getElementById("replyLangSelect");
      try { replyLangSel.value = localStorage.getItem("replyLang") || "hi"; } catch (e) { replyLangSel.value = "hi"; }
      replyLangSel.addEventListener("change", () => {
        try { localStorage.setItem("replyLang", replyLangSel.value); } catch (e) {}
      });
      function replyLangValue() {
        const el = document.getElementById("replyLangSelect");
        return (el && el.value) || "hi";
      }
      function replyLangParam() { const v = replyLangValue(); return v === "auto" ? "" : v; }
      function setReplyLang(v) {
        const el = document.getElementById("replyLangSelect");
        if (el) el.value = v;
        try { localStorage.setItem("replyLang", v); } catch (e) {}
      }
      function isHindiUI() {
        const v = replyLangValue();
        if (v === "hi") return true;
        if (v === "en") return false;
        const sel = document.getElementById("langSelect");
        return !!(sel && (sel.value || "").startsWith("hi"));
      }
      // "hindi mein baat karo" / "english mein baat karo": switch the reply language.
      const TO_HINDI = /(hindi|हिंदी|हिन्दी) *(me|mein|mai|में)? *(baat|bat|bolo|bol|jawab|reply|speak|talk|बात|बोलो)|speak (in )?hindi|talk (in )?hindi/i;
      const TO_ENGLISH = /(english|angrezi|इंग्लिश|अंग्रेज़ी) *(me|mein|mai|में)? *(baat|bat|bolo|bol|jawab|reply|speak|talk|बात|बोलो)|speak (in )?english|talk (in )?english/i;
      function languageSwitch(text) {
        if (TO_HINDI.test(text)) { setReplyLang("hi"); return "जी, अब मैं हिंदी में बात करूँगी।"; }
        if (TO_ENGLISH.test(text)) { setReplyLang("en"); return "Sure, I will speak in English now."; }
        return null;
      }

      // Visible welcome banner shown to every user on load.
      function showWelcome(name, greet) {
        const toast = document.getElementById("welcomeToast");
        if (!toast) return;
        toast.innerHTML = '<span class="wt-title"></span><span class="wt-sub">SARA_OS // session active</span>';
        // Use textContent for the name so user input can't inject markup.
        toast.querySelector(".wt-title").textContent = `👋 ${greet || "Welcome"}, ${name || "User"}!`;
        toast.classList.add("show");
        clearTimeout(toast._t);
        toast._t = setTimeout(() => toast.classList.remove("show"), 5000);
      }

      function greetUser() {
        const name = (profile && profile.name) ? profile.name : "";
        const g = timeGreeting();
        const hindi = isHindiUI();
        showWelcome(name, hindi ? g.hi : g.en);
        statusEl.textContent = `SYS_READY: ${g.en}, ${name || "user"}.`;
        const msg = hindi
          ? `${g.hi}${name ? " " + name : ""}! मैं सारा हूँ। मैं आपकी कैसे मदद कर सकती हूँ?`
          : `${g.en}${name ? ", " + name : ""}! I am Sara. How can I help you?`;
        // After the welcome, Auto Mic starts listening straight away.
        speakOut(msg).then(resumeAutoMic);
      }

      // Id of the current server run; a change means the server restarted.
      let serverRunId = null;
      async function fetchSession() {
        try {
          const r = await fetch("/session");
          const d = await r.json();
          serverRunId = d.run_id;
        } catch (e) { serverRunId = null; }
      }

      function finishOnboard() {
        const name = onboardName.value.trim();
        if (!name) { onboardErr.textContent = "Please enter your name."; onboardName.focus(); return; }
        if (!pickedGender) { onboardErr.textContent = "Please select Male or Female."; return; }
        profile = { name, gender: pickedGender, runId: serverRunId };
        saveProfile(profile);
        onboardOverlay.classList.remove("active");
        greetUser();  // show the welcome instantly
      }
      onboardStart.addEventListener("click", finishOnboard);
      onboardName.addEventListener("keypress", (e) => { if (e.key === "Enter") finishOnboard(); });

      function openOnboard() {
        onboardName.value = (profile && profile.name) || "";
        selectGender((profile && profile.gender) || null);
        onboardErr.textContent = "";
        onboardOverlay.classList.add("active");
        setTimeout(() => onboardName.focus(), 100);
      }
      // Click the SARA_OS title to change user / switch voice.
      if (brandTitle) brandTitle.addEventListener("click", openOnboard);

      async function maybeOnboard() {
        await fetchSession();
        // Re-ask the name on a new server run, or if no profile yet.
        const known = profile && profile.name && profile.gender
          && profile.runId === serverRunId;
        if (known) {
          greetUser();  // show the welcome instantly
        } else {
          openOnboard();
        }
      }

      // --- Hover explanations for the header icons -------------------------------
      (() => {
        const TIPS = {
          btBtn: "Bluetooth: paired devices, connect / disconnect, ☆ Auto-connect.",
          acBtn: "AC: Blue Star AC on/off, temperature, mode, fan, swing. Bol bhi sakte hain: 'AC 24 pe chalao'.",
          radioBtn: "FM Radio: Radio Mirchi, Vividh Bharati, Red FM aur bahut se live stations. Bol bhi sakte hain: 'radio mirchi chalao'.",
          quranBtn: "Quran: Sheikh Yasser Al-Dosari ki tilawat. Click karke surah chuniye.",
          phoneBtn: "Phone se input: phone se bolkar ya likhkar Sara ko command dijiye (QR / USB).",
          noteBtn: "Notebook: aaj ka kaam likhiye ya bolkar likhiye. Apne aap save + WhatsApp Send.",
          calcBtn: "Calculator: hisaab lagaiye. Bol bhi sakte hain: '12 plus 5 kitna hai'.",
          themeToggle: "Theme: dark / light mode badliye.",
        };
        for (const [id, tip] of Object.entries(TIPS)) {
          const b = document.getElementById(id);
          if (b) { b.dataset.tip = tip; b.removeAttribute("title"); }
        }
        const tipEl = document.createElement("div");
        tipEl.className = "hdr-tip";
        tipEl.setAttribute("role", "tooltip");
        document.body.append(tipEl);
        let showT = null;
        function show(btn) {
          tipEl.textContent = btn.dataset.tip;
          const r = btn.getBoundingClientRect();
          tipEl.classList.add("show");
          const w = tipEl.offsetWidth;
          const left = Math.max(8, Math.min(innerWidth - w - 8, r.left + r.width / 2 - w / 2));
          tipEl.style.left = left + "px";
          tipEl.style.top = (r.bottom + 10) + "px";
          tipEl.style.setProperty("--arrow", (r.left + r.width / 2 - left) + "px");
        }
        function hide() { clearTimeout(showT); tipEl.classList.remove("show"); }
        const bar = document.querySelector(".header-actions");
        if (bar) {
          bar.addEventListener("mouseover", (e) => {
            const btn = e.target.closest("[data-tip]");
            if (!btn) return;
            clearTimeout(showT);
            showT = setTimeout(() => show(btn), 250);
          });
          bar.addEventListener("mouseout", (e) => { if (!e.relatedTarget || !bar.contains(e.relatedTarget)) hide(); });
          bar.addEventListener("focusin", (e) => { const b = e.target.closest("[data-tip]"); if (b) show(b); });
          bar.addEventListener("focusout", hide);
          // Clicking updates the text (e.g. Auto Mic ON -> OFF) while still hovering.
          bar.addEventListener("click", (e) => { const b = e.target.closest("[data-tip]"); if (b) setTimeout(() => show(b), 30); });
        }
      })();

      // --- Floating tool windows: open / close / drag ---------------------------
      function toolWin(id, btnId, onOpen) {
        const win = document.getElementById(id), btn = document.getElementById(btnId);
        if (!win) return null;
        const open = () => { win.hidden = false; win.style.zIndex = String(++toolWin.z); if (onOpen) onOpen(); };
        const close = () => { win.hidden = true; };
        if (btn) btn.addEventListener("click", () => (win.hidden ? open() : close()));
        win.querySelector("[data-close]").addEventListener("click", close);
        win.addEventListener("pointerdown", () => { win.style.zIndex = String(++toolWin.z); });
        win.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); close(); } });
        // Drag by the title bar, kept on screen.
        const head = win.querySelector(".tw-head");
        head.addEventListener("pointerdown", (e) => {
          if (e.target.closest("button")) return;
          const r = win.getBoundingClientRect(), dx = e.clientX - r.left, dy = e.clientY - r.top;
          head.setPointerCapture(e.pointerId);
          const move = (ev) => {
            win.style.left = Math.max(0, Math.min(innerWidth - r.width, ev.clientX - dx)) + "px";
            win.style.top = Math.max(0, Math.min(innerHeight - 40, ev.clientY - dy)) + "px";
            win.style.right = "auto";
          };
          const up = () => { head.removeEventListener("pointermove", move); head.removeEventListener("pointerup", up); };
          head.addEventListener("pointermove", move);
          head.addEventListener("pointerup", up);
        });
        return { open, close, win };
      }
      toolWin.z = 1060;

      // --- Smart Maps & Navigation ------------------------------------------------
      // Google Maps (or vendored Leaflet + OSM), loaded on first open, + routes from the server's
      // routing provider + Google Maps links for navigation. The browser's
      // position is asked for only when needed, kept in memory only, and sent
      // to the server solely as part of a route request.
      const mapsBox = (() => {
        const win = document.getElementById("mapsWin");
        if (!win) return null;
        const $ = (id) => document.getElementById(id);
        const fromEl = $("mpFrom"), toEl = $("mpTo"), statusEl = $("mpStatus"), tripEl = $("mpTrip");
        const routesEl = $("mpRoutes"), noteEl = $("mpNote"), goBtn = $("mpGo");
        const gBtn = $("mpGoogle"), navBtn = $("mpNav");
        const MODE_TXT = { driving: "🚗 Driving", walking: "🚶 Walking", bicycling: "🚲 Cycling", transit: "🚆 Public transport" };
        const IS_MOBILE = /Android|iPhone|iPad|iPod/i.test(navigator.userAgent) ||
          (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
        let mode = "driving", cfg = null, leafletP = null, googleP = null, eng = null, engineP = null;
        let googleBlocked = false;   // Google failed once: stay on OpenStreetMap for this page
        let here = null;      // consented position [lat, lon]; memory only, cleared on close
        let last = null;      // last route result from /maps/route
        let selected = 0;

        // The cloud-mode notice is fixed above everything; keep it from covering
        // the map's buttons while the map is open.
        function cloudNote(show) { const n = document.getElementById("saraCloudNote"); if (n) n.style.display = show ? "" : "none"; }
        const tw = toolWin("mapsWin", "mapsBtn", () => { cloudNote(false); ensureMap(); setTimeout(autoLocate, 0); });
        const origOpen = tw.open, origClose = tw.close;
        tw.open = () => { cloudNote(false); origOpen(); setTimeout(autoLocate, 0); };
        tw.close = () => { exitFull(); origClose(); forgetHere(); cloudNote(true); };
        new MutationObserver(() => cloudNote(win.hidden)).observe(win, { attributes: true, attributeFilter: ["hidden"] });
        win.querySelector("[data-close]").addEventListener("click", () => { forgetHere(); exitFull(); });
        win.addEventListener("keydown", (e) => { if (e.key === "Escape") { forgetHere(); exitFull(); } });

        function setStatus(text, cls) { statusEl.textContent = text || ""; statusEl.className = "mp-status" + (cls ? " " + cls : ""); }
        function note(text, cls) { noteEl.hidden = !text; noteEl.textContent = text || ""; noteEl.className = "mp-note" + (cls ? " " + cls : ""); }
        function setMode(m) {
          mode = MODE_TXT[m] ? m : "driving";
          document.querySelectorAll("#mpModes [data-mode]").forEach(b => b.classList.toggle("on", b.dataset.mode === mode));
        }
        function setLinks(google, nav) {
          gBtn.dataset.url = google || ""; navBtn.dataset.url = nav || "";
          gBtn.disabled = !google; navBtn.disabled = !nav;
        }

        function loadLeaflet() {
          if (window.L) return Promise.resolve();
          if (leafletP) return leafletP;
          leafletP = new Promise((resolve, reject) => {
            const css = document.createElement("link");
            css.rel = "stylesheet"; css.href = "/static/leaflet/leaflet.css";
            document.head.append(css);
            const s = document.createElement("script");
            s.src = "/static/leaflet/leaflet.js";
            s.onload = () => resolve();
            s.onerror = () => { leafletP = null; reject(new Error("leaflet")); };
            document.head.append(s);
          });
          return leafletP;
        }

        // --- map engines: Google Maps JavaScript API when a key is configured,
        // otherwise (or if Google fails: bad key, referrer, billing) Leaflet +
        // OpenStreetMap. Both expose the same small interface.
        function loadGoogle(key) {
          if (window.google && window.google.maps && window.google.maps.importLibrary) return Promise.resolve();
          if (googleP) return googleP;
          googleP = new Promise((resolve, reject) => {
            const timer = setTimeout(() => reject(new Error("timeout")), 15000);
            window.__saraGmapsReady = () => { clearTimeout(timer); resolve(); };
            const s = document.createElement("script");
            s.async = true;
            s.src = "https://maps.googleapis.com/maps/api/js?" + new URLSearchParams({
              key, v: "weekly", loading: "async", callback: "__saraGmapsReady", language: "en", region: "IN",
            }).toString();
            s.onerror = () => { clearTimeout(timer); reject(new Error("load")); };
            document.head.append(s);
          });
          googleP.catch(() => { googleP = null; });
          return googleP;
        }
        // Google calls this when the key is invalid, not allowed for this site,
        // or billing / the Maps JavaScript API isn't enabled.
        window.gm_authFailure = () => googleFailed("auth");

        const GoogleEngine = {
          name: "google",
          async init(host) {
            await loadGoogle(cfg.google_maps_key);
            const { Map } = await google.maps.importLibrary("maps");
            await google.maps.importLibrary("marker");
            if (googleBlocked) throw new Error("auth");
            const g = google.maps;
            this.g = g; this.items = [];
            this.map = new Map(host, Object.assign({
              center: { lat: cfg.center[0], lng: cfg.center[1] }, zoom: cfg.zoom, mapTypeId: "roadmap",
              mapTypeControl: true,
              mapTypeControlOptions: { mapTypeIds: ["roadmap", "satellite", "terrain", "hybrid"], style: g.MapTypeControlStyle.DROPDOWN_MENU },
              zoomControl: true, fullscreenControl: false, streetViewControl: false, clickableIcons: false,
              gestureHandling: "greedy", keyboardShortcuts: true,
            }, cfg.google_map_id ? { mapId: cfg.google_map_id } : {}));
          },
          clear() { (this.items || []).forEach(i => i.setMap(null)); this.items = []; },
          marker(kind, p, label) {
            const color = { src: "#10b981", dst: "#ef4444", here: "#3b82f6" }[kind] || "#22d3ee";
            this.items.push(new this.g.Marker({
              position: { lat: p[0], lng: p[1] }, map: this.map, title: label,
              icon: { path: this.g.SymbolPath.CIRCLE, scale: 9, fillColor: color, fillOpacity: 1, strokeColor: "#ffffff", strokeWeight: 3 },
            }));
          },
          line(pts, st, onClick) {
            const opts = { path: pts.map(p => ({ lat: p[0], lng: p[1] })), map: this.map, strokeColor: st.color,
                           strokeOpacity: st.dashed ? 0 : st.opacity, strokeWeight: st.weight, clickable: !!onClick, zIndex: st.z || 1 };
            if (st.dashed) opts.icons = [{ icon: { path: "M 0,-1 0,1", strokeOpacity: st.opacity, strokeColor: st.color, scale: 3 }, offset: "0", repeat: "14px" }];
            const l = new this.g.Polyline(opts);
            if (onClick) l.addListener("click", onClick);
            this.items.push(l);
          },
          circle(p, r) {
            if (!this.g.Circle) return;
            this.items.push(new this.g.Circle({ center: { lat: p[0], lng: p[1] }, radius: r, map: this.map, clickable: false,
              strokeColor: "#3b82f6", strokeOpacity: 0.6, strokeWeight: 1, fillColor: "#3b82f6", fillOpacity: 0.12 }));
          },
          fit(pts) { const b = new this.g.LatLngBounds(); pts.forEach(p => b.extend({ lat: p[0], lng: p[1] })); this.map.fitBounds(b, 40); },
          view(p, z) { this.map.setCenter({ lat: p[0], lng: p[1] }); this.map.setZoom(z); },
          resize() {},          // Google maps follow their container's size
          destroy() { this.clear(); this.map = null; },
        };

        const LeafletEngine = {
          name: "osm",
          async init(host) {
            await loadLeaflet();
            this.map = L.map(host, { zoomControl: true, worldCopyJump: true, tap: true }).setView(cfg.center, cfg.zoom);
            L.tileLayer(cfg.tile_url, { maxZoom: cfg.max_zoom || 19, attribution: cfg.tile_attribution }).addTo(this.map);
            this.map.attributionControl.setPrefix('<a href="https://leafletjs.com" target="_blank" rel="noopener">Leaflet</a>');
            this.layers = L.layerGroup().addTo(this.map);
          },
          clear() { this.layers.clearLayers(); },
          marker(kind, p, label) {
            const icon = L.divIcon({ className: "", html: '<div class="mp-pin ' + kind + '"></div>', iconSize: [18, 18], iconAnchor: [9, 9] });
            L.marker(p, { icon, title: label, keyboard: false }).bindTooltip(label).addTo(this.layers);
          },
          line(pts, st, onClick) {
            const l = L.polyline(pts, { color: st.color, weight: st.weight, opacity: st.opacity, dashArray: st.dashed ? "8 8" : null }).addTo(this.layers);
            if (onClick) l.on("click", onClick);
          },
          circle(p, r) { L.circle(p, { radius: r, color: "#3b82f6", weight: 1, opacity: 0.6, fillOpacity: 0.12, interactive: false }).addTo(this.layers); },
          fit(pts) { this.map.fitBounds(L.latLngBounds(pts), { padding: [30, 30] }); },
          view(p, z) { this.map.setView(p, z); },
          resize() { if (this.map) this.map.invalidateSize(); },
          destroy() { if (this.map) this.map.remove(); this.map = null; },
        };

        async function loadConfig() {
          try { cfg = await (await fetch("/maps/config")).json(); } catch (e) { cfg = null; }
          if (!cfg || !cfg.tile_url) {
            cfg = { tile_url: "https://tile.openstreetmap.org/{z}/{x}/{y}.png", max_zoom: 19, center: [22.5, 79], zoom: 5, nearby: [],
                    tile_attribution: '&copy; <a href="https://www.openstreetmap.org/copyright" target="_blank" rel="noopener">OpenStreetMap</a> contributors' };
          }
          renderNearby();
        }

        async function startEngine(E) {
          const host = document.createElement("div");
          host.className = "mp-canvas";
          $("mpMap").replaceChildren(host);
          await E.init(host);
          eng = E;
          win.dataset.engine = E.name;
        }

        // Called only when the map window is opened: no map is loaded (and no
        // Google map load is billed) until the user actually needs it.
        async function ensureMap() {
          if (!cfg) await loadConfig();
          if (eng && eng.map) { setTimeout(() => eng && eng.resize(), 80); return eng; }
          if (engineP) return engineP;
          engineP = (async () => {
            if (cfg.google_maps_key && !googleBlocked) {
              try { await startEngine(GoogleEngine); return eng; } catch (e) { googleFailed(e && e.message, true); }
            }
            try { await startEngine(LeafletEngine); } catch (e) { setStatus("Map load nahi hua · Map failed to load", "err"); eng = null; }
            return eng;
          })();
          try { return await engineP; } finally { engineP = null; }
        }

        function googleFailed(reason, starting) {
          if (googleBlocked) return;
          googleBlocked = true;
          setStatus("Google Maps load nahi hua (key/billing) · showing OpenStreetMap", "warn");
          if (starting) return;                       // ensureMap falls back by itself
          if (eng === GoogleEngine) {
            try { eng.destroy(); } catch (e) {}
            eng = null;
            ensureMap().then(() => { if (last) { summarize(last); draw(last); } });
          }
        }

        function refit() {
          if (!eng || win.hidden) return;
          eng.resize();
          if (last && (last.source || last.target)) draw(last);
        }

        function renderNearby() {
          const box = $("mpNearby");
          box.textContent = "";
          const ICON = { hospital: "🏥", restaurant: "🍽️", petrol_pump: "⛽", atm: "🏧", bank: "🏦", hotel: "🏨",
                         railway_station: "🚉", airport: "✈️", pharmacy: "💊", parking: "🅿️", ev_charging: "🔌" };
          (cfg.nearby || []).forEach(n => {
            const b = document.createElement("button");
            b.type = "button"; b.className = "mp-chip";
            b.textContent = (ICON[n.category] || "📍") + " " + n.label;
            b.title = "Nearby " + n.label + " (Google Maps)";
            b.addEventListener("click", () => {
              tripEl.textContent = "Nearby " + n.label;
              note("Results open in Google Maps using your device's location.", "");
              setLinks(n.google_url, null);
              openExternal(n.google_url);
            });
            box.append(b);
          });
        }


        function fmtDist(m) {
          const km = m / 1000;
          if (km < 1) return Math.round(m) + " m";
          return (km < 100 ? km.toFixed(1) : Math.round(km).toLocaleString("en-IN")) + " km";
        }
        function fmtTime(s) {
          const min = Math.round(s / 60);
          if (min < 60) return min + " min";
          const h = Math.floor(min / 60), r = min % 60;
          return h + " h" + (r ? " " + r + " min" : "");
        }

        // Client-side copy of the server's URL builder, used only if the
        // server can't be reached (same official Maps URLs API format).
        function gmapsDir(origin, dest, m, navigate) {
          const p = new URLSearchParams({ api: "1" });
          if (origin) p.set("origin", origin);
          if (dest) p.set("destination", dest);
          p.set("travelmode", MODE_TXT[m] ? m : "driving");
          if (navigate && dest) p.set("dir_action", "navigate");
          return "https://www.google.com/maps/dir/?" + p.toString();
        }

        function safeMapsUrl(url) {
          return typeof url === "string" && url.indexOf("https://www.google.com/maps") === 0 && url.length < 2048;
        }

        // Phones: navigate so iOS/Android hand the link to the Google Maps app
        // when installed. Desktop: new tab. Returns false if a popup was blocked.
        function openExternal(url) {
          if (!safeMapsUrl(url)) return false;
          if (IS_MOBILE) { window.location.assign(url); return true; }
          const w = window.open(url, "_blank");
          if (w) { try { w.opener = null; } catch (e) {} return true; }
          return false;
        }

        // --- Current location ------------------------------------------------
        // One fix per request (no tracking), kept in memory only and dropped when
        // the map closes. Never replaced by an IP-based guess.
        const locBar = $("mpLocBar"), locText = $("mpLocText"), locBtn = $("mpLocate"), locRefresh = $("mpLocRefresh");
        let locP = null, hereAcc = null, hereLabel = "";
        const fmtPt = (p) => p[0].toFixed(5) + ", " + p[1].toFixed(5);
        const fmtAcc = (m) => (m >= 1000 ? "±" + (m / 1000).toFixed(m >= 10000 ? 0 : 1) + " km" : "±" + Math.round(m) + " m");
        const COORDS_RE = /^\\s*(-?\\d{1,3}(?:\\.\\d+)?)\\s*,\\s*(-?\\d{1,3}(?:\\.\\d+)?)\\s*$/;
        function parseCoords(v) {           // [lat, lon] | false (out of range) | null (not coordinates)
          const m = COORDS_RE.exec(v || "");
          if (!m) return null;
          const lat = +m[1], lon = +m[2];
          return Math.abs(lat) <= 90 && Math.abs(lon) <= 180 ? [lat, lon] : false;
        }
        function locState(kind, text) {
          locBar.hidden = !kind;
          locBar.className = "mp-locbar" + (kind ? " " + kind : "");
          locText.textContent = text || "";
          const busy = kind === "busy";
          locBtn.classList.toggle("busy", busy);
          locBtn.setAttribute("aria-busy", String(busy));
          locRefresh.hidden = !kind || busy;
          locRefresh.setAttribute("aria-label", kind === "ok" || kind === "warn" ? "Refresh current location" : "Try getting location again");
        }
        function locFound() {
          const approx = hereAcc && hereAcc > 1000;
          locState(approx ? "warn" : "ok", "📍 " + hereLabel + (hereAcc ? " · " + fmtAcc(hereAcc) : "") + (approx ? " (approximate)" : ""));
        }
        const LOC_ERR = {
          1: ["denied", "Location permission band hai · Location access is blocked. Allow it in the browser settings, or type a start place."],
          2: ["err", "Device ki location nahi mili · Your device couldn't find its location (GPS / Wi-Fi off?). Type a start place."],
          3: ["err", "Location mein der ho gayi · Getting your location timed out. Try again, or type a start place."],
        };
        async function placeName(p) {
          // Rounded to ~100 m before it leaves the browser (the server logs no query strings).
          try {
            const r = await fetch("/geo/reverse?lat=" + p[0].toFixed(3) + "&lon=" + p[1].toFixed(3));
            const j = r.ok ? await r.json() : null;
            return j && j.ok ? String(j.short || j.display || "").slice(0, 80) : "";
          } catch (e) { return ""; }
        }
        function setHere(el) { el.value = hereLabel; el.dataset.here = "1"; el.classList.add("is-here"); }
        function clearHere(el) { delete el.dataset.here; el.classList.remove("is-here"); }
        const fieldPoint = (el) => (el.dataset.here === "1" && here ? here : null);
        function forgetHere() {
          here = null; hereAcc = null; hereLabel = ""; locP = null;
          [fromEl, toEl].forEach(el => { if (el.dataset.here === "1") { el.value = ""; clearHere(el); } });
          locState(null); syncClear();
        }
        // "My location" goes into From only when the user hasn't typed a start place.
        function showHereInputs(force) {
          if (!here) return;
          [fromEl, toEl].forEach(el => { if (el.dataset.here === "1") el.value = hereLabel; });
          if (force || (!fromEl.value.trim() && toEl.dataset.here !== "1")) setHere(fromEl);
          syncClear();
        }
        function showHereOnMap(force) {
          if (!here || !eng || (last && !force)) return;     // a route is on screen: leave it
          eng.resize(); eng.clear();
          if (hereAcc && eng.circle) eng.circle(here, hereAcc);
          eng.marker("here", here, "You are here");
          eng.view(here, hereAcc > 3000 ? 11 : hereAcc > 400 ? 14 : 16);
        }
        function locate(opts) {
          opts = opts || {};
          if (locP && !opts.fresh) return locP;
          // Automatic fixes report in the location bar only, so they never overwrite a
          // newer status line (e.g. a validation message) when they finish late.
          const status = opts.auto ? () => {} : setStatus;
          const p0 = new Promise((resolve) => {
            const done = (p) => { if (locP === p0) locP = null; resolve(p); };
            if (!window.isSecureContext) {
              locState("err", "Location ke liye HTTPS chahiye · Location needs a secure (HTTPS) page. Type a start place.");
              status("Location needs HTTPS · start location likhiye", "warn"); return done(null);
            }
            if (!navigator.geolocation) {
              locState("err", "Yeh browser location nahi deta · This browser can't share location. Type a start place.");
              status("Location not supported · start location likhiye", "warn"); return done(null);
            }
            locState("busy", "Location mil rahi hai… · Getting your location");
            status("Location permission… · Allow location access");
            navigator.geolocation.getCurrentPosition(async (pos) => {
              const c = (pos && pos.coords) || {};
              const lat = Number(c.latitude), lon = Number(c.longitude);
              if (!isFinite(lat) || !isFinite(lon) || Math.abs(lat) > 90 || Math.abs(lon) > 180 || (lat === 0 && lon === 0)) {
                here = null;
                locState("err", "Galat location mili · The device reported an invalid position. Type a start place.");
                status("Invalid location · start location likhiye", "warn"); return done(null);
              }
              const p = [lat, lon];
              here = p; hereAcc = isFinite(c.accuracy) && c.accuracy > 0 ? Number(c.accuracy) : null; hereLabel = fmtPt(p);
              status("📍 Location mil gayi · Location found", "ok");
              showHereInputs(opts.force); locFound();
              done(p);                                      // routing can start; the name follows
              Promise.resolve(ensureMap()).then(() => showHereOnMap(opts.force));
              const name = await placeName(p);
              if (here !== p || !name) return;              // closed / refreshed meanwhile, or no name
              hereLabel = name; showHereInputs(false); locFound();
            }, (err) => {
              const e = LOC_ERR[err && err.code] || LOC_ERR[2];
              locState(e[0], e[1]);
              status(err && err.code === 1 ? "Location permission denied · start location type karein"
                : err && err.code === 3 ? "Location timed out · start location type karein"
                : "Location nahi mili · start location type karein", "warn");
              done(null);
            }, { enableHighAccuracy: true, timeout: 15000, maximumAge: opts.fresh ? 0 : 30000 });
          });
          locP = p0;
          return p0;
        }
        function autoLocate() {
          if (win.hidden) return;
          if (here) { showHereInputs(false); return; }
          if (locP) return;
          if (fromEl.value.trim() && fromEl.dataset.here !== "1") return;    // an explicit start place: don't ask
          locate({ auto: true });
        }
        function markBad(el, on) {
          const f = el.closest(".mp-field");
          if (f) f.classList.toggle("bad", !!on);
          if (on) el.setAttribute("aria-invalid", "true"); else el.removeAttribute("aria-invalid");
        }
        function syncClear() {
          document.querySelectorAll("#mpForm [data-clear]").forEach(b => { b.hidden = !$(b.dataset.clear).value; });
        }

        function draw(r) {
          if (!eng) return;
          eng.resize();                  // the window may have just opened or resized
          eng.clear();
          const pts = [];
          const routes = (r && r.routes) || [];
          routes.forEach((rt, i) => {
            if (i === selected || !rt.geometry || !rt.geometry.length) return;
            eng.line(rt.geometry, { color: "#94a3b8", weight: 5, opacity: 0.8, dashed: true, z: 1 },
                     () => { selected = i; summarize(last); draw(last); });
          });
          const main = routes[selected];
          if (main && main.geometry && main.geometry.length) {
            eng.line(main.geometry, { color: "#0891b2", weight: 9, opacity: 0.35, z: 2 });
            eng.line(main.geometry, { color: "#22d3ee", weight: 5, opacity: 0.95, z: 3 });
            main.geometry.forEach(p => pts.push(p));
          }
          if (r && r.source) { eng.marker("src", [r.source.lat, r.source.lon], r.source.label); pts.push([r.source.lat, r.source.lon]); }
          if (r && r.target) { eng.marker("dst", [r.target.lat, r.target.lon], r.target.label); pts.push([r.target.lat, r.target.lon]); }
          if (pts.length > 1) eng.fit(pts);
          else if (pts.length === 1) eng.view(pts[0], 12);
        }

        const STATUS_NOTE = {
          no_route: ["Is mode mein koi route nahi mila. Google Maps try karein. · No route found for this mode.", "warn"],
          provider_unavailable: ["Routing service abhi uplabdh nahi hai, isliye distance/time nahi dikha sakte. Google Maps se directions dekhein. · Routing service unavailable; use Google Maps.", "warn"],
          transit_external: ["Bus/train/metro ke routes aur timing Google Maps par milenge. · Public transport directions open in Google Maps.", ""],
          origin_unknown: ["Aapki location nahi mili, isliye map par route nahi bana. Start location likhiye, ya Google Maps aapki device location use karega.", "warn"],
          destination_not_found: ["Yeh destination map par nahi mila. Spelling check karein ya Google Maps mein dhoondhein. · Destination not found.", "err"],
          origin_not_found: ["Start location map par nahi mili. Spelling check karein. · Start location not found.", "err"],
        };

        function summarize(r) {
          routesEl.textContent = "";
          const usedHere = r && r.source && r.source.label === "Your location";
          const src = usedHere ? "📍 " + (hereLabel || "My location") : (r && r.source && r.source.label) || (fromEl.value.trim() || (here ? "My location" : "Current location"));
          const dst = (r && r.target && r.target.label) || toEl.value.trim();
          tripEl.textContent = src + " → " + dst;
          const small = document.createElement("small");
          small.textContent = MODE_TXT[(r && r.mode) || mode] || "";
          tripEl.append(small);
          const routes = (r && r.routes) || [];
          routes.forEach((rt, i) => {
            const b = document.createElement("button");
            b.type = "button"; b.className = "mp-route" + (i === selected ? " on" : "");
            const name = document.createElement("span");
            name.textContent = routes.length > 1 ? "Route " + (i + 1) : "Route";
            const val = document.createElement("b");
            val.textContent = fmtDist(rt.distance_m) + " · " + fmtTime(rt.duration_s);
            b.append(name, val);
            b.addEventListener("click", () => { selected = i; summarize(last); draw(last); });
            routesEl.append(b);
          });
          if (r && r.status === "ok") {
            note("Estimated distance and time from OpenStreetMap routing data (" + (r.provider || "routing") + "). No live traffic. " + (r.attribution || ""), "");
          } else if (r && STATUS_NOTE[r.status]) {
            note(STATUS_NOTE[r.status][0], STATUS_NOTE[r.status][1]);
          } else if (!r) {
            note("Server se route nahi mila. Google Maps use karein. · Could not reach the server.", "err");
          } else note("", "");
        }

        async function route(opts) {
          opts = opts || {};
          // Places given explicitly (typed, spoken, deep link) are never replaced by "my location".
          if (opts.source !== undefined) { fromEl.value = opts.source || ""; clearHere(fromEl); }
          if (opts.destination !== undefined) { toEl.value = opts.destination || ""; clearHere(toEl); }
          if (opts.mode) setMode(opts.mode);
          syncClear(); markBad(fromEl, false); markBad(toEl, false);
          tw.open();
          await ensureMap();
          const dPt = fieldPoint(toEl), oPt = fieldPoint(fromEl);
          const dest = dPt ? fmtPt(dPt) : toEl.value.trim();
          const origin = oPt ? "" : fromEl.value.trim();
          if (!dest) { setStatus("Destination likhiye · Enter a destination", "warn"); markBad(toEl, true); toEl.focus(); return null; }
          for (const [el, v] of [[toEl, dest], [fromEl, origin]]) {
            if (parseCoords(v) === false) {
              setStatus("Coordinates galat hain · Use latitude (−90…90), longitude (−180…180)", "warn");
              markBad(el, true); el.focus(); return null;
            }
            if (v && v.length < 2) { setStatus("Poora naam likhiye · Enter a longer place name", "warn"); markBad(el, true); el.focus(); return null; }
          }
          if (origin && origin.toLowerCase() === dest.toLowerCase()) {
            setStatus("Start aur destination ek hi hain · Start and destination are the same", "warn"); markBad(toEl, true); toEl.focus(); return null;
          }
          let point = oPt;
          if (!origin && !point) {
            point = here || await locate();
            if (point && !fromEl.value.trim()) setHere(fromEl);
            syncClear();
          }
          setStatus("Route dhoondh rahi hoon… · Finding route");
          goBtn.disabled = true; goBtn.classList.add("busy"); goBtn.setAttribute("aria-busy", "true"); selected = 0;
          let r = null;
          try {
            const res = await fetch("/maps/route", {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ origin, destination: dest, mode,
                                     origin_lat: point ? point[0] : null, origin_lon: point ? point[1] : null }),
            });
            const j = await res.json();
            r = j && j.status ? j : null;
            if (res.status === 429) { setStatus("Bahut zyada requests · Too many requests, wait a moment", "warn"); }
          } catch (e) { r = null; }
          goBtn.disabled = false; goBtn.classList.remove("busy"); goBtn.removeAttribute("aria-busy");
          last = r;
          const fbOrigin = origin || (point ? point[0].toFixed(5) + "," + point[1].toFixed(5) : "");
          setLinks((r && r.google_url) || gmapsDir(fbOrigin, dest, mode, false),
                   (r && r.navigate_url) || gmapsDir(fbOrigin, dest, mode, true));
          summarize(r); draw(r);   // panel first: it changes the map's height
          // Keep a Google failure visible: the map silently showing OSM would hide a key/billing problem.
          const gNote = googleBlocked && cfg && cfg.google_maps_key ? " · OSM (Google Maps failed)" : "";
          if (r && r.status === "ok") setStatus("✓ " + r.routes.length + " route" + (r.routes.length > 1 ? "s" : "") + gNote, gNote ? "warn" : "ok");
          else if (r && r.ok) setStatus("Google Maps available" + gNote, "");
          else setStatus("Route nahi mila · No route" + gNote, "warn");
          return r;
        }

        async function where() {
          tw.open();
          await ensureMap();
          const p = here || await locate();
          if (!p || !eng) return;
          last = null;
          showHereOnMap(true);
          tripEl.textContent = "📍 You are here" + (hereAcc ? " (" + fmtAcc(hereAcc) + ")" : "");
          routesEl.textContent = "";
          note("Your location is shown only in this browser and is not saved.", "");
          setLinks("https://www.google.com/maps/search/?" + new URLSearchParams({ api: "1", query: p[0].toFixed(5) + "," + p[1].toFixed(5) }).toString(), null);
        }

        function start(fromVoice) {
          const url = navBtn.dataset.url;
          if (!url) {
            tw.open();
            setStatus("Pehle destination batayein · Choose a destination first", "warn");
            toEl.focus();
            return;
          }
          if (!openExternal(url) || fromVoice) {
            navBtn.classList.remove("attn"); void navBtn.offsetWidth; navBtn.classList.add("attn");
            if (fromVoice && !IS_MOBILE) setStatus("Agar naya tab nahi khula to ▶ Start Navigation dabaiye", "warn");
          }
        }

        function enterFull() {
          win.classList.add("mp-full");
          if (win.requestFullscreen && !IS_MOBILE) win.requestFullscreen().catch(() => {});
          setTimeout(refit, 150);
        }
        function exitFull() {
          win.classList.remove("mp-full");
          if (document.fullscreenElement === win && document.exitFullscreen) document.exitFullscreen().catch(() => {});
          setTimeout(refit, 150);
        }
        $("mpFull").addEventListener("click", () => (win.classList.contains("mp-full") ? exitFull() : enterFull()));
        document.addEventListener("fullscreenchange", () => {
          if (!document.fullscreenElement) win.classList.remove("mp-full");
          setTimeout(refit, 150);
        });
        // Phones rotate: resize the map and keep the route in view.
        let refitTimer = null;
        const scheduleRefit = () => { clearTimeout(refitTimer); refitTimer = setTimeout(refit, 200); };
        window.addEventListener("resize", scheduleRefit);
        window.addEventListener("orientationchange", scheduleRefit);
        if (window.visualViewport) window.visualViewport.addEventListener("resize", scheduleRefit);

        $("mpForm").addEventListener("submit", (e) => { e.preventDefault(); route(); });
        // Current-location button and the refresh button: always a fresh fix.
        async function useMyLocation() {
          clearHere(fromEl); fromEl.value = ""; markBad(fromEl, false); syncClear();
          if (toEl.dataset.here === "1") { toEl.value = ""; clearHere(toEl); }
          const p = await locate({ fresh: true, force: true });
          if (!p) { fromEl.focus({ preventScroll: true }); return; }
          if (toEl.value.trim()) route(); else { last = null; showHereOnMap(true); }
        }
        locBtn.addEventListener("click", useMyLocation);
        locRefresh.addEventListener("click", useMyLocation);
        $("mpSwap").addEventListener("click", () => {
          if (!fromEl.value.trim() && here) setHere(fromEl);      // empty start = my location: carry it over
          const f = [fromEl.value, fromEl.dataset.here], t = [toEl.value, toEl.dataset.here];
          fromEl.value = t[0]; toEl.value = f[0];
          clearHere(fromEl); clearHere(toEl);
          if (t[1] === "1") { fromEl.dataset.here = "1"; fromEl.classList.add("is-here"); }
          if (f[1] === "1") { toEl.dataset.here = "1"; toEl.classList.add("is-here"); }
          markBad(fromEl, false); markBad(toEl, false); syncClear();
          const sw = $("mpSwap"); sw.classList.remove("spin"); void sw.offsetWidth; sw.classList.add("spin");
          if (toEl.value.trim() && (fromEl.value.trim() || here)) route(); else toEl.focus({ preventScroll: true });
        });
        document.querySelectorAll("#mpForm [data-clear]").forEach(b => b.addEventListener("click", () => {
          const el = $(b.dataset.clear);
          el.value = ""; clearHere(el); markBad(el, false); syncClear(); el.focus();
        }));
        [fromEl, toEl].forEach(el => el.addEventListener("input", () => { clearHere(el); markBad(el, false); syncClear(); }));
        fromEl.addEventListener("keydown", (e) => {
          if (e.key !== "Enter" || e.isComposing) return;
          e.preventDefault();
          if (toEl.value.trim()) route(); else toEl.focus();
        });
        // Voice input for the destination (the browser's speech engine; Sara's own
        // listening is paused meanwhile, as for notebook dictation).
        const micBtn = $("mpMic");
        const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
        let dict = null;
        const cleanSpoken = (t) => String(t || "").replace(/[.?!।]+$/u, "")
          .replace(/^(mujhe|muje|i want to go to|take me to|go to|navigate to)\\s+/i, "")
          .replace(/\\s+(jana hai|jaana hai|jana h|le chalo|chalna hai|jaana|jana)$/i, "").trim();
        micBtn.addEventListener("click", () => {
          if (!SR) { setStatus("Is browser mein voice input nahi hai · Voice input isn't supported here", "warn"); return; }
          if (dict) { try { dict.stop(); } catch (e) {} return; }
          if (window.saraVoice) window.saraVoice.pause();
          window.noteDictating = true;
          const ls = document.getElementById("langSelect");
          let said = "";
          dict = new SR();
          dict.lang = (ls && ls.value) || "en-IN"; dict.interimResults = false; dict.maxAlternatives = 1;
          micBtn.classList.add("on"); micBtn.setAttribute("aria-pressed", "true");
          setStatus("Boliye: kahan jana hai? · Say the destination");
          dict.onresult = (e) => { said = cleanSpoken(e.results[0][0].transcript); };
          dict.onerror = (e) => {
            if (e.error === "not-allowed" || e.error === "service-not-allowed") setStatus("Mic permission band hai · Microphone is blocked", "warn");
          };
          dict.onend = () => {
            dict = null; window.noteDictating = false;
            micBtn.classList.remove("on"); micBtn.setAttribute("aria-pressed", "false");
            if (window.saraVoice) window.saraVoice.resume();
            if (said) { toEl.value = said.slice(0, 120); clearHere(toEl); syncClear(); route(); }
            else setStatus("", "");
          };
          try { dict.start(); } catch (e) { dict.onend(); }
        });
        document.querySelectorAll("#mpModes [data-mode]").forEach(b => b.addEventListener("click", () => {
          setMode(b.dataset.mode);
          if (toEl.value.trim()) route();
        }));
        gBtn.addEventListener("click", () => openExternal(gBtn.dataset.url));
        navBtn.addEventListener("click", () => start(false));
        $("mpClose").addEventListener("click", () => tw.close());

        // Voice / typed command results from the server.
        function handle(data) {
          const d = data.data || {};
          if (data.kind === "map_route") {
            if (!d.destination) { tw.open(); ensureMap(); setMode(d.mode); toEl.value = ""; toEl.focus(); return; }
            route({ source: d.source || "", destination: d.destination, mode: d.mode });
          } else if (data.kind === "map_nearby") {
            tw.open(); ensureMap();
            tripEl.textContent = "Nearby " + (d.label || "");
            routesEl.textContent = "";
            note("Results open in Google Maps using your device's location.", "");
            setLinks(d.google_url, null);
            if (!openExternal(d.google_url)) { gBtn.classList.remove("attn"); void gBtn.offsetWidth; gBtn.classList.add("attn"); }
          } else if (data.kind === "map_where") {
            where();
          } else if (data.kind === "map_start") {
            start(true);
          } else if (data.kind === "map_open") {
            tw.open(); ensureMap();
            if (d.google && !openExternal(gBtn.dataset.url || "https://www.google.com/maps")) {
              gBtn.disabled = false; gBtn.dataset.url = gBtn.dataset.url || "https://www.google.com/maps";
              gBtn.classList.remove("attn"); void gBtn.offsetWidth; gBtn.classList.add("attn");
            }
          } else if (data.kind === "map_close") {
            tw.close();
          }
        }

        // Shareable deep link: /sara#maps?from=Noida&to=Patna&mode=driving
        function fromHash() {
          const h = location.hash || "";
          if (h.indexOf("#maps") !== 0) return;
          const q = new URLSearchParams(h.slice(h.indexOf("?") + 1));
          const to = (q.get("to") || "").slice(0, 120), from = (q.get("from") || "").slice(0, 120);
          if (to) route({ source: from, destination: to, mode: q.get("mode") || "driving" });
          else { tw.open(); ensureMap(); }
        }
        window.addEventListener("hashchange", fromHash);
        setTimeout(fromHash, 300);

        return { open: () => { tw.open(); ensureMap(); }, close: () => tw.close(), route, where, start, handle,
                 get isOpen() { return !win.hidden; } };
      })();
      window.mapsBox = mapsBox;
      // --- Phone / tablet navigation menu ------------------------------------
      // Existing controls are MOVED (not copied) into the menu so their event
      // handlers keep working; they go back to the header on wider screens.
      (() => {
        const nav = document.getElementById("mNav"), backdrop = document.getElementById("mNavBackdrop");
        const menuBtn = document.getElementById("mMenuBtn"), setBtn = document.getElementById("mSettingsBtn");
        if (!nav || !menuBtn || !setBtn) return;
        const mq = window.matchMedia("(max-width: 900px)");
        const groupOf = (id) => { const el = document.getElementById(id); return el ? el.closest(".control-group") : null; };
        const moves = [
          [document.querySelector("#headerPanel .header-actions"), "mSettingsSlot"],
          [groupOf("replyLangSelect"), "mPrefsSlot"],
          [groupOf("langSelect"), "mPrefsSlot"],
          [groupOf("cameraSelect"), "mPrefsSlot"],
        ].filter(m => m[0]).map(([el, slot]) => {
          const mark = document.createComment("menu-slot");
          el.parentNode.insertBefore(mark, el);
          return { el, mark, slot: document.getElementById(slot) };
        });
        // Phone app shell (see "Phone app shell" below): same controls, in its Settings sheet.
        const appMq = window.matchMedia("(max-width: 767px), (orientation: landscape) and (max-width: 1000px) and (max-height: 500px)");
        const appSlot = { mSettingsSlot: "mSetSlotActions", mPrefsSlot: "mSetSlotPrefs" };
        let mode = null, small = null;
        function place() {
          const next = appMq.matches && document.getElementById("mApp") ? "app" : mq.matches ? "menu" : "desk";
          if (next === mode) return;
          mode = next;
          small = next !== "desk";
          moves.forEach(m => {
            if (next === "app") document.getElementById(appSlot[m.slot.id]).append(m.el);
            else if (next === "menu") m.slot.append(m.el);
            else m.mark.parentNode.insertBefore(m.el, m.mark.nextSibling);
          });
          // Icon-only toolbar buttons get a text label inside the menu.
          document.querySelectorAll(".header-actions .btn").forEach(b => {
            if (b.id === "autoMicToggle" || b.id === "skillsBtn") return;
            // (A tooltip script moves some titles into data-tip: "Theme: dark / light ...")
            const label = (b.getAttribute("aria-label") || b.title || (b.dataset.tip || "").split(":")[0])
              .split("·")[0].split("(")[0].trim();
            if (small && label) b.dataset.mlabel = label; else delete b.dataset.mlabel;
          });
          if (mode !== "menu") close();
        }
        function open(toSettings) {
          nav.hidden = false; backdrop.hidden = false;
          document.documentElement.classList.add("m-nav-open");
          menuBtn.setAttribute("aria-expanded", "true");
          if (toSettings) document.getElementById("mNavSettings").scrollIntoView({ block: "start" });
          else nav.scrollTop = 0;
          const first = toSettings ? nav.querySelector("#mNavSettings button, #mNavSettings select") : nav.querySelector(".m-nav-list button");
          (first || nav).focus({ preventScroll: true });
        }
        function close() {
          if (nav.hidden) return;
          nav.hidden = true; backdrop.hidden = true;
          document.documentElement.classList.remove("m-nav-open");
          menuBtn.setAttribute("aria-expanded", "false");
        }
        menuBtn.addEventListener("click", () => (nav.hidden ? open(false) : close()));
        setBtn.addEventListener("click", () => open(true));
        backdrop.addEventListener("click", close);
        document.getElementById("mNavClose").addEventListener("click", () => { close(); menuBtn.focus(); });
        document.addEventListener("keydown", (e) => { if (e.key === "Escape" && !nav.hidden) { close(); menuBtn.focus(); } });

        const cmd = () => document.getElementById("cmdInput");
        const runCmd = (text) => {
          const inp = cmd();
          if (!inp) return;
          inp.value = text;
          if (typeof runCustomCommand === "function") runCustomCommand();
        };
        const tap = (id) => { const b = document.getElementById(id); if (b) b.click(); };
        const ACTIONS = {
          chat: () => { const inp = cmd(); if (!inp) return; inp.scrollIntoView({ block: "center", behavior: "smooth" }); setTimeout(() => inp.focus({ preventScroll: true }), 350); },
          maps: () => { if (window.mapsBox) window.mapsBox.open(); },
          weather: () => runCmd("aaj ka mausam kaisa hai"),
          news: () => { const n = document.querySelector(".news-group"); if (n) n.scrollIntoView({ block: "start", behavior: "smooth" }); },
          stocks: () => runCmd("nifty aur sensex ka bhav batao"),
          skills: () => tap("skillsBtn"), quran: () => tap("quranBtn"), radio: () => tap("radioBtn"),
          notes: () => tap("noteBtn"), calc: () => tap("calcBtn"),
        };
        nav.querySelectorAll("[data-nav]").forEach(b => b.addEventListener("click", () => {
          close();
          const act = ACTIONS[b.dataset.nav];
          if (act) act();
        }));
        [mq, appMq].forEach(q => { if (q.addEventListener) q.addEventListener("change", place); else q.addListener(place); });
        place();
        window.saraMenu = { open, close, get isOpen() { return !nav.hidden; } };
      })();

      // --- Phone app shell: Home / Chat / Maps / Apps ---------------------------
      // Active only while the phone media query matches. Commands still go
      // through runCustomCommand(); existing panels are MOVED (not copied) into
      // the shell so their handlers keep working, and go back on wider screens.
      (() => {
        const app = document.getElementById("mApp");
        if (!app) return;
        const MQ = window.matchMedia("(max-width: 767px), (orientation: landscape) and (max-width: 1000px) and (max-height: 500px)");
        const root = document.documentElement;
        const $ = (id) => document.getElementById(id);
        let active = false, screen = "home", lastTab = "home";

        // ---- Moves (restored to their original place when leaving the shell)
        const movable = [
          [$("mediaPlayer"), "mMediaDock"], [$("mediaMenu"), "mMediaDock"],
          [document.querySelector(".news-group"), "mNewsSlot"],
          [$("feedPanel"), "mCameraSlot"], [$("detectBox"), "mCameraSlot"],
          [document.querySelector(".log-panel"), "mLogsSlot"],
        ].filter(m => m[0]).map(([el, slot]) => {
          const mark = document.createComment("m-app-slot");
          el.parentNode.insertBefore(mark, el);
          return { el, mark, slot: $(slot) };
        });

        // ---- Screens & sheets
        const tabs = { home: $("mNavHome"), chat: $("mNavChat"), friend: $("mNavFriend"), maps: $("mNavMaps"), apps: $("mNavApps") };
        function markTab(name) {
          Object.entries(tabs).forEach(([k, b]) => { if (b) { if (k === name) b.setAttribute("aria-current", "page"); else b.removeAttribute("aria-current"); } });
        }
        function show(name) {
          if (name === "maps") { openMaps(); return; }
          if (name === "friend") { if (window.friendBox) { window.friendBox.open(); markTab("friend"); } return; }
          screen = name; lastTab = name;
          root.dataset.mscreen = name;
          markTab(name);
          $("mChatClear").hidden = name !== "chat";
          if (name === "chat") requestAnimationFrame(() => scrollChat(true));
        }
        function openMaps() {
          if (!window.mapsBox) return;
          window.mapsBox.open();
          markTab("maps");
        }
        const mapsWin = $("mapsWin");
        if (mapsWin) new MutationObserver(() => { if (mapsWin.hidden) markTab(lastTab); else if (active) markTab("maps"); })
          .observe(mapsWin, { attributes: true, attributeFilter: ["hidden"] });
        const friendWinEl = $("friendWin");
        if (friendWinEl) new MutationObserver(() => { if (friendWinEl.hidden) markTab(lastTab); else if (active) markTab("friend"); })
          .observe(friendWinEl, { attributes: true, attributeFilter: ["hidden"] });

        let sheetReturn = null;
        function openSheet(id) {
          closeSheets();
          const s = $(id);
          if (!s) return;
          sheetReturn = document.activeElement;
          s.hidden = false;
          const back = s.querySelector("[data-msheet-close]");
          if (back) back.focus({ preventScroll: true });
          if (id === "mSheetCamera") window.dispatchEvent(new Event("resize"));  // canvases re-measure
        }
        function closeSheets() {
          let closed = false;
          document.querySelectorAll(".m-sheet:not([hidden])").forEach(s => { s.hidden = true; closed = true; });
          if (closed && sheetReturn && sheetReturn.focus) { try { sheetReturn.focus({ preventScroll: true }); } catch (e) {} }
          return closed;
        }
        document.querySelectorAll("[data-msheet-close]").forEach(b => b.addEventListener("click", closeSheets));
        document.addEventListener("keydown", (e) => { if (e.key === "Escape" && active) closeSheets(); });

        app.addEventListener("click", (e) => {
          const go = e.target.closest("[data-mgo]");
          if (go) { show(go.dataset.mgo); return; }
          const a = e.target.closest("[data-app]");
          if (a) runApp(a.dataset.app);
        });
        $("mBrand").addEventListener("click", () => show("home"));
        $("mTopSettings").addEventListener("click", () => openSheet("mSheetSettings"));
        $("mSetProfile").addEventListener("click", () => { closeSheets(); const b = $("brandTitle"); if (b) b.click(); });

        const tap = (id) => { const b = $(id); if (b) b.click(); };
        function runApp(name) {
          const acts = {
            weather: () => send("Aaj ka mausam kaisa hai?"),
            stocks: () => send("Nifty aur Sensex ka bhav batao"),
            news: () => openSheet("mSheetNews"),
            skills: () => tap("skillsBtn"), quran: () => tap("quranBtn"), radio: () => tap("radioBtn"),
            notes: () => tap("noteBtn"), calc: () => tap("calcBtn"),
            maps: () => openMaps(), camera: () => (window.saraCam ? window.saraCam.open() : openSheet("mSheetCamera")),
            friend: () => window.friendBox && window.friendBox.open(),
            logs: () => openSheet("mSheetLogs"), settings: () => openSheet("mSheetSettings"),
          };
          if (acts[name]) acts[name]();
        }

        // ---- Sending (same pipeline as the desktop Execute button)
        function send(text) {
          text = String(text || "").trim();
          const inp = $("cmdInput");
          if (!text || !inp || typeof runCustomCommand !== "function") return;
          if (screen !== "chat") show("chat");
          inp.value = text;
          runCustomCommand();
        }
        $("mHomeForm").addEventListener("submit", (e) => { e.preventDefault(); const i = $("mCmd"); const t = i.value; i.value = ""; i.blur(); send(t); });
        const chatIn = $("mChatInput");
        function grow() { chatIn.style.height = "auto"; chatIn.style.height = Math.min(chatIn.scrollHeight, 128) + "px"; }
        chatIn.addEventListener("input", grow);
        chatIn.addEventListener("keydown", (e) => {
          if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("mChatForm").requestSubmit ? $("mChatForm").requestSubmit() : $("mChatForm").dispatchEvent(new Event("submit", { cancelable: true })); }
        });
        $("mChatForm").addEventListener("submit", (e) => { e.preventDefault(); const t = chatIn.value; chatIn.value = ""; grow(); send(t); });
        $("mMsgs").addEventListener("click", (e) => { const s = e.target.closest("[data-say]"); if (s) send(s.dataset.say); });
        const mic = () => tap("voiceBtn");
        ["mHomeMic", "mChatMic", "mOrb"].forEach(id => $(id).addEventListener("click", mic));

        // ---- Chat transcript (fed by hooks in runCustomCommand / setAiResponse)
        const msgsEl = $("mMsgs"), emptyEl = $("mChatEmpty");
        const KEY = "saraMChat";
        let log = [];
        try { log = JSON.parse(sessionStorage.getItem(KEY) || "[]").slice(-60); } catch (e) { log = []; }
        const save = () => { try { sessionStorage.setItem(KEY, JSON.stringify(log.slice(-60))); } catch (e) {} };
        const esc = (s) => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

        // Small, safe Markdown: text is escaped first, then a few patterns are formatted.
        function inline(s) {
          return s
            .replace(/`([^`\\n]+)`/g, "<code>$1</code>")
            .replace(/\\*\\*([^*\\n]+)\\*\\*/g, "<strong>$1</strong>")
            .replace(/(^|[\\s(])\\*([^*\\n]+)\\*(?=[\\s).,!?]|$)/g, "$1<em>$2</em>")
            .replace(/\\[([^\\]\\n]+)\\]\\((https?:\\/\\/[^\\s)]+)\\)/g, '<a href="$2" target="_blank" rel="noopener noreferrer">$1</a>')
            .replace(/(^|[\\s(])(https?:\\/\\/[^\\s<)]+)/g, '$1<a href="$2" target="_blank" rel="noopener noreferrer">$2</a>');
        }
        function md(src) {
          const parts = esc(src).split(/```[a-zA-Z0-9_-]*\\n?/);
          let html = "";
          parts.forEach((part, i) => {
            if (i % 2 === 1) { html += "<pre><code>" + part.replace(/\\n$/, "") + "</code></pre>"; return; }
            const lines = part.split("\\n");
            let list = null, para = [];
            const flushP = () => { if (para.length) { html += "<p>" + para.map(inline).join("<br>") + "</p>"; para = []; } };
            const flushL = () => { if (list) { html += "</" + list + ">"; list = null; } };
            lines.forEach(line => {
              const ul = line.match(/^\\s*[-*•]\\s+(.*)$/), ol = line.match(/^\\s*\\d+[.)]\\s+(.*)$/), h = line.match(/^\\s*#{1,4}\\s+(.*)$/);
              if (ul || ol) {
                flushP();
                const want = ul ? "ul" : "ol";
                if (list !== want) { flushL(); html += "<" + want + ">"; list = want; }
                html += "<li>" + inline((ul || ol)[1]) + "</li>";
              } else if (h) { flushP(); flushL(); html += "<h4>" + inline(h[1]) + "</h4>"; }
              else if (!line.trim()) { flushP(); flushL(); }
              else { flushL(); para.push(line); }
            });
            flushP(); flushL();
          });
          return html;
        }
        const fmtTime = (t) => { try { return new Date(t).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" }); } catch (e) { return ""; } };
        function bubble(m) {
          const wrap = document.createElement("div");
          wrap.className = "m-msg " + (m.role === "user" ? "user" : "sara") + (m.err ? " err" : "");
          const b = document.createElement("div");
          b.className = "m-bubble";
          if (m.role === "user") b.textContent = m.text; else b.innerHTML = md(m.text);
          const meta = document.createElement("div");
          meta.className = "m-meta";
          meta.textContent = (m.role === "user" ? "You" : "SARA") + " · " + fmtTime(m.t);
          wrap.append(b, meta);
          return wrap;
        }
        let typingEl = null;
        function setTyping(on) {
          if (on && !typingEl) {
            typingEl = document.createElement("div");
            typingEl.className = "m-msg sara typing";
            typingEl.innerHTML = '<div class="m-bubble" aria-label="SARA is thinking"><span class="m-typing"><i></i><i></i><i></i></span></div>';
            msgsEl.append(typingEl);
            scrollChat(true);
          } else if (!on && typingEl) { typingEl.remove(); typingEl = null; }
        }
        function nearBottom() { return msgsEl.scrollHeight - msgsEl.scrollTop - msgsEl.clientHeight < 120; }
        function scrollChat(force) { if (force || nearBottom()) msgsEl.scrollTop = msgsEl.scrollHeight; }
        function add(role, text, err) {
          text = String(text || "").trim();
          if (!text) return;
          const last = log[log.length - 1];
          if (role === "sara" && last && last.role === "sara" && last.text === text) return;  // re-delivered event
          const m = { role, text, t: Date.now(), err: !!err };
          log.push(m); if (log.length > 60) log.shift();
          save();
          emptyEl.hidden = true;
          const stick = nearBottom() || role === "user";
          setTyping(false);
          msgsEl.append(bubble(m));
          scrollChat(stick);
        }
        function renderAll() {
          msgsEl.querySelectorAll(".m-msg").forEach(n => n.remove());
          typingEl = null;
          emptyEl.hidden = log.length > 0;
          log.forEach(m => msgsEl.append(bubble(m)));
        }
        renderAll();
        window.saraMd = md;
        $("mChatClear").addEventListener("click", () => { log = []; save(); renderAll(); chatIn.focus({ preventScroll: true }); });

        window.saraChatHook = (kind, text) => {
          if (kind === "user") { add("user", text); if (active && screen !== "chat" && (!mapsWin || mapsWin.hidden)) show("chat"); }
          else if (kind === "thinking") setTyping(true);
          else if (kind === "reply") { if (!window.saraReplaying) add("sara", text); }
          else if (kind === "error") add("sara", text, true);
          else if (kind === "done") setTyping(false);
        };

        // ---- Mirrors: orb state, online status, greeting, voice errors
        const orb = $("mOrb"), orbState = $("mOrbState"), noSignal = $("noSignal");
        const STATE_TXT = { idle: "Ready", listening: "Listening…", thinking: "Thinking…", speaking: "Speaking…" };
        function syncState() {
          const st = (noSignal && noSignal.dataset.state) || "idle";
          orb.dataset.state = st; orbState.dataset.state = st;
          orbState.textContent = STATE_TXT[st] || "Ready";
          const on = st === "listening";
          $("mHomeMic").classList.toggle("on", on); $("mChatMic").classList.toggle("on", on);
          $("mHomeMic").setAttribute("aria-pressed", String(on)); $("mChatMic").setAttribute("aria-pressed", String(on));
        }
        if (noSignal) new MutationObserver(syncState).observe(noSignal, { attributes: true, attributeFilter: ["data-state"] });
        syncState();

        const connEl = $("connStatus");
        function syncConn() {
          const t = (connEl && connEl.textContent.trim()) || "ONLINE";
          $("mStatusText").textContent = t;
          $("mStatus").classList.toggle("off", t !== "ONLINE");
        }
        if (connEl) new MutationObserver(syncConn).observe(connEl, { childList: true, characterData: true, subtree: true });
        syncConn();

        function greet() {
          let name = "";
          try { name = (JSON.parse(localStorage.getItem("saraProfile") || "{}").name || "").trim(); } catch (e) {}
          const h = new Date().getHours();
          const part = h < 12 ? "Good morning" : h < 17 ? "Good afternoon" : "Good evening";
          const el = $("mHello");
          el.textContent = part + (name ? ", " : "");
          if (name) { const s = document.createElement("span"); s.textContent = name.slice(0, 24); el.append(s); }
        }
        greet();
        window.addEventListener("storage", greet);
        setInterval(greet, 10 * 60 * 1000);

        const toast = $("mToast");
        let toastTimer = null;
        const statusEl2 = $("status");
        if (statusEl2) new MutationObserver(() => {
          if (!active) return;
          const t = statusEl2.textContent.trim();
          if (!/^(ERROR|VOICE UNSUPPORTED|MIC BLOCKED|NO MIC|NO SPEECH|NETWORK)/.test(t)) return;
          toast.textContent = t.replace(/^ERROR:\\s*/, "");
          toast.hidden = false;
          clearTimeout(toastTimer);
          toastTimer = setTimeout(() => { toast.hidden = true; }, 5000);
        }).observe(statusEl2, { childList: true, characterData: true, subtree: true });

        // Web pages / images SARA opens appear in the camera stage: show it.
        const stage = $("stage");
        if (stage) new MutationObserver(() => { if (active && !stage.hidden) openSheet("mSheetCamera"); })
          .observe(stage, { attributes: true, attributeFilter: ["hidden"] });

        // ---- Maps extras: back + current location
        const back = $("mpBack");
        if (back) back.addEventListener("click", () => { if (window.mapsBox) window.mapsBox.close(); });
        const loc = $("mpLocFab");
        if (loc) loc.addEventListener("click", () => { if (window.mapsBox) window.mapsBox.where(); });

        // ---- Virtual keyboard & visual viewport
        // iOS keeps the layout viewport when the keyboard opens; size the shell
        // to the visible area instead. Skipped while the user is pinch-zoomed.
        const vv = window.visualViewport;
        let baseH = 0, baseW = 0;
        const typing = () => { const a = document.activeElement; return !!a && (a.tagName === "TEXTAREA" || (a.tagName === "INPUT" && !/^(checkbox|radio|range|button|submit)$/.test(a.type))); };
        function fit() {
          if (!active || !vv) return;
          // The keyboard changes only the height; a new width means rotation/resize.
          if (Math.abs(vv.width - baseW) > 40) { baseW = vv.width; baseH = 0; }
          if (Math.abs(vv.scale - 1) > 0.01 || vv.height < 120) { root.style.removeProperty("--m-vvh"); root.style.removeProperty("--m-vvt"); return; }
          baseH = Math.max(baseH, vv.height);
          root.style.setProperty("--m-vvh", Math.round(vv.height) + "px");
          root.style.setProperty("--m-vvt", Math.round(vv.offsetTop) + "px");
          const kb = typing() && vv.height < baseH - 120;
          if (kb !== root.classList.contains("m-kb")) { root.classList.toggle("m-kb", kb); if (kb) scrollChat(true); }
        }
        if (vv) { vv.addEventListener("resize", fit); vv.addEventListener("scroll", fit); }
        document.addEventListener("focusin", () => setTimeout(fit, 60));
        document.addEventListener("focusout", () => setTimeout(fit, 60));
        window.addEventListener("orientationchange", () => setTimeout(fit, 300));

        // ---- Enter / leave the shell
        function apply() {
          if (MQ.matches === active) return;
          active = MQ.matches;
          movable.forEach(m => {
            if (active) m.slot.append(m.el);
            else m.mark.parentNode.insertBefore(m.el, m.mark.nextSibling);
          });
          if (active) { show(screen); fit(); }
          else {
            closeSheets();
            delete root.dataset.mscreen;
            root.classList.remove("m-kb");
            root.style.removeProperty("--m-vvh"); root.style.removeProperty("--m-vvt");
          }
          window.dispatchEvent(new Event("resize"));
        }
        if (MQ.addEventListener) MQ.addEventListener("change", apply); else MQ.addListener(apply);
        apply();
        // Cloud mode: show the server notice as a static card in Settings.
        document.addEventListener("DOMContentLoaded", () => {
          const n = document.getElementById("saraCloudNote"), card = $("mCloudInfo");
          if (!n || !card) return;
          card.textContent = n.textContent.replace(/[×✕]/g, "").replace(/\\s+/g, " ").trim();
          card.hidden = false;
          if (active) n.remove();
        });
        // Skills examples on phones: close the Skills window and use the chat box.
        function useExample(ex) {
          const sk = $("skillsWin"), x = sk && sk.querySelector(".tw-x");
          if (sk && !sk.hidden && x) x.click();
          if (ex.run) { send(ex.text); return; }
          show("chat");
          chatIn.value = ex.text; grow();
          chatIn.focus();
          const m = ex.edit ? ex.text.match(/98X+|name@example[.]com|realme buds/) : null;
          if (m) chatIn.setSelectionRange(m.index, m.index + m[0].length);
          else chatIn.setSelectionRange(chatIn.value.length, chatIn.value.length);
        }
        window.saraApp = { show, openSheet, closeSheets, send, useExample, get active() { return active; }, get screen() { return screen; } };
      })();

      // --- SARA Smart Camera ----------------------------------------------------
      // Every camera command opens a VISIBLE workspace (phones: full screen;
      // desktop: a focused panel over the dashboard). The stream is the
      // dashboard's own (startWebcamInPage), so the feed panel keeps working.
      // Closing or minimizing stops every track unless the user chose
      // "Keep preview when minimized". Nothing is recorded or uploaded unless
      // the user agrees to send ONE photo for analysis.
      const saraCam = (() => {
        const ws = document.getElementById("camWs");
        if (!ws) return null;
        const $ = (id) => document.getElementById(id);
        const video = $("cwVideo"), loading = $("cwLoading"), errBox = $("cwError"), live = $("cwLive"), stateEl = $("cwState");
        const shot = $("cwShot"), shotBar = $("cwShotBar"), consent = $("cwConsent"), caption = $("cwCaption");
        const backdrop = $("camBackdrop"), pip = $("cwPip"), pipVideo = $("cwPipVideo"), devSel = $("cwDevice");
        const PHONE = window.matchMedia("(max-width: 767px), (orientation: landscape) and (max-width: 1000px) and (max-height: 500px)");
        let facing = "user", mirror = true, opening = null, returnFocus = null, lastShot = "", visionBusy = false;
        // Tool windows (Friend, Maps, Quran, …) open when the camera comes up are
        // parked (hidden, state kept) and put back when it goes away, so nothing
        // covers the live preview; the camera then takes the top of the same
        // window stack that toolWin() uses.
        let parked = [];
        function parkWindows() {
          document.querySelectorAll(".tool-win:not([hidden])").forEach(w => { w.dataset.parked = "camera"; w.hidden = true; parked.push(w); });
          const top = Math.max(toolWin.z + 1, 1076);
          backdrop.style.zIndex = String(top); ws.style.zIndex = String(top + 1); toolWin.z = top + 1;
          syncFriend();
        }
        function restoreWindows() {
          const list = parked; parked = [];
          list.forEach(w => { if (!w.dataset.parked) return; delete w.dataset.parked; w.hidden = false; w.style.zIndex = String(++toolWin.z); });
          syncFriend();
        }
        function syncFriend() {
          const fb = window.friendBox, on = !!(fb && fb.active);
          $("cwFriend").hidden = !on;
          $("cwMic").querySelector("span").textContent = on ? "SARA" : "Voice";
          $("cwMic").title = on ? "Talk to SARA Friend" : "Voice command";
          if (fb) fb.syncAudio();
        }
        const hiText = (t) => DEVANAGARI.test(t || "") || (!t && typeof isHindiUI === "function" && isHindiUI());
        const say = (hi, h, e) => (hi ? h : e);

        function setLive(on, text) {
          live.dataset.on = on ? "1" : "0";
          stateEl.textContent = text || (on ? "LIVE · Camera on" : "Camera off");
          ["cwShutter", "cwVision", "cwSwitch", "cwMirror"].forEach(id => { const b = $(id); if (b) b.disabled = !on; });
        }
        function attach() {
          const s = window.saraCamStream ? window.saraCamStream() : null;
          video.srcObject = s || null; pipVideo.srcObject = s || null;
          if (s) { video.play().catch(() => {}); if (!pip.hidden) pipVideo.play().catch(() => {}); }
          video.classList.toggle("mirror", mirror);
          $("cwMirror").setAttribute("aria-pressed", String(mirror));
        }
        const ERR = {
          NotAllowedError: ["Camera permission denied", "Allow camera access for this site (address-bar camera icon / browser settings), then try again."],
          SecurityError: ["Camera blocked", "The camera needs a secure (HTTPS) page and permission for this site."],
          NotFoundError: ["No camera found", "This device has no camera available, or it's disabled."],
          OverconstrainedError: ["That camera isn't available", "Try switching to another camera."],
          NotReadableError: ["Camera is busy", "Another app or tab is using the camera. Close it and try again."],
          AbortError: ["Camera stopped", "The camera couldn't start. Please try again."],
          unsupported: ["Camera not supported", "This browser can't open the camera here. Try Chrome, Safari or Edge over HTTPS."],
        };
        function showError(name) {
          const e = ERR[name] || ["Camera unavailable", "The camera couldn't start (" + (name || "unknown") + ")."];
          $("cwErrTitle").textContent = e[0]; $("cwErrText").textContent = e[1];
          errBox.hidden = false; loading.hidden = true;
          setLive(false, e[0]);
        }
        async function start(opts) {
          opts = opts || {};
          errBox.hidden = true; loading.hidden = false; shot.hidden = true; shotBar.hidden = true;
          setLive(false, "Starting camera…");
          if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) { showError("unsupported"); return false; }
          if (opts.facing) facing = opts.facing;
          const ok = await startWebcamInPage(opts.deviceId ? { deviceId: opts.deviceId } : { facingMode: facing });
          if (!ok) { showError(window.saraCamError || ""); return false; }
          loading.hidden = true;
          mirror = facing === "user";
          attach();
          setLive(true);
          listDevices();
          return true;
        }
        async function listDevices() {
          try {
            const cams = (await navigator.mediaDevices.enumerateDevices()).filter(d => d.kind === "videoinput");
            devSel.hidden = cams.length < 2;
            devSel.replaceChildren(...cams.map((d, i) => { const o = document.createElement("option"); o.value = d.deviceId; o.textContent = d.label || ("Camera " + (i + 1)); return o; }));
            const s = window.saraCamStream && window.saraCamStream();
            const cur = s && s.getVideoTracks()[0] && s.getVideoTracks()[0].getSettings().deviceId;
            if (cur && cams.some(d => d.deviceId === cur)) devSel.value = cur;  // unknown id: keep a visible choice
          } catch (e) {}
        }
        // Open the workspace (visible first, then the camera), closing menus/sheets on top.
        async function open(opts) {
          if (opening) return opening;
          opening = (async () => {
            if (ws.hidden) {
              returnFocus = document.activeElement;
              if (window.saraMenu && window.saraMenu.isOpen) window.saraMenu.close();
              ws.hidden = false; backdrop.hidden = PHONE.matches; pip.hidden = true;
              ws.classList.toggle("max", PHONE.matches || !!(opts && opts.max));
              document.documentElement.classList.add("cam-open");
              parkWindows();
              $("cwClose").focus({ preventScroll: true });
            }
            const s = window.saraCamStream && window.saraCamStream();
            const ok = (s && s.active && !(opts && (opts.facing || opts.deviceId))) ? (attach(), loading.hidden = true, errBox.hidden = true, setLive(true), true) : await start(opts);
            return ok;
          })();
          try { return await opening; } finally { opening = null; }
        }
        // Close: stop every track and put the UI back exactly as it was.
        function close(opts) {
          stopWebcamInPage();
          video.srcObject = null; pipVideo.srcObject = null;
          const wasOpen = !ws.hidden;
          ws.hidden = true; backdrop.hidden = true; pip.hidden = true; consent.hidden = true; caption.hidden = true;
          if (opts && opts.restore === false) {
            // Going home: Friend is closed for good and the assistant gets its voice back.
            parked.forEach(w => { if (w.id === "friendWin" && window.friendBox) window.friendBox.dismiss(); else delete w.dataset.parked; });
            parked = []; syncFriend();
          } else if (wasOpen || parked.length) restoreWindows();
          shot.hidden = true; shotBar.hidden = true; lastShot = "";
          document.documentElement.classList.remove("cam-open");
          exitFull();
          setLive(false);
          if (returnFocus && returnFocus.focus && document.contains(returnFocus)) { try { returnFocus.focus({ preventScroll: true }); } catch (e) {} }
          returnFocus = null;
        }
        function minimize() {
          if ($("cwKeep").checked && window.saraCamStream && window.saraCamStream()) {
            ws.hidden = true; backdrop.hidden = true; pip.hidden = false; attach();
            pip.style.zIndex = String(++toolWin.z + 50);   // the small preview stays above restored windows
            document.documentElement.classList.remove("cam-open");
            restoreWindows();
          } else close();                        // default: minimizing stops the camera
        }
        function maximize() {
          ws.classList.add("max");
          if (!PHONE.matches && ws.requestFullscreen) ws.requestFullscreen().catch(() => {});
        }
        function exitFull() {
          if (document.fullscreenElement === ws && document.exitFullscreen) document.exitFullscreen().catch(() => {});
          if (!PHONE.matches) ws.classList.remove("max");
        }
        async function switchCam() {
          const cams = devSel.options.length > 1 ? [...devSel.options].map(o => o.value) : [];
          if (cams.length > 1) {
            const i = Math.max(0, cams.indexOf(devSel.value));
            return start({ deviceId: cams[(i + 1) % cams.length] });
          }
          return start({ facing: facing === "user" ? "environment" : "user" });
        }
        function frame(maxSide, quality) {
          const s = window.saraCamStream && window.saraCamStream();
          if (!s || !video.videoWidth) return "";
          const scale = Math.min(1, maxSide / Math.max(video.videoWidth, video.videoHeight));
          const c = document.createElement("canvas");
          c.width = Math.round(video.videoWidth * scale); c.height = Math.round(video.videoHeight * scale);
          const g = c.getContext("2d");
          if (mirror) { g.translate(c.width, 0); g.scale(-1, 1); }
          g.drawImage(video, 0, 0, c.width, c.height);
          return c.toDataURL("image/jpeg", quality);
        }
        function photo() {
          const url = frame(1920, 0.92);
          if (!url) return false;
          lastShot = url;
          shot.src = url; shot.hidden = false; shotBar.hidden = false;
          $("cwSave").href = url;                  // saved only if the user taps "Save photo"
          return true;
        }
        function discard() { shot.hidden = true; shotBar.hidden = true; shot.removeAttribute("src"); lastShot = ""; }
        function showCaption(text) { caption.textContent = text; caption.hidden = !text; }
        // AI Vision: ask first, then send ONE resized frame (or the photo just taken).
        function askConsent() {
          caption.hidden = true;                 // the caption sits where the consent buttons are
          consent.hidden = false;
          $("cwConsentYes").focus({ preventScroll: true });
          return new Promise((resolve) => {
            const done = (v) => { consent.hidden = true; $("cwConsentYes").onclick = $("cwConsentNo").onclick = null; resolve(v); };
            $("cwConsentYes").onclick = () => done(true);
            $("cwConsentNo").onclick = () => done(false);
          });
        }
        async function analyze(question, opts) {
          opts = opts || {};
          const hi = hiText(question);
          if (visionBusy) return "";
          if (ws.hidden || !(window.saraCamStream && window.saraCamStream())) {
            const ok = await open();
            if (!ok) return say(hi, "Camera nahi khul paaya, isliye dekh nahi sakti.", "The camera didn't open, so I can't look.");
          }
          if (!video.videoWidth) await new Promise(r => setTimeout(r, 400));
          if (!(await askConsent())) return say(hi, "Theek hai, photo nahi bheji.", "Okay, no photo was sent.");
          const url = (!shot.hidden && lastShot) ? frameFromShot() : frame(768, 0.7);
          if (!url) return say(hi, "Camera ki tasveer nahi mil payi.", "I couldn't get a picture from the camera.");
          visionBusy = true;
          showCaption(say(hi, "Dekh rahi hoon…", "Looking…"));
          try {
            const res = await fetch("/friend/vision", {
              method: "POST", headers: { "Content-Type": "application/json" },
              body: JSON.stringify({ image: url.split(",")[1], mime: "image/jpeg", question: question || "", consent: true,
                                     lang: opts.lang || "auto" }),
            });
            const j = await res.json().catch(() => ({}));
            const text = j.text || say(hi, "Abhi jawab nahi mil paya.", "I couldn't get an answer right now.");
            showCaption(text);
            return text;
          } catch (e) {
            const t = say(hi, "Network ki dikkat hai, phir try karein.", "Network problem, please try again.");
            showCaption(t); return t;
          } finally { visionBusy = false; }
        }
        function frameFromShot() {
          // Re-encode the captured photo smaller for analysis.
          const img = shot, c = document.createElement("canvas");
          const w = img.naturalWidth || 0, h = img.naturalHeight || 0;
          if (!w) return frame(768, 0.7);
          const scale = Math.min(1, 768 / Math.max(w, h));
          c.width = Math.round(w * scale); c.height = Math.round(h * scale);
          c.getContext("2d").drawImage(img, 0, 0, c.width, c.height);
          return c.toDataURL("image/jpeg", 0.7);
        }

        // Spoken / typed camera commands (Hindi, English, Urdu, Hinglish).
        const W = (t, ...ws) => ws.some(w => new RegExp("(^|[^\\\\p{L}])" + w.replace(/[.*+?^${}()|[\\]\\\\]/g, "\\\\$&") + "($|[^\\\\p{L}])", "u").test(t));
        const CAM = ["camera", "cam", "camra", "कैमरा", "کیمرہ", "کیمرا"];
        function intent(text) {
          const t = String(text || "").toLowerCase().replace(/[?!.,।؟]+/g, " ").replace(/\\s+/g, " ").trim();
          if (!t) return null;
          if (W(t, "mere samne kya hai", "mere saamne kya hai", "main tumhe kya dikha raha hoon", "main tumhe kya dikha rahi hoon",
                "what can you see", "what do you see", "explain this image", "is photo mein kya hai", "ye kaunsi cheez hai",
                "yeh kaunsi cheez hai", "is text ko padh kar batao", "मेरे सामने क्या है", "میرے سامنے کیا ہے") || t.includes("kya dikh raha")) return "vision";
          if (W(t, "home screen kholo", "home screen", "होम स्क्रीन")) return "home";
          if (W(t, "photo khicho", "photo kheecho", "photo lo", "take a picture", "take a photo", "take photo", "selfie lo", "फोटो खींचो", "تصویر کھینچو")) return "photo";
          const cam = W(t, ...CAM);
          if (!cam && !W(t, "mirror mode")) return null;
          if (W(t, "mirror")) return "mirror";
          if (W(t, "front", "selfie", "सामने वाला", "फ्रंट")) return "front";
          if (W(t, "back", "rear", "peeche", "पीछे", "बैक")) return "back";
          if (W(t, "switch", "badlo", "change", "बदलो")) return "switch";
          if (W(t, "fullscreen", "full screen", "bada karo", "फुल स्क्रीन")) return "fullscreen";
          if (W(t, "minimize", "minimise", "chhota karo", "छोटा करो")) return "minimize";
          if (W(t, "band", "close", "off", "stop", "बंद", "بند", "क्लोज")) return "close";
          if (W(t, "open", "kholo", "khol", "chalu", "on", "start", "dikhao", "खोलो", "चालू", "दिखाओ", "کھولو", "چالو")) return "open";
          return null;
        }
        // Run a camera command; resolves to the sentence SARA should say (only after
        // the browser confirms, e.g. "camera is on" only once the stream is live).
        async function command(op, text, opts) {
          const hi = hiText(text);
          switch (op) {
            case "open": case "fullscreen": {
              // From SARA Friend the camera takes the whole screen (Friend waits behind it).
              const ok = await open({ max: op === "fullscreen" || !!(window.friendBox && window.friendBox.active) });
              if (op === "fullscreen" && ok) maximize();
              return ok ? say(hi, "Camera khul gaya hai.", "The camera is open.")
                        : say(hi, "Camera nahi khul paaya: " + stateEl.textContent, "The camera didn't open: " + stateEl.textContent);
            }
            case "front": case "back": {
              const ok = await open({ facing: op === "front" ? "user" : "environment" });
              return ok ? say(hi, op === "front" ? "Front camera chalu hai." : "Back camera chalu hai.", op === "front" ? "Front camera is on." : "Back camera is on.")
                        : say(hi, "Yeh camera nahi khul paaya.", "That camera didn't open.");
            }
            case "switch": {
              if (!(window.saraCamStream && window.saraCamStream())) await open();
              const ok = await switchCam();
              return ok ? say(hi, "Camera badal diya.", "Switched the camera.") : say(hi, "Doosra camera nahi mila.", "I couldn't switch cameras.");
            }
            case "photo": {
              if (!(window.saraCamStream && window.saraCamStream())) { const ok = await open(); if (!ok) return say(hi, "Camera nahi khul paaya.", "The camera didn't open."); await new Promise(r => setTimeout(r, 500)); }
              return photo() ? say(hi, "Photo le li. Save karne ke liye 'Save photo' dabaiye.", "Photo taken. Tap 'Save photo' to keep it.")
                             : say(hi, "Photo nahi le payi.", "I couldn't take the photo.");
            }
            case "mirror":
              mirror = !mirror; attach();
              return say(hi, mirror ? "Mirror mode on." : "Mirror mode off.", mirror ? "Mirror mode is on." : "Mirror mode is off.");
            case "minimize":
              minimize();
              return say(hi, $("cwKeep").checked ? "Camera chhota kar diya." : "Camera band karke chhota kar diya.", $("cwKeep").checked ? "Camera minimized." : "Camera minimized and turned off.");
            case "close":
              close();
              return say(hi, "Camera band kar diya.", "The camera is off.");
            case "home":
              close({ restore: false });
              if (window.saraApp && window.saraApp.active) window.saraApp.show("home");
              return say(hi, "Home screen khol di.", "Back to the home screen.");
            case "vision":
              return analyze(text, opts);
          }
          return "";
        }

        $("cwBack").addEventListener("click", close);
        $("cwClose").addEventListener("click", close);
        $("cwMin").addEventListener("click", minimize);
        $("cwFull").addEventListener("click", () => (ws.classList.contains("max") && !PHONE.matches ? exitFull() : maximize()));
        $("cwRetry").addEventListener("click", () => start());
        $("cwSwitch").addEventListener("click", switchCam);
        $("cwMirror").addEventListener("click", () => { mirror = !mirror; attach(); });
        $("cwShutter").addEventListener("click", photo);
        $("cwDiscard").addEventListener("click", discard);
        $("cwShotAsk").addEventListener("click", () => analyze("Is photo mein kya hai?"));
        $("cwVision").addEventListener("click", () => analyze(""));
        $("cwPipOpen").addEventListener("click", () => { pip.hidden = true; open(); });
        $("cwPipClose").addEventListener("click", close);
        devSel.addEventListener("change", () => start({ deviceId: devSel.value }));
        $("cwMic").addEventListener("click", () => {
          // A voice command for the camera, through the Friend voice engine when open, else SARA's mic.
          if (window.friendBox && window.friendBox.active) window.friendBox.listenOnce();
          else { const vb = document.getElementById("voiceBtn"); if (vb) vb.click(); }
        });
        $("cwFriend").addEventListener("click", () => close());     // back to the chat, camera off
        ws.addEventListener("keydown", (e) => { if (e.key === "Escape") { e.stopPropagation(); close(); } });
        // Leaving the page or logging out always releases the camera.
        window.addEventListener("pagehide", () => stopWebcamInPage());
        document.addEventListener("click", (e) => { if (e.target.closest('a[href="/logout"]')) close({ restore: false }); }, true);
        window.addEventListener("sara:camera", (e) => {
          if (e.detail && !e.detail.on && !ws.hidden && !opening) { setLive(false); video.srcObject = null; }
          if (e.detail && e.detail.on && !ws.hidden) attach();
        });
        return { open, close, minimize, maximize, command, intent, analyze, photo,
                 get isOpen() { return !ws.hidden; }, get isLive() { return !!(window.saraCamStream && window.saraCamStream()); },
                 get facing() { return facing; }, get mirror() { return mirror; } };
      })();
      window.saraCam = saraCam;

      // --- SARA Friend: conversational companion (Gemini) ------------------------
      // Text and voice chat. Voice uses the browser's own speech engines (no paid
      // speech APIs): listen -> Gemini -> show -> speak -> (hands-free) listen
      // again. SARA never listens while she speaks, so she can't hear herself.
      const friendBox = (() => {
        const win = document.getElementById("friendWin");
        if (!win) return null;
        const $ = (id) => document.getElementById(id);
        const msgs = $("frMsgs"), empty = $("frEmpty"), input = $("frInput"), orb = $("frOrb"), stateEl = $("frState"), hintEl = $("frHint");
        const micBtn = $("frMic"), handsBtn = $("frHands"), micMute = $("frMicMute"), spkMute = $("frSpkMute"), replayBtn = $("frReplay"), stopBtn = $("frStop");
        const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
        const synth = window.speechSynthesis;
        const store = (k, v) => { try { if (v === undefined) return localStorage.getItem(k); localStorage.setItem(k, v); } catch (e) { return null; } };
        const sget = (s, k, d) => { try { return JSON.parse(s.getItem(k) || "null") || d; } catch (e) { return d; } };
        const sset = (s, k, v) => { try { s.setItem(k, JSON.stringify(v)); } catch (e) {} };
        let cfg = { max_history_turns: 12, idle_seconds: 60, max_memories: 12, enabled: true };
        let log = sget(sessionStorage, "saraFriendChat", []).slice(-60);       // per tab = per session
        let lang = store("saraFriendLang") || "auto";
        if (!["auto", "en", "hi", "ur", "hinglish", "roman_ur"].includes(lang)) lang = "auto";
        // This turn's language as the server resolved it (Auto never locks to the first message).
        let turnLang = "", turnVoice = "", lastSpoken = "";
        const LANG_NAME = { auto: "Auto", en: "English", hi: "Hindi", hinglish: "Hinglish", ur: "Urdu", roman_ur: "Roman Urdu" };
        const VOICE_NAME = { "hi-IN-SwaraNeural": "Swara", "en-IN-NeerjaNeural": "Neerja", "en-IN-NeerjaExpressiveNeural": "Neerja Expressive", "ur-IN-GulNeural": "Gul", "ur-PK-UzmaNeural": "Uzma" };
        const VOICE_FAM = { "hi-IN-SwaraNeural": "hi", "en-IN-NeerjaNeural": "en", "en-IN-NeerjaExpressiveNeural": "en", "ur-IN-GulNeural": "ur", "ur-PK-UzmaNeural": "ur" };
        const famOf = (l) => (l === "hi" || l === "hinglish" ? "hi" : l === "ur" || l === "roman_ur" ? "ur" : "en");
        const speedOf = () => { const v = store("saraFriendSpeed"); return v === "slow" || v === "fast" ? v : "natural"; };
        const neuralFor = (l) => { const v = store("saraFriendNeural") || ""; return VOICE_FAM[v] === famOf(l) ? v : ({ hi: "hi-IN-SwaraNeural", ur: "ur-IN-GulNeural", en: "en-IN-NeerjaNeural" })[famOf(l)]; };
        function setTurn(t) {
          if (!t || !t.lang) return;
          turnLang = t.lang; turnVoice = neuralFor(t.lang);
          window.__frTurn = { lang: t.lang, detected: t.detected, source: t.source, voice: turnVoice };
          paintLangNow();
        }
        function paintLangNow() {
          const el = document.getElementById("frLangNow"); if (!el) return;
          el.textContent = "Language: " + (lang === "auto" ? "Auto" + (turnLang ? " · now " + LANG_NAME[turnLang] : "") : LANG_NAME[lang] + " (manual)")
            + " · Voice: " + (VOICE_NAME[turnVoice || neuralFor(lang === "auto" ? "hinglish" : lang)] || "Auto") + " · Speed: " + speedOf();
        }
        let memMode = store("saraFriendMemMode") || "session";
        let handsFree = false, rec = null, recBusy = false, state = "idle", lastReply = null, idleTimer = null, silent = 0;
        let pendingTool = null, confirmFn = null, speakToken = 0, rearmT = null, convo = 0;
        let mode = "voice";                                // "voice" (orb first, replies spoken) | "text" (messaging, silent)
        const capBox = $("frCaption"), capText = $("frCapText"), capWho = $("frCapWho"), histBtn = $("frHist"), countEl = $("frCount");
        const vizEl = $("frViz"), micText = $("frMicText"), modeBtn = $("frMoreBtn"), modeMenu = $("frModeMenu"), moreEl = $("frMore");
        const tw = toolWin("friendWin", "friendBtn", () => onOpen());
        const origClose = tw.close;
        tw.close = () => { music.stop(); stopConversation(); origClose(); };
        // Audio ownership: Friend holds the mic and speaker while it's open, including
        // while it is parked behind the camera; any way of closing it hands them back.
        const isActive = () => !win.hidden || !!win.dataset.parked;
        function claimAudio() {
          if (!isActive()) return;
          window.saraAudio.enter(window.saraCam && window.saraCam.isOpen ? "FRIEND_CAMERA_MODE" : "FRIEND_MODE");
        }
        new MutationObserver(() => {
          // Back from behind the camera: replies that arrived meanwhile are at the bottom.
          if (!win.hidden) { claimAudio(); requestAnimationFrame(() => { msgs.scrollTop = msgs.scrollHeight; }); return; }
          if (win.dataset.parked) { claimAudio(); return; }      // camera in front: Friend keeps the audio
          music.stop(); stopConversation();                      // 💖 toggle, ✕, Escape, back, tab switch
          win.classList.remove("fr-minimized", "fr-max", "fr-hist"); $("frMiniBar").hidden = true; closeModeMenu();
          if (window.saraAudio.owns("friend")) window.saraAudio.enter("ASSISTANT_MODE");
        }).observe(win, { attributes: true, attributeFilter: ["hidden"] });
        window.saraAudio.register("friend", { suspend() { stopConversation(); } });
        win.querySelector("[data-close]").addEventListener("click", () => stopConversation());
        $("frBack").addEventListener("click", () => tw.close());

        // ---- memory: off / this session / this device (with consent)
        const SENSITIVE = /(password|passcode|\\bpin\\b|otp|cvv|api[\\s_-]?key|secret|token|पासवर्ड|پاس ورڈ|AIza[0-9A-Za-z_-]{20,}|sk-[A-Za-z0-9_-]{16,}|-?\\d{1,2}\\.\\d{3,}\\s*,\\s*-?\\d{1,3}\\.\\d{3,})/i;
        const memStore = () => (memMode === "device" ? localStorage : sessionStorage);
        const loadMem = () => (memMode === "off" ? [] : sget(memStore(), "saraFriendMem", []));
        function saveMem(list) {
          if (memMode === "off") return;
          sset(memStore(), "saraFriendMem", list.slice(0, cfg.max_memories || 12));
          renderMem();
        }
        function addMemory(text) {
          const t = String(text || "").replace(/\\s+/g, " ").trim().slice(0, 200);
          if (!t) return "empty";
          if (SENSITIVE.test(t)) return "sensitive";
          if (memMode === "off") return "off";
          const list = loadMem();
          if (!list.includes(t)) list.unshift(t);
          saveMem(list);
          return "ok";
        }
        function renderMem() {
          const ul = $("frMemList"); ul.textContent = "";
          loadMem().forEach((m, i) => {
            const li = document.createElement("li");
            const inp = document.createElement("input"); inp.value = m; inp.maxLength = 200; inp.setAttribute("aria-label", "Memory " + (i + 1));
            inp.addEventListener("change", () => { const l = loadMem(); const v = inp.value.trim(); if (!v) l.splice(i, 1); else if (!SENSITIVE.test(v)) l[i] = v; saveMem(l); });
            const del = document.createElement("button"); del.type = "button"; del.textContent = "✕"; del.setAttribute("aria-label", "Delete memory " + (i + 1));
            del.addEventListener("click", () => { const l = loadMem(); l.splice(i, 1); saveMem(l); });
            li.append(inp, del); ul.append(li);
          });
          document.querySelectorAll('input[name="frMem"]').forEach(r => { r.checked = r.value === memMode; });
        }
        function setMemMode(m) {
          if (m === "device" && memMode !== "device" &&
              !confirmSync("Save memories on this device? They stay in this browser until you delete them.")) { renderMem(); return; }
          const carry = memMode === "off" ? [] : loadMem();
          if (m === "off") { try { localStorage.removeItem("saraFriendMem"); sessionStorage.removeItem("saraFriendMem"); } catch (e) {} }
          if (memMode === "device" && m !== "device") { try { localStorage.removeItem("saraFriendMem"); } catch (e) {} }
          memMode = m; store("saraFriendMemMode", m);
          if (m !== "off") saveMem(carry); else renderMem();
        }
        // In-page consent (no blocking browser dialog).
        function confirmSync(text) { return window.__saraConfirm ? window.__saraConfirm(text) : true; }

        // ---- conversation log
        const esc = (s) => String(s).replace(/[&<>"']/g, c => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
        const scriptLang = (t) => (/[؀-ۿ]/.test(t) ? "ur" : /[ऀ-ॿ]/.test(t) ? "hi" : "en");
        function bubble(m) {
          const wrap = document.createElement("div");
          wrap.className = "fr-msg " + (m.role === "user" ? "user" : "sara") + (m.err ? " err" : "");
          const b = document.createElement("div");
          b.className = "fr-bubble";
          const sl = scriptLang(m.text);
          b.lang = sl === "ur" ? "ur" : sl === "hi" ? "hi" : "en";
          b.dir = sl === "ur" ? "rtl" : "auto";
          if (sl === "ur") b.classList.add("rtl");
          if (m.role === "user" || !window.saraMd) b.textContent = m.text; else b.innerHTML = window.saraMd(m.text);
          wrap.append(b);
          if (m.actions && m.actions.length) { const row = document.createElement("div"); row.className = "fr-actions"; fillActions(row, m.actions); wrap.append(row); }
          const meta = document.createElement("div"); meta.className = "fr-meta";
          meta.textContent = (m.role === "user" ? "You" : "SARA") + " · " + new Date(m.t).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
          wrap.append(meta);
          return wrap;
        }
        function fillActions(row, actions) {
          row.textContent = "";
          actions.forEach(a => {
            const el = a.url ? document.createElement("a") : document.createElement("button");
            el.textContent = a.label;
            if (a.url) { el.href = a.url; el.target = "_blank"; el.rel = "noopener noreferrer"; }
            else { el.type = "button"; el.addEventListener("click", () => runAction(a.action, a.label)); }
            row.append(el);
          });
        }
        function paintCount() {
          win.classList.toggle("fr-fresh", log.length === 0);
          countEl.textContent = String(log.length); countEl.hidden = !log.length || win.classList.contains("fr-hist");
        }
        function renderAll() { msgs.querySelectorAll(".fr-msg").forEach(n => n.remove()); empty.hidden = log.length > 0; log.forEach(m => msgs.append(bubble(m))); msgs.scrollTop = msgs.scrollHeight; paintCount(); }
        function push(role, text, extra) {
          const m = Object.assign({ role, text: String(text || "").slice(0, 6000), t: Date.now() }, extra || {});
          log.push(m); if (log.length > 60) log.shift();
          sset(sessionStorage, "saraFriendChat", log.map(x => ({ role: x.role, text: x.text, t: x.t, err: x.err })));
          empty.hidden = true; typing(false);
          const el = bubble(m);
          // Voice mode: SARA's words appear once her voice has started (the bubble waits, dimmed).
          if (role === "sara" && !extra?.err && mode === "voice" && extra?.voiced && !extra?.live) { el.classList.add("fr-wait"); pendingEl = el; }
          msgs.append(el); msgs.scrollTop = msgs.scrollHeight;
          if (role === "sara" && !extra?.err) { lastReply = m.text; replayBtn.disabled = false; }
          // Voice mode: the latest reply's buttons (Open Maps, links…) sit under the caption.
          const acts = $("frCapActs");
          if (role === "sara" && m.actions && m.actions.length) { fillActions(acts, m.actions); acts.hidden = false; }
          else { acts.hidden = true; acts.textContent = ""; }
          if (role === "user") caption("user", m.text);
          else if (!extra?.live && (extra?.err || mode === "text" || !extra?.voiced)) caption("sara", m.text, true);
          paintCount();
          return m;
        }
        let typingEl = null;
        function typing(on) {
          if (on && !typingEl) { typingEl = document.createElement("div"); typingEl.className = "fr-msg sara typing"; typingEl.innerHTML = '<div class="fr-bubble"><span class="fr-typing"><i></i><i></i><i></i></span></div>'; msgs.append(typingEl); msgs.scrollTop = msgs.scrollHeight; }
          else if (!on && typingEl) { typingEl.remove(); typingEl = null; }
        }
        const STATES = { idle: ["Ready", "Tap the mic and talk to me"], listening: ["Listening…", "Go ahead, I'm listening"],
                         thinking: ["Thinking…", "One moment…"], speaking: ["Speaking…", "Tap the orb to interrupt"] };
        const spkOff = () => spkMute.getAttribute("aria-pressed") === "true", micOff = () => micMute.getAttribute("aria-pressed") === "true";
        function setState(s) {
          state = s; orb.dataset.state = s; win.dataset.state = s;
          const muted = s === "idle" && (spkOff() || micOff());
          orb.dataset.muted = muted ? "1" : "0";
          stateEl.textContent = muted ? "Muted" : STATES[s][0];
          hintEl.textContent = muted ? (spkOff() && micOff() ? "Microphone and speaker are off" : spkOff() ? "Speaker is off: replies are shown as text" : "Microphone is off: type, or unmute the mic")
                                     : mode === "text" && s === "idle" ? "Text mode: SARA replies in chat" : STATES[s][1];
          $("frMiniState").textContent = stateEl.textContent;
          micBtn.setAttribute("aria-pressed", String(s === "listening")); micText.setAttribute("aria-pressed", String(s === "listening"));
          viz(s === "listening" || s === "speaking" ? s : null);
          stopBtn.hidden = !(s !== "idle" || handsFree);
          replayBtn.hidden = !stopBtn.hidden;
          // Compact Friend controls on the camera screen follow the same state.
          const chip = document.getElementById("cwFriend"), cm = document.getElementById("cwMic");
          if (chip) { chip.dataset.state = s; document.getElementById("cwFriendState").textContent = s === "idle" ? "SARA Friend" : STATES[s][0]; }
          if (cm) cm.setAttribute("aria-pressed", String(s === "listening"));
        }

        // ---- speech output (browser TTS; Hinglish/Roman Urdu use a Hindi voice, Urdu script an Urdu voice)
        const voices = () => (synth ? synth.getVoices() : []);
        // Hinglish / Roman Urdu (Latin letters) is read best by a Hindi voice: 2+ common Hindi words.
        const isDesi = (text) => scriptLang(text) === "en" && (String(text).match(/\\b(hai|hain|kya|nahi|nahin|aap|mujhe|mera|meri|tum|karo|sunao|acha|accha|theek|yaar|shukriya|janab|bohat|bahut|kahani|ek|ke|ki|ka|ko|se|mein|aur|tha|thi|gaya|gayi|paas|hoon|hun|raha|rahi|kuch|koi|bhi|wala|wali|kaise|kyun|jab|tab|phir|abhi|dil|zindagi)\\b/gi) || []).length >= 2;
        function voiceFor(text) {
          const sl = scriptLang(text), fam = famOf(ttsLang(text));
          const want = sl === "ur" ? ["ur"] : fam === "ur" || fam === "hi" ? ["hi"] : ["en-in", "en"];
          const chosen = voices().find(v => v.voiceURI === store("saraFriendVoice"));
          if (chosen && want.some(w => chosen.lang.toLowerCase().startsWith(w))) return chosen;
          for (const w of want) { const v = voices().find(v => v.lang.toLowerCase().replace("_", "-").startsWith(w)); if (v) return v; }
          return sl === "ur" ? null : (voices().find(v => /^en/i.test(v.lang)) || null);
        }
        const plain = (t) => String(t).replace(/```[\\s\\S]*?```/g, " ").replace(/[*_`#>~]+/g, "").replace(/\\[([^\\]]+)\\]\\([^)]+\\)/g, "$1").replace(/https?:\\/\\/\\S+/g, "").replace(/[\\u{1F000}-\\u{1FFFF}\\u{2600}-\\u{27BF}\\uFE0F]/gu, "").replace(/\\s+/g, " ").trim();
        // ---- live caption: what you say while listening, then SARA's words as her voice reaches them
        let pendingEl = null;
        const cap = { pieces: [], offs: [], full: "", shown: 0, cur: 0, timer: null, nb: 0 };
        const willSpeak = () => mode === "voice" && !spkOff();
        function capPaint(text, who) {
          capBox.hidden = false; capBox.dataset.who = who; capWho.textContent = who === "user" ? "You" : "SARA";
          capText.textContent = text; capText.dir = scriptLang(text) === "ur" ? "rtl" : "auto";
          capBox.scrollTop = capBox.scrollHeight;
        }
        function caption(who, text, full) {
          if (who === "sara" && !full) return;
          capStop(); capPaint(who === "sara" ? plain(text) : String(text || ""), who);
        }
        function unwait() { if (pendingEl) { pendingEl.classList.remove("fr-wait"); pendingEl = null; } }
        function capBegin(pieces) {
          cap.pieces = pieces; cap.offs = []; let o = 0;
          pieces.forEach(pc => { cap.offs.push(o); o += pc.length + 1; });
          cap.full = pieces.join(" "); cap.shown = 0; cap.cur = 0; cap.nb = 0;
          capPaint("", "sara"); capBox.hidden = true;     // appears with the first spoken words
          capText.dir = scriptLang(cap.full) === "ur" ? "rtl" : "auto";
        }
        function capAdd(piece) { cap.offs.push(cap.full ? cap.full.length + 1 : 0); cap.pieces.push(piece); cap.full = cap.pieces.join(" "); capText.dir = scriptLang(cap.full) === "ur" ? "rtl" : "auto"; }
        function capPiece(i) { cap.cur = i; }
        function capTo(n, i, rel) {
          const whole = i == null || !cap.pieces[i];
          let abs = n === Infinity ? (whole ? cap.full.length : cap.offs[i] + cap.pieces[i].length) : (rel ? (cap.offs[cap.cur] || 0) + n : n);
          abs = Math.min(cap.full.length, Math.max(cap.shown, Math.round(abs)));
          if (abs === cap.shown) return;
          // Never cut a word in half.
          const sp = cap.full.indexOf(" ", abs);
          cap.shown = abs >= cap.full.length || sp < 0 ? cap.full.length : (cap.full[abs - 1] === " " ? abs : sp);
          capBox.hidden = false; capText.textContent = cap.full.slice(0, cap.shown); capBox.scrollTop = capBox.scrollHeight;
        }
        function capRun(rate) {                    // estimate (~15 chars/s); word-boundary events correct it
          unwait(); capStop();
          const t0 = performance.now(), base = cap.offs[cap.cur] || 0, end = base + (cap.pieces[cap.cur] || "").length;
          cap.timer = setInterval(() => capTo(Math.min(end, base + ((performance.now() - t0) / 1000) * 15 * (rate || 1))), 120);
        }
        function capStop() { clearInterval(cap.timer); cap.timer = null; }
        function capNeural() { unwait(); capStop(); cap.nb = cap.offs[cap.cur] || 0; }
        function capFrac(f) { const seg = cap.pieces[cap.cur] || ""; capTo(cap.nb + f * seg.length); }
        function revealAll(text) {
          capStop(); unwait();
          if (text && mode === "voice") capPaint(plain(text), "sara");
        }

        // ---- waveform: lively bars while listening / speaking (motion only, no audio is read)
        const bars = [];
        for (let i = 0; i < 32; i++) { const b = document.createElement("i"); vizEl.append(b); bars.push(b); }
        const lv = bars.map(() => 0), freqBuf = new Uint8Array(128);
        let vizKind = null, vizRaf = 0, vizT = 0;
        const calm = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
        function viz(kind) {
          vizKind = kind;
          if (kind && !vizRaf && !calm) vizRaf = requestAnimationFrame(vizStep);
          if (!kind) { bars.forEach(b => { b.style.height = ""; }); orb.style.setProperty("--lvl", "0"); }
        }
        function vizStep(t) {
          vizRaf = 0;
          if (!vizKind || win.hidden || document.hidden) return;
          vizT = t / 1000;
          const speak = vizKind === "speaking";
          // Neural voice: driven by the real signal (analyser). Otherwise a syllable-like envelope.
          const real = speak ? readLevel() : -1;
          if (real >= 0 && analyser) analyser.getByteFrequencyData(freqBuf);
          const env = real >= 0 ? Math.min(1, real * 5) : speak ? 0.55 + 0.45 * Math.abs(Math.sin(vizT * 3.1) * Math.sin(vizT * 1.7 + 1)) : 0.25 + 0.35 * Math.abs(Math.sin(vizT * 2.3));
          let sum = 0;
          for (let i = 0; i < bars.length; i++) {
            const mid = 1 - Math.abs(i - (bars.length - 1) / 2) / (bars.length / 2);
            const band = real >= 0 ? freqBuf[2 + Math.round(Math.abs(i - (bars.length - 1) / 2) * 2)] / 255 : 0;
            const target = real >= 0 ? Math.min(1, 0.15 + band * 1.1) * (0.4 + 0.6 * env) : env * (0.25 + 0.75 * mid) * (0.55 + 0.45 * Math.random());
            lv[i] += (target - lv[i]) * 0.35; sum += lv[i];
            bars[i].style.height = Math.max(3, Math.round(lv[i] * 32)) + "px";
          }
          orb.style.setProperty("--lvl", (sum / bars.length).toFixed(3));
          vizRaf = requestAnimationFrame(vizStep);
        }

        // ---- mode: Voice (default) or Text
        function closeModeMenu() { moreEl.hidden = true; modeBtn.setAttribute("aria-expanded", "false"); }
        // Menu switches mirror their state for assistive tech.
        function syncSw() { moreEl.querySelectorAll(".fr-sw").forEach(b => b.setAttribute("aria-checked", b.getAttribute("aria-pressed"))); }
        let captions = store("saraFriendCaptions") !== "off";
        function paintCaptions() { win.classList.toggle("fr-nocap", !captions); $("frCapToggle").setAttribute("aria-pressed", String(captions)); syncSw(); }
        function setMode(m) {
          m = m === "text" ? "text" : "voice";
          const was = mode; mode = m;
          win.dataset.mode = m;
          modeMenu.querySelectorAll("[data-mode]").forEach(b => b.setAttribute("aria-checked", String(b.dataset.mode === m)));
          closeModeMenu();
          if (m === "text" && was !== "text") {
            stopConversation();                         // voice playback and listening stop at once
            win.classList.remove("fr-hist");
            requestAnimationFrame(() => { msgs.scrollTop = msgs.scrollHeight; });
            if (!window.matchMedia("(pointer: coarse)").matches) setTimeout(() => input.focus({ preventScroll: true }), 30);
          }
          paintCount(); setState(state);
        }
        function paintOnline() {
          const el = $("frOnline"), on = navigator.onLine !== false;
          el.dataset.on = !on ? "0" : cfg.enabled ? "1" : "setup";
          $("frOnlineText").textContent = !on ? "Offline" : cfg.enabled ? "Online" : "Setup needed";
        }

        // Sentence-sized pieces: Chrome stops long utterances (~15 s) without an "end"
        // event, and short pieces let a fallback carry on from where speech failed.
        function chunks(text, max) {
          const out = []; let cur = "";
          for (const s of String(text).match(/[^.!?।۔؟\\n]+[.!?।۔؟]*\\s*/g) || []) {
            if (cur && (cur + s).length > max) { out.push(cur.trim()); cur = ""; }
            if (s.length > max) { for (let i = 0; i < s.length; i += max) out.push(s.slice(i, i + max).trim()); continue; }
            cur += s;
          }
          if (cur.trim()) out.push(cur.trim());
          return out.filter(Boolean);
        }
        // ---- SARA's voice -------------------------------------------------------------
        // Primary: the server's free neural voice (/tts, Edge voices, no key) played in ONE
        // <audio> element. Unlike browser speech, its playback can be verified (the element
        // reports real time, and an analyser measures the actual signal), so "Speaking" is
        // shown only while sound is really playing. Fallback: the browser's own speech.
        // One voice per language for the whole conversation (no switching between sentences).
        // The voice language of one sentence: its script first, then this turn's language (one voice per
        // turn, so a reply never hops between readers), then the words themselves.
        const ttsLang = (text) => {
          const sl = scriptLang(text);
          if (sl === "ur") return "ur";             // Urdu script needs the Urdu reader
          if (sl === "hi") return "hi";
          const t = turnLang || (lang !== "auto" ? lang : "");
          if (t === "ur" || t === "roman_ur") return "roman_ur";
          if (t === "hi" || t === "hinglish") return "hinglish";
          if (t === "en") return "en";
          return isDesi(text) ? "hinglish" : "en";
        };
        let voiceAudio = null, voiceFetch = null, unlocked = false, fctx = null, analyser = null, routed = null, liveLevel = 0;
        const diag = window.__frVoiceDiag = { engine: "", tts_status: 0, bytes: 0, playing: false, seconds: 0, peak: 0, error: "" };
        // A real (0.1 s) silent clip: playing it inside a tap unlocks the element on iOS / Android.
        const silentUrl = (() => { const n = 800, b = new ArrayBuffer(44 + n * 2), v = new DataView(b), w = (o, s) => [...s].forEach((c, i) => v.setUint8(o + i, c.charCodeAt(0)));
          w(0, "RIFF"); v.setUint32(4, 36 + n * 2, true); w(8, "WAVEfmt "); v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
          v.setUint32(24, 8000, true); v.setUint32(28, 16000, true); v.setUint16(32, 2, true); v.setUint16(34, 16, true); w(36, "data"); v.setUint32(40, n * 2, true);
          return URL.createObjectURL(new Blob([b], { type: "audio/wav" })); })();
        function audioEl() { if (!voiceAudio) { voiceAudio = new Audio(); voiceAudio.preload = "auto"; window.__frAudioEl = voiceAudio; } return voiceAudio; }
        // Called from taps (send, mic, orb, replay, camera, test): browsers only allow sound
        // that a user gesture started, and the reply arrives later (iOS Safari, Android Chrome).
        function unlockVoice() {
          const a = audioEl();
          try { music.unlock(); } catch (e) {}
          try { const AC = window.AudioContext || window.webkitAudioContext; if (AC) { fctx = fctx || new AC(); if (fctx.state !== "running") fctx.resume().catch(() => {}); } } catch (e) {}
          if (unlocked) return;
          unlocked = true;
          try { if (a.paused) { a.src = silentUrl; const p = a.play(); if (p && p.catch) p.catch(() => {}); } } catch (e) {}
          // Phones also need the browser speech engine woken by a tap (it is the fallback).
          const touch = /iPhone|iPad|iPod|Android/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
          try { if (touch && synth && !synth.speaking && !synth.pending) { const u = new SpeechSynthesisUtterance(""); u.volume = 0; synth.speak(u); } } catch (e) {}
        }
        // Route the element through an analyser (real level for the orb + proof of signal) only
        // while the context runs: a suspended context would silence the element.
        function route(a) {
          if (routed === a || !fctx || fctx.state !== "running") return routed === a;
          if (routed) return false;                 // an element can be routed only once
          try {
            const src = fctx.createMediaElementSource(a); analyser = fctx.createAnalyser(); analyser.fftSize = 256;
            src.connect(analyser); analyser.connect(fctx.destination); routed = a; return true;
          } catch (e) { return false; }
        }
        const lvlBuf = new Uint8Array(128);
        function readLevel() {
          if (!analyser || routed !== voiceAudio || voiceAudio.paused) return -1;
          analyser.getByteTimeDomainData(lvlBuf);
          let s = 0; for (let i = 0; i < lvlBuf.length; i++) { const d = (lvlBuf[i] - 128) / 128; s += d * d; }
          const rms = Math.sqrt(s / lvlBuf.length); if (rms > diag.peak) diag.peak = +rms.toFixed(3);
          return rms;
        }
        function voiceError(kind, detail) {
          // Sanitized: what failed and a status code, never URLs, keys or message text.
          const why = { blocked: "The browser blocked sound for this page", tts: "SARA's online voice didn't answer" + (detail ? " (" + detail + ")" : ""),
                        silent: "No sound came out", browser: "This browser couldn't speak the reply" }[kind] || "Voice failed";
          diag.error = kind + (detail ? ":" + detail : "");
          window.__frVoiceFailed = (window.__frVoiceFailed || 0) + 1;
          if (kind === "blocked") window.__frVoiceBlocked = (window.__frVoiceBlocked || 0) + 1;
          hintEl.textContent = why + " · tap Replay to try again";
          voiceNotice(why);
        }
        let noticeShown = "";
        function voiceNotice(why) {
          if (noticeShown === why) return;
          noticeShown = why;
          push("sara", "🔇 " + why + ". Tap Replay to hear the answer" + (why.startsWith("The browser blocked") ? ", and check that this site may play sound." : ".") +
               " · Awaaz nahi chal paayi; Replay dabaiye.", { err: true });
        }
        // Fetch one neural clip. Resolves a Blob or { fail: status }. Several may be in flight:
        // the next sentence's clip is fetched while the current one plays.
        const clipFetches = new Set();
        const ttsUrl = (text, stream) => { const l = ttsLang(text); const q = new URLSearchParams({ text, lang: l, gender: "female", style: "friend", voice: neuralFor(l), speed: speedOf() }); if (stream) q.set("stream", "1"); diag.voice = neuralFor(l); diag.voice_lang = l; return "/tts?" + q; };
        function fetchClip(text) {
          const ctl = new AbortController(); clipFetches.add(ctl);
          return fetch(ttsUrl(text), { signal: ctl.signal })
            .then(async (r) => { diag.tts_status = r.status; if (!r.ok) return { fail: String(r.status) }; const b = await r.blob();
                                 diag.bytes += b.size; return b.size > 200 ? b : { fail: "empty" }; })
            .catch((e) => ({ fail: e && e.name === "AbortError" ? "stopped" : "network" }))
            .finally(() => { clipFetches.delete(ctl); });
        }
        // The first clip plays progressively (sound at Edge's first chunk, ~0.8 s) where the browser
        // handles a streamed MP3 reliably; Safari / iOS keep the fully fetched clip.
        const appleWebKit = /iPhone|iPad|iPod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1)
          || (/safari/i.test(navigator.userAgent) && !/chrome|chromium|crios|fxios|edg|android/i.test(navigator.userAgent));
        const canStreamClip = !appleWebKit;
        // Play one clip (a Blob, or a /tts URL that streams). Resolves "ok" | "stopped" | "blocked" | "failed".
        function playClip(src, segIdx, token, onStart) {
          return new Promise((resolve) => {
            let a = audioEl();
            if (routed === a && fctx && fctx.state !== "running") { try { fctx.resume(); } catch (e) {} }
            if (routed === a && fctx && fctx.state !== "running") { a = new Audio(); }   // never play into a stopped context
            else route(a);
            const isUrl = typeof src === "string", url = isUrl ? src : URL.createObjectURL(src);
            let done = false, started = false;
            const end = (r) => {
              if (done) return; done = true; clearTimeout(noStart);
              a.onended = a.onerror = a.onpause = a.ontimeupdate = a.onplaying = null;
              if (!isUrl) { try { URL.revokeObjectURL(url); } catch (e) {} }
              else if (started) streamStats();
              resolve(r);
            };
            let counted = 0;
            const streamStats = () => {            // streamed clip: real status and size from Resource Timing
              try { const t = performance.getEntriesByName(new URL(url, location.href).href).pop(); if (!t) return;
                    if (t.responseStatus) diag.tts_status = t.responseStatus;
                    const n = t.encodedBodySize || t.transferSize || 0; if (n > counted) { diag.bytes += n - counted; counted = n; } } catch (e) {}
            };
            const noStart = setTimeout(() => { if (!started) { try { a.pause(); } catch (e) {} end(token === speakToken ? "failed" : "stopped"); } }, isUrl ? 8000 : 6000);
            a.onplaying = () => {
              if (token !== speakToken) return end("stopped");
              started = true; diag.playing = true; diag.engine = "neural"; if (isUrl) { if (!diag.tts_status) diag.tts_status = 200; streamStats(); }
              window.__frSpoke = (window.__frSpoke || 0) + 1;
              if (onStart) onStart();
              capPiece(segIdx); capNeural(); setState("speaking");          // speaking only once sound really plays
            };
            a.ontimeupdate = () => { diag.seconds = +a.currentTime.toFixed(2); if (a.duration > 0 && isFinite(a.duration)) capFrac(a.currentTime / a.duration); };
            a.onended = () => end(token === speakToken ? "ok" : "stopped");
            a.onerror = () => end(token === speakToken ? "failed" : "stopped");
            a.onpause = () => { if (!a.ended && started) end("stopped"); };
            a.src = url;
            const p = a.play();
            if (p && p.then) p.catch((e) => end(e && e.name === "NotAllowedError" ? "blocked" : token === speakToken ? "failed" : "stopped"));
          });
        }
        // Browser-speech fallback for one piece. Resolves "ok" | "stopped" | "failed".
        function sayBrowser(piece, v, token, onStart) {
          return new Promise((resolve) => {
            let started = false, done = false;
            const finish = (r) => { if (done) return; done = true; clearTimeout(noStart); clearTimeout(maxT); capStop(); window.__frUtter = null; resolve(r); };
            const u = new SpeechSynthesisUtterance(piece);
            window.__frUtter = u;                    // keep a reference: Chrome drops events of collected utterances
            if (v) { try { u.voice = v; } catch (e) {} u.lang = v.lang; }
            else if (scriptLang(piece) === "hi") u.lang = "hi-IN";
            u.rate = 0.95 * ({ slow: 0.88, natural: 1, fast: 1.12 })[speedOf()];   // calm, not rushed
            u.onstart = () => { if (token !== speakToken) return; started = true; diag.engine = "browser"; diag.playing = true; window.__frSpoke = (window.__frSpoke || 0) + 1; if (onStart) onStart(); setState("speaking"); capRun(u.rate); };
            u.onboundary = (e) => { if (e && e.name !== "sentence") capTo((e.charIndex || 0) + (e.charLength || 0), null, true); };
            u.onend = () => finish(token === speakToken ? "ok" : "stopped");
            u.onerror = (e) => {
              const err = e && e.error;
              window.__frSpeechErrors = (window.__frSpeechErrors || []).concat(err || "error");
              finish(token !== speakToken || err === "interrupted" || err === "canceled" ? "stopped" : "failed");
            };
            const noStart = setTimeout(() => { if (!started) { try { synth.cancel(); } catch (e) {} finish(token === speakToken ? "failed" : "stopped"); } }, 3000);
            const maxT = setTimeout(() => finish(token === speakToken ? "ok" : "stopped"), Math.min(60000, 4000 + piece.length * 110));
            try { if (synth.speaking || synth.pending) synth.cancel(); if (synth.paused) synth.resume(); synth.speak(u); } catch (e) { finish("failed"); }
          });
        }
        // Text as it streams in -> speakable segments: the first as soon as one sentence (>= 24 chars) is
        // complete, so the voice starts early; later ones in ~120+ char groups (fewer, more natural clips).
        function segmenter(onSeg) {
          let buf = "", n = 0;
          function cut(final) {
            for (;;) {
              const min = n === 0 ? 24 : 120, re = /[.!?।۔؟]+["')\\]]*(?=\\s)|\\n/g;
              let e = -1, last = -1, m;
              while ((m = re.exec(buf))) { const p = m.index + m[0].length; last = p; if (p >= min) { e = p; break; } }
              if (e < 0 && buf.length > 320 && last > 0) e = last;
              if (e < 0 && final && buf.trim()) e = buf.length;
              if (e < 0) return;
              const s = buf.slice(0, e).trim(); buf = buf.slice(e);
              if (plain(s)) { n++; onSeg(s); }
            }
          }
          return { feed(t) { buf += t; cut(false); }, end() { cut(true); } };
        }
        // Latency: time from the user's final words (or Send) to SARA's first audible sound.
        let turnT0 = 0;
        const latency = window.__frLatency = window.__frLatency || [];
        // A speaking turn. Segments are added while the reply is still streaming; each clip is fetched
        // as soon as its segment exists and played strictly in order. If the neural voice fails, the
        // browser's own voice carries on from that point. end() resolves true when everything was heard.
        function voiceSession(userTap) {
          const token = ++speakToken;
          const segs = [], clips = [];
          let ended = false, wake = null, started = false;
          const ping = () => { if (wake) { const w = wake; wake = null; w(); } };
          if (spkMute.getAttribute("aria-pressed") === "true" || (mode === "text" && !userTap) || !window.saraAudio.owns("friend")) {
            return { token, off: true, get started() { return false; }, add: (t) => { segs.push(t); },
                     end: () => { ended = true; revealAll(segs.join(" ")); return Promise.resolve(false); } };
          }
          if (userTap) unlockVoice();
          stopListening(true);                                     // never listen while speaking
          clearTimeout(rearmT);
          if (synth && (synth.speaking || synth.pending)) synth.cancel();
          if (voiceAudio && !voiceAudio.paused) { try { voiceAudio.pause(); } catch (e) {} }
          Object.assign(diag, { engine: "", tts_status: 0, bytes: 0, playing: false, seconds: 0, peak: 0, error: "", first_audio_ms: 0 });
          capBegin([]);
          if (state !== "speaking") { setState("thinking"); hintEl.textContent = "Getting SARA's voice ready…"; }
          music.duck(true);                                        // user's music drops under SARA's voice
          const markStart = () => {
            if (started) return; started = true;
            if (turnT0) { diag.first_audio_ms = Math.round(performance.now() - turnT0); latency.push(diag.first_audio_ms); turnT0 = 0; }
          };
          const done = (async () => {
            let outcome = "ok", engine = "neural", i = 0, neuralFail = "";
            const fb = () => voiceFor(segs.join(" "));
            for (;;) {
              if (token !== speakToken || !window.saraAudio.owns("friend")) { outcome = "stopped"; break; }
              if (i >= segs.length) { if (ended) break; await new Promise((r) => { wake = r; }); continue; }
              const seg = segs[i];
              if (engine === "neural") {
                let src = await clips[i], r;
                if (token !== speakToken) { outcome = "stopped"; break; }
                r = (src instanceof Blob || typeof src === "string") ? await playClip(src, i, token, markStart) : "tts";
                if (r === "failed" && typeof src === "string" && token === speakToken) {   // the streamed clip didn't start: fetch it whole once
                  src = await fetchClip(seg); r = src instanceof Blob ? await playClip(src, i, token, markStart) : "tts";
                }
                if (r === "ok") { capTo(Infinity, i); i++; if (i < segs.length) await new Promise((res) => setTimeout(res, 110)); continue; }   // a natural breath between sentences
                if (r === "stopped" || r === "blocked") { outcome = r; break; }
                neuralFail = r; if (src && src.fail) diag.error = "tts:" + src.fail;
                // Urdu script with no Urdu voice on the device: a different-language voice would read it wrongly.
                if (!synth || (scriptLang(seg) === "ur" && !fb())) { outcome = r; break; }
                engine = "browser"; window.__frFallback = (window.__frFallback || 0) + 1;
              }
              // Browser voice: everything that has arrived, in as few utterances as possible.
              const upto = segs.length;
              let r = "ok";
              for (const piece of chunks(segs.slice(i, upto).join(" "), 220)) { r = await sayBrowser(piece, fb(), token, markStart); if (r !== "ok") break; }
              if (r === "stopped") { outcome = "stopped"; break; }
              if (r !== "ok") { outcome = neuralFail === "tts" ? "tts+browser" : "silent"; break; }
              capTo(Infinity, upto - 1); i = upto;
            }
            if (token === speakToken) music.duck(false);
            revealAll(segs.join(" "));
            if (token !== speakToken) return false;                  // interrupted: whoever stopped us set the state
            setState("idle");
            if (outcome === "blocked") voiceError("blocked");
            else if (outcome === "tts+browser" || outcome === "tts") voiceError("tts", (diag.error || "").split(":")[1]);
            else if (outcome === "silent" || outcome === "failed") voiceError(diag.engine ? "silent" : "browser");
            return outcome === "ok";
          })();
          return {
            token, off: false, get started() { return started; },
            add(text) {
              const t = plain(text); if (!t || ended) return;
              const i = segs.length; segs.push(t); capAdd(t);
              clips.push(i === 0 && canStreamClip ? Promise.resolve(ttsUrl(t, true)) : fetchClip(t));
              ping();
            },
            end() { ended = true; ping(); return done; },
          };
        }
        // Speak a complete text (replies to tools / memory, Replay, voice test).
        function speak(text, userTap) {
          const s = voiceSession(userTap);
          const g = segmenter((seg) => s.add(seg));
          g.feed(String(text || "").slice(0, 2800)); g.end();
          return s.end();
        }
        function stopSpeaking() {
          speakToken++;
          if (synth) { try { synth.cancel(); } catch (e) {} }
          clipFetches.forEach((c) => { try { c.abort(); } catch (e) {} }); clipFetches.clear();
          if (voiceAudio) { try { voiceAudio.pause(); voiceAudio.removeAttribute("src"); } catch (e) {} }
          capStop(); music.duck(false);
          if (state === "speaking" || (state === "thinking" && hintEl.textContent.startsWith("Getting SARA"))) setState("idle");
        }

        // ---- SARA Friend music ------------------------------------------------------
        // Authorized, keyless sources only (server: /friend/music/search): Apple Music's official
        // 30-second previews and Audius full tracks uploaded by the artists. One <audio> element of
        // its own, separate from SARA's voice. Playback is claimed only after the element reports
        // "playing". While the mic listens the music pauses (so lyrics are never heard as commands);
        // while SARA speaks it drops to a low volume (iOS ignores element volume: it pauses instead).
        // A user's own pause / stop is never undone automatically.
        const music = (() => {
          const el = new Audio(); el.preload = "auto"; window.__frMusicEl = el;
          const card = $("frMusic"), artEl = $("frMuArt"), titleEl = $("frMuTitle"), artistEl = $("frMuArtist"), srcEl = $("frMuSrc");
          const playBtn = $("frMuPlay"), seek = $("frMuSeek"), curEl = $("frMuCur"), durEl = $("frMuDur"), qEl = $("frMuQ");
          const volEl = $("frMuVol"), shufBtn = $("frMuShuf"), repBtn = $("frMuRep"), moreBtn = $("frMuMore"), xEl = $("frMuX");
          const ios = /iPhone|iPad|iPod/i.test(navigator.userAgent) || (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
          const diagM = window.__frMusicDiag = { started: 0, failed: 0, last: "", source: "", kind: "" };
          let queue = [], idx = -1, cur = null, vol = Math.min(1, Math.max(0.05, +(store("saraFriendMusicVol") || "0.8") || 0.8));
          let userPaused = false, ducked = false, shuffle = false, repeat = "off", lastReq = { query: "", mood: "" };
          let offer = "", previewNoted = false, unlockedM = false, seeking = false, gen = 0;
          const holds = new Set(); let heldPlaying = false;
          const prefs = sget(sessionStorage, "saraFriendMusicPrefs", { moods: [], artists: [] });
          const disliked = new Set();
          const playing = () => !!cur && !el.paused && !el.ended;
          const fmt = (s) => { s = Math.max(0, Math.floor(s || 0)); return Math.floor(s / 60) + ":" + String(s % 60).padStart(2, "0"); };
          function applyVol() { try { el.volume = Math.max(0, Math.min(1, ducked && !ios ? vol * 0.18 : vol)); } catch (e) {} }
          applyVol();
          function unlock() {                     // inside a tap: lets later voice commands start music on phones
            if (unlockedM || cur) return; unlockedM = true;
            try { el.src = silentUrl; el.muted = true; const p = el.play(); if (p && p.then) p.then(() => { el.pause(); el.muted = false; }).catch(() => { el.muted = false; }); } catch (e) {}
          }
          function stopOthers() {                 // one music source at a time
            try { if (window.radioBox && window.radioPlaying) window.radioBox.stop(); } catch (e) {}
            try { if (window.quranBox && window.quranBox.playing) window.quranBox.stop(); } catch (e) {}
            try { if (typeof mediaPlayer !== "undefined" && mediaPlayer.playing) mediaPlayer.stop(); } catch (e) {}
          }
          function hold(reason) {
            if (!cur) return;
            if (!holds.size) heldPlaying = playing();
            holds.add(reason);
            if (heldPlaying && !el.paused) { try { el.pause(); } catch (e) {} }
          }
          function release(reason) {
            if (!holds.delete(reason) || holds.size) return;
            const resume = heldPlaying && cur && !userPaused; heldPlaying = false;
            if (resume) { const p = el.play(); if (p && p.catch) p.catch(() => {}); }
          }
          function clearHolds() { holds.clear(); heldPlaying = false; }
          function duck(on) {
            on = !!on; if (on === ducked) return; ducked = on;
            if (ios) { if (on) hold("voice"); else release("voice"); } else applyVol();
          }
          function savePrefs() { sset(sessionStorage, "saraFriendMusicPrefs", prefs); }
          async function search(req) {
            const q = new URLSearchParams({ q: req.query || "", mood: req.mood || "", limit: "15" });
            try { const r = await fetch("/friend/music/search?" + q); const j = await r.json(); return j && j.ok && Array.isArray(j.tracks) ? j.tracks : []; }
            catch (e) { return []; }
          }
          // Resolves true once sound is really playing.
          function startTrack(t, my) {
            return new Promise((resolve) => {
              let done = false;
              const fin = (v) => { if (done) return; done = true; clearTimeout(timer); el.removeEventListener("playing", ok); el.removeEventListener("error", bad); resolve(v && my === gen); };
              const ok = () => fin(true), bad = () => { diagM.last = "media_error"; fin(false); };
              const timer = setTimeout(() => { diagM.last = "timeout"; fin(false); }, 10000);
              el.addEventListener("playing", ok); el.addEventListener("error", bad);
              cur = t; el.muted = false; applyVol(); paint();
              el.src = t.url;
              const p = el.play();
              if (p && p.catch) p.catch((e) => { diagM.last = (e && e.name) || "play"; fin(false); });
            });
          }
          async function playIndex(i) {
            const my = ++gen;
            clearHolds(); userPaused = false; stopOthers();
            for (let tries = 0; i >= 0 && i < queue.length && tries < 4; tries++, i++) {
              if (disliked.has(queue[i].id)) { tries--; continue; }
              idx = i;
              const ok = await startTrack(queue[i], my);
              if (my !== gen) return null;
              if (ok) { diagM.started++; diagM.source = cur.source; diagM.kind = cur.kind; paint(); return cur; }
              diagM.failed++;
              if (diagM.last === "NotAllowedError") { paint(); return { blocked: true }; }
            }
            if (!playing()) { cur = null; try { el.removeAttribute("src"); el.load(); } catch (e) {} }
            paint(); return null;
          }
          async function play(req) {
            lastReq = { query: String(req.query || ""), mood: String(req.mood || "") };
            // "Koi accha sa gana": what they liked earlier in this conversation.
            if (!lastReq.query && !lastReq.mood) { if (prefs.artists[0]) lastReq.query = prefs.artists[0]; else if (prefs.moods[0]) lastReq.mood = prefs.moods[0]; }
            if (lastReq.query && !prefs.artists.includes(lastReq.query)) prefs.artists.unshift(lastReq.query);
            if (lastReq.mood && !prefs.moods.includes(lastReq.mood)) prefs.moods.unshift(lastReq.mood);
            prefs.artists = prefs.artists.slice(0, 5); prefs.moods = prefs.moods.slice(0, 5); savePrefs();
            const tracks = await search(lastReq);
            if (!tracks.length) return null;
            queue = tracks; idx = -1;
            if (shuffle) shuffleFrom(1);
            return playIndex(0);
          }
          function shuffleFrom(k) { for (let i = queue.length - 1; i > k; i--) { const j = k + Math.floor(Math.random() * (i - k + 1)); [queue[i], queue[j]] = [queue[j], queue[i]]; } }
          async function next() {
            if (idx + 1 < queue.length) return playIndex(idx + 1);
            const seen = new Set(queue.map((t) => t.id));
            const more = (await search(lastReq)).filter((t) => !seen.has(t.id));
            if (more.length) { queue = queue.concat(more); return playIndex(idx + 1); }
            if (repeat === "all" && queue.length) return playIndex(0);
            return null;
          }
          function prev() {
            if (cur && el.currentTime > 5) { el.currentTime = 0; clearHolds(); userPaused = false; const p = el.play(); if (p && p.catch) p.catch(() => {}); return Promise.resolve(cur); }
            return playIndex(Math.max(0, idx - 1));
          }
          function pause() { userPaused = true; clearHolds(); try { el.pause(); } catch (e) {} paint(); }
          function resume() {
            if (!cur) return play(lastReq);
            userPaused = false; clearHolds(); stopOthers();
            return new Promise((resolve) => {
              if (playing()) return resolve(cur);
              let done = false; const fin = (v) => { if (done) return; done = true; clearTimeout(t); el.removeEventListener("playing", ok); resolve(v); };
              const ok = () => fin(cur); const t = setTimeout(() => fin(null), 6000);
              el.addEventListener("playing", ok);
              const p = el.play(); if (p && p.catch) p.catch((e) => { diagM.last = (e && e.name) || "play"; fin(diagM.last === "NotAllowedError" ? { blocked: true } : null); });
            });
          }
          function stop() {
            gen++; clearHolds(); userPaused = false; cur = null; queue = []; idx = -1;
            try { el.pause(); el.removeAttribute("src"); el.load(); } catch (e) {}
            paint();
          }
          function setVolume(v) { vol = Math.min(1, Math.max(0.05, v)); store("saraFriendMusicVol", String(vol)); applyVol(); paint(); }
          el.addEventListener("ended", () => {
            if (!cur) return;
            if (repeat === "one") { el.currentTime = 0; const p = el.play(); if (p && p.catch) p.catch(() => {}); return; }
            next().then((t) => { if (!t) paint(); });
          });
          el.addEventListener("play", paint); el.addEventListener("pause", paint);
          el.addEventListener("timeupdate", () => {
            if (!cur || seeking) return;
            const d = isFinite(el.duration) && el.duration > 0 ? el.duration : (cur.duration || 0);
            seek.value = d ? String(Math.round((el.currentTime / d) * 1000)) : "0";
            curEl.textContent = fmt(el.currentTime); durEl.textContent = fmt(d);
          });
          // ---- now-playing card
          const shortArtist = (a) => String(a || "").split(/,|&| and /)[0].trim();
          function paint() {
            const on = !!cur;
            card.hidden = !on; win.classList.toggle("fr-music-on", on);
            if (!on) { xEl.hidden = true; moreBtn.setAttribute("aria-expanded", "false"); return; }
            titleEl.textContent = cur.title; titleEl.title = cur.title + (cur.album ? " · " + cur.album : "");
            artistEl.textContent = cur.artist;
            if (artEl.dataset.src !== cur.artwork) { artEl.dataset.src = cur.artwork || ""; artEl.hidden = !cur.artwork; if (cur.artwork) artEl.src = cur.artwork; }
            srcEl.textContent = cur.kind === "preview" ? cur.source + " · 30s preview ↗" : cur.source + " · full track ↗";
            srcEl.href = cur.link || "#"; srcEl.hidden = !cur.link;
            const isPlaying = playing();
            playBtn.setAttribute("aria-label", isPlaying ? "Pause music" : "Play music"); playBtn.dataset.on = isPlaying ? "1" : "0";
            card.dataset.playing = isPlaying ? "1" : "0";
            shufBtn.setAttribute("aria-pressed", String(shuffle)); repBtn.setAttribute("aria-pressed", String(repeat !== "off"));
            repBtn.title = repeat === "one" ? "Repeat: this song" : repeat === "all" ? "Repeat: whole queue" : "Repeat: off";
            volEl.value = String(Math.round(vol * 100)); volEl.disabled = ios; volEl.title = ios ? "Use the phone's volume buttons" : "Volume";
            qEl.textContent = "";
            queue.forEach((t, i) => {
              const li = document.createElement("li"); const b = document.createElement("button"); b.type = "button";
              b.textContent = t.title + " · " + shortArtist(t.artist); if (i === idx) { b.setAttribute("aria-current", "true"); li.className = "cur"; }
              b.addEventListener("click", () => { unlock(); playIndex(i); }); li.append(b); qEl.append(li);
            });
            if ("mediaSession" in navigator) {
              try {
                navigator.mediaSession.metadata = new MediaMetadata({ title: cur.title, artist: cur.artist, album: cur.album || "SARA Friend",
                  artwork: cur.artwork ? [{ src: cur.artwork, sizes: "300x300" }] : [] });
              } catch (e) {}
            }
          }
          if ("mediaSession" in navigator) {
            const h = { play: () => resume(), pause: () => pause(), nexttrack: () => next(), previoustrack: () => prev(), stop: () => stop() };
            Object.entries(h).forEach(([k, fn]) => { try { navigator.mediaSession.setActionHandler(k, fn); } catch (e) {} });
          }
          playBtn.addEventListener("click", () => { unlock(); if (playing()) pause(); else resume(); });
          $("frMuNext").addEventListener("click", () => next());
          $("frMuPrev").addEventListener("click", () => prev());
          $("frMuStop").addEventListener("click", () => stop());
          moreBtn.addEventListener("click", () => { const open = xEl.hidden; xEl.hidden = !open; moreBtn.setAttribute("aria-expanded", String(open)); });
          shufBtn.addEventListener("click", () => { shuffle = !shuffle; if (shuffle) shuffleFrom(idx + 1); paint(); });
          repBtn.addEventListener("click", () => { repeat = repeat === "off" ? "one" : repeat === "one" ? "all" : "off"; paint(); });
          volEl.addEventListener("input", () => setVolume(+volEl.value / 100));
          seek.addEventListener("input", () => { seeking = true; });
          seek.addEventListener("change", () => {
            seeking = false; const d = isFinite(el.duration) ? el.duration : 0;
            if (d) el.currentTime = (+seek.value / 1000) * d;
          });
          artEl.addEventListener("error", () => { artEl.hidden = true; });
          // ---- voice commands (deterministic, from /friend/chat): reply text is spoken only after the fact
          async function command(a, L) {
            const T = (hi, en, ur) => (L === "ur" ? (ur || hi) : L === "hi" ? hi : en);
            const blocked = () => T("Browser ne gaana shuru karne se roka. Neeche play button dabaiye.", "Your browser blocked the music from starting. Tap the play button below.", "براؤزر نے گانا روک دیا۔ نیچے پلے کا بٹن دبائیں۔");
            const nothing = () => T("Abhi koi gaana nahi chal raha.", "Nothing is playing right now.", "ابھی کوئی گانا نہیں چل رہا۔");
            const intro = (t, lead) => {
              let s = L === "ur" ? `${lead || "لیجیے،"} ${shortArtist(t.artist)} کا ${t.title}۔`
                : L === "hi" ? `${lead || "Lijiye,"} ${shortArtist(t.artist)} ka "${t.title}".` : `${lead || "Here's"} "${t.title}" by ${shortArtist(t.artist)}.`;
              if (t.kind === "preview" && !previewNoted) {
                previewNoted = true;
                s += " " + T("Yeh Apple Music ka 30 second ka official preview hai; poora gaana link par hai.",
                             "It's Apple Music's 30-second official preview; the full song is on the link.",
                             "یہ ایپل میوزک کا تیس سیکنڈ کا پریویو ہے، پورا گانا لنک پر ہے۔");
              }
              return s;
            };
            const failMsg = () => T("Yeh gaana abhi chal nahi paaya. Koi aur try karein?", "That track wouldn't play right now. Shall I try another?", "یہ گانا ابھی نہیں چل سکا۔");
            switch (a.op) {
              case "play": {
                offer = "";
                setState("thinking"); typing(true);
                const t = await play({ query: a.query, mood: a.mood });
                typing(false);
                if (t && t.blocked) return blocked();
                if (!t) return a.query ? T(`"${a.query}" ka koi chalne wala gaana nahi mila. Koi aur naam bataiye?`, `I couldn't find a playable track for "${a.query}". Want to try another name?`, `"${a.query}" کا کوئی گانا نہیں ملا۔ کوئی اور نام بتائیں؟`)
                  : T("Abhi music source se jud nahi pa rahi. Thodi der baad try karein.", "I can't reach the music source right now. Please try again shortly.", "ابھی میوزک سے رابطہ نہیں ہو پا رہا۔ تھوڑی دیر بعد کوشش کریں۔");
                return intro(t, a.accepted ? T("Accha, chalo sunte hain.", "Okay, let's listen:", "اچھا، چلیں سنتے ہیں۔") + (L === "en" ? "" : "") : "");
              }
              case "pause": if (!cur) return nothing(); pause(); return T("Theek hai, gaana rok diya.", "Paused.", "ٹھیک ہے، گانا روک دیا۔");
              case "resume": {
                const t = await resume();
                if (t && t.blocked) return blocked();
                if (!t) return cur ? failMsg() : T("Kaunsa gaana chalaun? Koi naam ya mood bataiye.", "What should I play? Tell me a song, artist or mood.", "کون سا گانا چلاؤں؟");
                return T("Lijiye, wapas chalu.", "And we're back.", "لیجیے، دوبارہ چل رہا ہے۔");
              }
              case "stop": if (!cur) return nothing(); stop(); return T("Gaana band kar diya.", "Music stopped.", "گانا بند کر دیا۔");
              case "next": {
                if (!cur && !queue.length) return play({}).then((t) => (t && !t.blocked ? intro(t) : t ? blocked() : failMsg()));
                if (a.dislike && cur) disliked.add(cur.id);
                const t = await next();
                if (t && t.blocked) return blocked();
                return t ? intro(t, a.dislike ? T("Koi baat nahi, yeh suniye:", "No problem, try this one:", "کوئی بات نہیں، یہ سنیے:") : "") : T("Queue khatam ho gayi.", "That's the end of the queue.", "فہرست ختم ہو گئی۔");
              }
              case "prev": { if (!cur) return nothing(); const t = await prev(); return t && !t.blocked ? intro(t) : failMsg(); }
              case "volume": {
                if (!cur) return nothing();
                if (ios) return T("iPhone par volume phone ke buttons se badaliye.", "On iPhone, please use the phone's volume buttons.", "آئی فون پر فون کے بٹن سے آواز بدلیں۔");
                setVolume(vol + (a.dir === "up" ? 1 : -1) * (a.step || 0.2));
                return T(`Volume ${Math.round(vol * 100)} percent kar diya.`, `Volume set to ${Math.round(vol * 100)} percent.`, `آواز ${Math.round(vol * 100)} فیصد کر دی۔`);
              }
              case "shuffle": shuffle = !!a.on; if (shuffle) shuffleFrom(idx + 1); paint(); return a.on ? T("Shuffle on.", "Shuffle is on.", "شفل آن۔") : T("Shuffle off.", "Shuffle is off.", "شفل آف۔");
              case "repeat": repeat = a.on ? "one" : "off"; paint(); return a.on ? T("Yeh gaana repeat par hai.", "This song is on repeat.", "یہ گانا ریپیٹ پر ہے۔") : T("Repeat band.", "Repeat is off.", "ریپیٹ بند۔");
              case "info": return cur ? T(`Yeh ${shortArtist(cur.artist)} ka "${cur.title}" hai.`, `This is "${cur.title}" by ${shortArtist(cur.artist)}.`, `یہ ${shortArtist(cur.artist)} کا ${cur.title} ہے۔`) : nothing();
            }
            return "";
          }
          return {
            command, stop, duck, unlock,
            holdMic: () => hold("mic"), releaseMic: () => release("mic"),
            setOffer: (m) => { offer = m || ""; },
            context: () => ({ active: !!cur, playing: playing(), offer }),
            get playing() { return playing() || (holds.has("mic") && heldPlaying && !userPaused); },
            get current() { return cur; }, get queue() { return queue.slice(); },
            get volume() { return vol; }, get ducked() { return ducked; }, get userPaused() { return userPaused; },
          };
        })();
        window.__frMusic = music;

        // ---- speech input (one utterance per turn; hands-free re-arms after SARA finishes)
        // Browser speech recognition hears ONE language at a time (no reliable auto-detect). Manual
        // setting wins; in Auto the mic follows the conversation's current language, and saying
        // "English mein baat karo" / "speak Hindi" switches it for the next turn.
        const recLang = () => {
          const l = lang !== "auto" ? lang : turnLang;
          if (l === "en") return "en-IN";
          if (l === "ur" || l === "roman_ur") return "ur-PK";
          if (l === "hi" || l === "hinglish") return "hi-IN";
          return (document.getElementById("langSelect") || {}).value || "hi-IN";
        };
        // The dashboard assistant is suspended by the audio session while Friend owns
        // it, so Friend no longer pauses / resumes SARA's mic itself.
        function pauseMainMic() { claimAudio(); }
        function releaseMainMic() {}
        function armIdle() {
          clearTimeout(idleTimer);
          if (handsFree) idleTimer = setTimeout(() => { setHands(false); push("sara", lang === "en" ? "I stopped listening because it was quiet. Tap the mic when you want to talk." : "Kaafi der se awaaz nahi aayi, isliye sunna band kar diya. Baat karni ho to mic dabaiye."); }, (cfg.idle_seconds || 60) * 1000);
        }
        function listen() {
          if (micMute.getAttribute("aria-pressed") === "true") { hintEl.textContent = "Microphone is muted"; return false; }
          if (!SR) { push("sara", "Voice input isn't supported in this browser. You can type instead. · Is browser mein voice nahi chalta, aap likh kar baat kar sakte hain.", { err: true }); setHands(false); return false; }
          if (recBusy) return true;
          if (!isActive()) return false;
          pauseMainMic();
          if (!window.saraAudio.owns("friend")) return false;
          stopSpeaking();
          music.holdMic();                         // the mic must never hear the music as a command
          let said = "", gotFinal = false, handled = false, stableT = null;
          let r0; try { r0 = rec = new SR(); } catch (e) { music.releaseMic(); return false; }
          // Act on the final words at once (no waiting for the recognizer to wind down); a second
          // final / onend for the same utterance is ignored, so one utterance is one reply.
          const finish = (text) => {
            if (handled) return; handled = true; clearTimeout(stableT);
            turnT0 = performance.now();
            try { r0.abort(); } catch (e) {}
            if (state === "listening") setState("idle");
            silent = 0; armIdle(); send(text, { voice: true });
          };
          rec.lang = recLang(); rec.interimResults = true; rec.maxAlternatives = 1; rec.continuous = false;
          rec.onresult = (e) => {
            if (handled) return;
            let interim = "";
            for (let i = e.resultIndex; i < e.results.length; i++) {
              const r = e.results[i];
              if (r.isFinal) { said += r[0].transcript; gotFinal = true; } else interim += r[0].transcript;
            }
            input.placeholder = interim || said || "…";
            caption("user", (said + " " + interim).trim() || "…");
            if (gotFinal && said.trim() && !interim.trim()) { finish(said.trim()); return; }
            // Some phones are slow to finalise: words unchanged for 1.4 s count as final.
            clearTimeout(stableT);
            const cand = (said + " " + interim).trim();
            if (cand.split(/\\s+/).length >= 2) stableT = setTimeout(() => { if (!handled && rec === r0) finish(cand); }, 1400);
          };
          rec.onerror = (e) => {
            if (e.error === "not-allowed" || e.error === "service-not-allowed") {
              setHands(false);
              push("sara", "Microphone permission is off. Allow the mic for this site, or type your message. · Mic ki permission band hai; site ko mic allow karein ya likh kar baat karein.", { err: true });
            } else if (e.error === "network") {
              push("sara", "The browser's speech service is offline. Please type for now. · Speech service abhi uplabdh nahi, likh kar baat karein.", { err: true });
              setHands(false);
            } else if (e.error === "audio-capture") {
              push("sara", "No microphone found. You can type instead.", { err: true }); setHands(false);
            }
          };
          rec.onend = () => {
            clearTimeout(stableT);
            if (rec === r0) { recBusy = false; rec = null; }
            input.placeholder = "Message SARA…";
            if (handled) return;
            if (state === "listening") setState("idle");
            const text = said.trim();
            if (gotFinal && text) { finish(text); return; }
            music.releaseMic();
            if (handsFree && ++silent < 3 && !music.playing) { const tok = window.saraAudio.epoch; clearTimeout(rearmT); rearmT = setTimeout(() => { if (handsFree && state === "idle" && window.saraAudio.valid("friend", tok)) listen(); }, 350); }
            else if (!handsFree) releaseMainMic();
          };
          try { rec.start(); recBusy = true; setState("listening"); return true; }
          catch (e) { recBusy = false; music.releaseMic(); return false; }
        }
        function stopListening(quiet) { if (rec) { try { quiet ? rec.abort() : rec.stop(); } catch (e) {} } }
        function setHands(on) {
          handsFree = !!on; handsBtn.setAttribute("aria-pressed", String(handsFree));
          if (handsFree) { silent = 0; armIdle(); if (state === "idle") listen(); }
          else { clearTimeout(idleTimer); if (state === "listening") stopListening(true); }
          setState(state);
        }
        function stopConversation() {
          convo++; clearTimeout(rearmT);                 // a reply still on its way must never speak later
          setHands(false); stopListening(true); stopSpeaking(); typing(false);
          music.releaseMic(); setState("idle"); releaseMainMic();
        }
        function interruptOrTalk() {
          if (state === "speaking") { stopSpeaking(); listen(); return; }   // interrupt SARA
          if (state === "listening") { stopListening(false); return; }
          listen();
        }

        // ---- sending
        const QUICK = {
          story: ["Ek chhoti si dilchasp kahani sunao", "Tell me a short, fun story"],
          music: ["Koi accha sa gana chalao", "Play some good music"],
          joke: ["Koi funny joke sunao", "Tell me a funny joke"],
          shayari: ["Kuch original shayari sunao", "Share some original poetry"],
          travel: ["Weekend trip ke liye koi achhi jagah batao", "Suggest a good place for a weekend trip"],
          game: ["Chalo ek game khelte hain", "Let's play a word game"],
        };
        const REMEMBER = /^(?:sara[, ]+)?(?:yaad rakhna(?: ki)?|yaad rakho(?: ki)?|remember(?: that)?|याद रखना(?: कि)?|یاد رکھنا(?: کہ)?)\\s+(.{3,200})$/i;
        let lastSent = { text: "", t: 0 };
        async function send(text, opts) {
          opts = opts || {};
          text = String(text || "").trim();
          if (!text) return;
          const now = Date.now();
          if (opts.voice && text === lastSent.text && now - lastSent.t < 1200) return;   // one spoken utterance, one reply
          lastSent = { text, t: now };
          push("user", text, opts.voice ? { spoken: true } : null);
          lastSpoken = opts.voice ? text : "";
          const fix = $("frCapFix"); if (fix) fix.hidden = !opts.voice;
          const m = REMEMBER.exec(text);
          if (m) {
            const r = addMemory(m[1]);
            const reply = r === "ok" ? (scriptLang(text) === "en" && lang !== "hi" ? "Got it, I'll remember that." : "Theek hai, yaad rakh liya.")
              : r === "sensitive" ? "Main passwords, PIN, keys ya exact location yaad nahi rakhti. · I don't store passwords, PINs, keys or exact locations."
              : "Memory band hai. Settings mein memory on karein. · Memory is off; turn it on in settings.";
            push("sara", reply, { voiced: (opts.voice || handsFree) && willSpeak() }); if (opts.voice || handsFree) await afterReply(reply); return;
          }
          // Camera commands are handled right here, in the browser.
          const camOp = window.saraCam && window.saraCam.intent(text);
          if (camOp) { await runAction({ type: "camera", op: camOp }, text); return; }
          if (pendingTool === "weather" && !/mausam|weather|मौसम|موسم/i.test(text)) text = text + " ka mausam kaisa hai";
          pendingTool = null;
          if (!turnT0) turnT0 = performance.now();
          const mine = convo;
          setState("thinking"); typing(true);
          let j = null, spk = null, seg = null, full = "", liveEl = null;
          const body = JSON.stringify({ message: text, lang, prev_lang: turnLang, voice: store("saraFriendNeural") || "", input: opts.voice ? "voice" : "text", memories: loadMem(), camera: !!(window.saraCam && window.saraCam.isOpen), music: music.context(),
            history: log.slice(0, -1).slice(-(cfg.max_history_turns || 12) * 2).map(x => ({ role: x.role === "user" ? "user" : "model", text: x.text })) });
          try {
            // Streamed: SARA starts speaking at the first complete sentence while Gemini is still writing.
            const res = await fetch("/friend/chat/stream", { method: "POST", headers: { "Content-Type": "application/json" }, body });
            const ct = res.headers.get("content-type") || "";
            if (!ct.includes("ndjson") || !res.body || !window.TextDecoder) j = await res.json().catch(() => null);
            else {
              const rd = res.body.getReader(), dec = new TextDecoder();
              let rest = "";
              for (;;) {
                const { value, done } = await rd.read();
                if (value) rest += dec.decode(value, { stream: true });
                let nl;
                while ((nl = rest.indexOf("\\n")) >= 0) {
                  const line = rest.slice(0, nl).trim(); rest = rest.slice(nl + 1);
                  let ev = null; try { ev = line ? JSON.parse(line) : null; } catch (e) { ev = null; }
                  if (!ev) continue;
                  if (ev.t === "meta") { if (mine === convo) setTurn(ev.turn); continue; }
                  if (ev.t === "done") { j = ev; continue; }
                  if (ev.t !== "delta" || mine !== convo) continue;
                  full += ev.text || "";
                  if (!spk && willSpeak() && window.saraAudio.owns("friend")) { spk = voiceSession(false); seg = segmenter((x) => spk.add(x)); }
                  if (seg) seg.feed(ev.text || "");
                  else if (mode === "text") {                       // Text mode: the words appear as they arrive
                    typing(false);
                    if (!liveEl) { liveEl = bubble({ role: "sara", text: "", t: Date.now() }); msgs.append(liveEl); }
                    liveEl.querySelector(".fr-bubble").textContent = full; msgs.scrollTop = msgs.scrollHeight;
                  }
                }
                if (done) break;
              }
            }
          } catch (e) { j = j || null; }
          if (!j && full) j = { ok: true, status: "ok", text: full };       // the line dropped after the words arrived
          if (liveEl) { liveEl.remove(); liveEl = null; }
          if (mine !== convo) { if (j && j.text && j.status !== "action") push("sara", j.text, { err: !j.ok }); return; }   // closed meanwhile: show, never speak
          typing(false);
          if (!j) { if (spk) stopSpeaking(); setState("idle"); push("sara", lang === "en" ? "I can't reach the server. Check your internet and try again." : "Server se jud nahi pa rahi. Internet check karke phir try karein.", { err: true }); music.releaseMic(); return; }
          if (j.turn) setTurn(j.turn);
          if (j.status === "action" && j.action) { await runAction(j.action, text); return; }
          const actions = (j.suggest || []).map(s => ({ label: s.label, action: s }));
          music.setOffer(j.ok ? j.music_offer || "" : "");
          const replyText = j.ok ? (j.text || full || "…") : (j.text || "…");
          if (spk && !j.ok) { stopSpeaking(); spk = null; }
          push("sara", replyText, { err: !j.ok, actions, voiced: !!j.ok && willSpeak(), live: !!(spk && spk.started) });
          if (spk) seg.end();
          await afterReply(replyText, !j.ok, spk);
        }
        async function afterReply(text, isErr, session) {
          const mine = convo;
          if (text && !isErr) {
            if (window.saraCam && window.saraCam.isOpen) document.getElementById("cwCaption") && (document.getElementById("cwCaption").textContent = text, document.getElementById("cwCaption").hidden = false);
            await (session ? session.end() : speak(text));
          } else if (session) session.end();
          if (mine !== convo) return;                    // Friend was closed while SARA spoke
          if (state === "speaking" || state === "listening") return;   // the user interrupted: their action owns the state
          music.releaseMic();                            // the turn is over: music the mic paused plays on
          setState("idle");
          if (handsFree && music.playing) {              // over music the mic would hear the lyrics: tap to talk
            hintEl.textContent = lang === "en" ? "Music is playing · tap the mic to talk" : "Gaana chal raha hai · baat karne ke liye mic dabaiye";
            return;
          }
          // Listen again only after speech has fully ended, and only in Hands-free mode.
          // 600 ms: the room's echo of SARA's last word has died away before the mic opens.
          if (handsFree) { const tok = window.saraAudio.epoch; clearTimeout(rearmT); rearmT = setTimeout(() => { if (handsFree && state === "idle" && convo === mine && window.saraAudio.valid("friend", tok)) listen(); }, 600); }
          else releaseMainMic();
        }
        // Run an allowlisted action with SARA's existing tools.
        async function runAction(a, text) {
          if (!a) return;
          const hi = scriptLang(text) === "hi" || (lang !== "en" && /\\b(karo|kholo|chalao|sunao|dikhao|batao|hai)\\b/i.test(text || ""));
          const reply = async (t, extra) => { push("sara", t, Object.assign({ voiced: willSpeak() }, extra)); await afterReply(t); };
          const askFirst = (q) => new Promise((resolve) => {
            const box = $("frConfirm"); $("frConfirmText").textContent = q; box.hidden = false;
            win.style.zIndex = String(++toolWin.z);          // a tool window opened earlier must not cover the question
            $("frYes").focus({ preventScroll: true });
            const done = (v) => { box.hidden = true; $("frYes").onclick = $("frNo").onclick = null; resolve(v); };
            $("frYes").onclick = () => done(true); $("frNo").onclick = () => done(false);
          });
          const tap = (id) => { const b = document.getElementById(id); if (b) b.click(); };
          if (a.type === "music") {
            const L = scriptLang(text) === "ur" || lang === "ur" ? "ur" : (hi || /\\b(gana|gaana|gane|gaane|band|agla|roko|kam|badhao|wapas|pichla|lagao|bajao|chalao|haan)\\b/i.test(text || "")) && lang !== "en" ? "hi" : "en";
            const t = await music.command(a, L);
            typing(false);
            if (t) await reply(t); else { setState("idle"); music.releaseMic(); }
            return;
          }
          if ((a.type === "open" && (a.app === "radio" || a.app === "quran")) || (a.type === "run" && /radio|रेडियो|ریڈیو/i.test(a.text || text || ""))) music.stop();
          if (a.type === "camera") {
            setState("thinking");
            if (a.op === "open") push("sara", hi ? "Camera khol rahi hoon…" : "Opening the camera…");
            const t = await window.saraCam.command(a.op, text, { lang });
            if (t) await reply(t); else setState("idle");
            return;
          }
          if (a.type === "open") {
            if (a.app === "maps") { if (window.mapsBox) window.mapsBox.open(); return reply(hi ? "Maps khol diya. Kahan chalna hai?" : "Maps is open. Where would you like to go?"); }
            if (a.confirm && !(await askFirst(hi ? "Notebook kholkar note likhein?" : "Open the Notebook to write a note?"))) return reply(hi ? "Theek hai, rehne dete hain." : "Okay, I won't.");
            const ids = { quran: "quranBtn", radio: "radioBtn", notes: "noteBtn", calc: "calcBtn", skills: "skillsBtn" };
            tap(ids[a.app]);
            const names = { quran: "Quran", radio: "Radio", notes: "Notebook", calc: "Calculator", skills: "Skills" };
            return reply(hi ? names[a.app] + " khol diya." : "Opened " + names[a.app] + ".");
          }
          if (a.type === "maps" && a.action === "search" && a.google_url) {
            return reply(hi ? "Yeh rahi aas-paas ki jagahein Google Maps par:" : "Here are places near you on Google Maps:", { actions: [{ label: "Open Google Maps ↗", url: a.google_url }] });
          }
          if (a.type === "maps" || a.type === "run") {
            if (a.confirm && !(await askFirst(hi ? "Yeh kaam karun?" : "Shall I do that?"))) return reply(hi ? "Theek hai." : "Okay.");
            setState("thinking"); typing(true);
            let data = null;
            try {
              const q = new URLSearchParams({ text: a.type === "maps" ? text : (a.text || text), in_page: "true", allow_ai: "false",
                                              reply_lang: lang === "en" ? "en" : lang === "hi" || hi ? "hi" : "auto" });
              const res = await fetch("/run?" + q.toString(), { method: "POST" });
              data = await res.json();
            } catch (e) { data = null; }
            typing(false);
            if (!data) return reply(hi ? "Yeh kaam abhi nahi ho paya." : "That didn't work right now.", { err: true });
            if (String(data.kind || "").startsWith("map_") && window.mapsBox) window.mapsBox.handle(data);
            if (data.kind === "radio" && window.radioBox) { const r = data.data || {}; if (r.action === "stop") window.radioBox.stop(); else window.radioBox.open(); }
            if (a.tool === "weather" && /शहर|which city|kaun se shahar/i.test(data.message || "")) pendingTool = "weather";
            return reply(String(data.message || "").slice(0, 2000));
          }
        }

        // ---- wiring
        async function onOpen() {
          claimAudio();
          try { fetch("/friend/warm", { method: "POST" }).catch(() => {}); } catch (e) {}   // opens Gemini's connection before the first message
          setMode("voice");                               // Friend always opens voice-first
          paintCaptions();
          capBox.hidden = true; win.classList.remove("fr-hist"); histBtn.setAttribute("aria-expanded", "false");
          setState("idle");
          renderAll(); renderMem(); voicesUi();
          $("frLang").value = lang;
          try { cfg = Object.assign(cfg, await (await fetch("/friend/config")).json()); } catch (e) {}
          $("frModelNote").textContent = cfg.enabled
            ? "AI: Google Gemini (" + (cfg.model || "") + ", free tier). Limit: " + (cfg.daily_limit || "no") + " messages/day on this server."
            : "Gemini isn't configured on this server yet (GEMINI_API_KEY). Tools and camera still work.";
          $("frSub").textContent = cfg.enabled ? "AI friend" : "AI friend · setup needed";
          paintOnline();
          if (!window.matchMedia("(pointer: coarse)").matches) setTimeout(() => input.focus({ preventScroll: true }), 50);
        }
        function voicesUi() {
          const sel = $("frVoice"), cur = store("saraFriendVoice") || "";
          const list = voices().filter(v => /^(en|hi|ur)/i.test(v.lang));
          sel.replaceChildren(new Option("Automatic (by language)", ""), ...list.map(v => new Option(v.name + " · " + v.lang, v.voiceURI)));
          sel.value = cur;
          const hasUr = voices().some(v => /^ur/i.test(v.lang));
          $("frVoiceNote").textContent = !synth ? "This browser can't speak replies; they're shown as text."
            : hasUr ? "" : "No Urdu voice on this device: Urdu-script replies use SARA's online voice. Hindi/Hinglish/Roman Urdu use a Hindi voice.";
          const nv = $("frNeural"), curN = store("saraFriendNeural") || "";
          nv.replaceChildren(new Option("Auto (recommended for each language)", ""), ...Object.keys(VOICE_NAME).map(k => new Option(VOICE_NAME[k] + " · " + ({ hi: "Hindi / Hinglish", en: "English", ur: "Urdu / Roman Urdu" })[VOICE_FAM[k]], k)));
          nv.value = curN; $("frSetLang").value = lang;
          $("frSpeed").querySelectorAll("button").forEach(b => b.setAttribute("aria-checked", String(b.dataset.speed === speedOf())));
          paintLangNow();
        }
        function setLang(v) { lang = v; store("saraFriendLang", v); $("frLang").value = v; $("frSetLang").value = v; if (v !== "auto") { turnLang = v; turnVoice = neuralFor(v); } paintLangNow(); }
        if (synth && "onvoiceschanged" in synth) synth.addEventListener("voiceschanged", () => { if (!win.hidden) voicesUi(); });
        $("frForm").addEventListener("submit", (e) => { e.preventDefault(); unlockVoice(); const t = input.value; input.value = ""; input.style.height = ""; send(t); });
        input.addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey && !e.isComposing) { e.preventDefault(); $("frForm").requestSubmit ? $("frForm").requestSubmit() : $("frForm").dispatchEvent(new Event("submit", { cancelable: true })); } });
        input.addEventListener("input", () => { input.style.height = "auto"; input.style.height = Math.min(input.scrollHeight, 120) + "px"; });
        // Mic: tap = one turn (or interrupt SARA); press and hold = push-to-talk.
        let holdT = null, held = false;
        micBtn.addEventListener("pointerdown", () => { unlockVoice(); held = false; holdT = setTimeout(() => { held = true; if (state !== "listening") { stopSpeaking(); listen(); } }, 350); });
        micBtn.addEventListener("pointerup", () => { clearTimeout(holdT); if (held) { held = false; stopListening(false); } });
        micBtn.addEventListener("pointerleave", () => { clearTimeout(holdT); if (held) { held = false; stopListening(false); } });
        micBtn.addEventListener("click", (e) => { if (held) { e.preventDefault(); return; } interruptOrTalk(); });
        micText.addEventListener("click", () => { unlockVoice(); interruptOrTalk(); });
        modeBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          const open = moreEl.hidden; moreEl.hidden = !open; modeBtn.setAttribute("aria-expanded", String(open));
          if (open) { syncSw(); (modeMenu.querySelector('[aria-checked="true"]') || moreEl.querySelector("button")).focus(); }
        });
        modeMenu.addEventListener("click", (e) => { const b = e.target.closest("[data-mode]"); if (b) { setMode(b.dataset.mode); modeBtn.focus(); } });
        moreEl.addEventListener("keydown", (e) => {
          const items = [...moreEl.querySelectorAll("button, select")], i = items.indexOf(document.activeElement);
          if (e.key === "Escape") { e.stopPropagation(); closeModeMenu(); modeBtn.focus(); }
          else if ((e.key === "ArrowDown" || e.key === "ArrowUp") && document.activeElement.tagName !== "SELECT") { e.preventDefault(); items[(i + (e.key === "ArrowDown" ? 1 : items.length - 1)) % items.length].focus(); }
        });
        moreEl.addEventListener("click", () => setTimeout(syncSw, 0));
        document.addEventListener("pointerdown", (e) => { if (!moreEl.hidden && !e.target.closest("#frModeWrap")) closeModeMenu(); });
        $("frCapToggle").addEventListener("click", () => { captions = !captions; store("saraFriendCaptions", captions ? "on" : "off"); paintCaptions(); });
        $("frKbd").addEventListener("click", () => setMode("text"));
        $("frVoiceBtn").addEventListener("click", () => setMode("voice"));
        $("frEnd").addEventListener("click", () => tw.close());
        // Settings > "Test SARA's voice": plays one line and reports what really happened.
        $("frVoiceTest").addEventListener("click", async () => {
          const out = $("frVoiceTestOut"); out.textContent = "Playing…";
          unlockVoice();
          const sel = store("saraFriendNeural") || "", f = VOICE_FAM[sel];
          const tl = lang !== "auto" ? lang : f ? (f === "hi" ? "hinglish" : f) : (turnLang || "hinglish");
          const SAMPLE = { en: "Hi! This is SARA. Can you hear me clearly?", hinglish: "Hi! Main SARA hoon. Meri awaaz saaf aa rahi hai?",
                           hi: "नमस्ते! मैं सारा हूँ। मेरी आवाज़ साफ़ आ रही है?", ur: "السلام علیکم! میں سارہ ہوں۔ میری آواز صاف آ رہی ہے؟", roman_ur: "Assalam o alaikum! Main SARA hoon. Meri awaaz saaf aa rahi hai?" };
          const keep = turnLang; turnLang = tl; turnVoice = neuralFor(tl); paintLangNow();
          const ok = await speak(SAMPLE[tl] || SAMPLE.hinglish, true);
          turnLang = keep;
          const d = window.__frVoiceDiag || {};
          out.textContent = ok && d.engine === "neural" ? "✓ Online voice played " + d.seconds + " s (signal level " + (d.peak || "n/a") + "). If you heard nothing, check the device volume."
            : ok ? "✓ Browser voice spoke (this browser can't report the sound level). If you heard nothing, check the device volume."
            : "✗ " + (d.error ? "Voice failed (" + d.error + ")" : "Voice is muted or SARA isn't active") + ".";
        });
        histBtn.addEventListener("click", () => {
          closeModeMenu();
          const on = !win.classList.contains("fr-hist");
          win.classList.toggle("fr-hist", on); histBtn.setAttribute("aria-expanded", String(on)); paintCount();
          if (on) requestAnimationFrame(() => { msgs.scrollTop = msgs.scrollHeight; });
        });
        $("frCam").addEventListener("click", () => { unlockVoice(); runAction({ type: "camera", op: "open" }, lang === "en" ? "open the camera" : "camera kholo"); });
        $("frMin").addEventListener("click", () => { closeModeMenu(); win.classList.add("fr-minimized"); $("frMiniBar").hidden = false; $("frMiniBar").focus(); });
        $("frMiniBar").addEventListener("click", () => { win.classList.remove("fr-minimized"); $("frMiniBar").hidden = true; win.style.zIndex = String(++toolWin.z); });
        $("frMax").addEventListener("click", () => {
          const on = !win.classList.contains("fr-max");
          win.classList.toggle("fr-max", on); $("frMax").setAttribute("aria-pressed", String(on));
          $("frMax").title = on ? "Restore size" : "Maximize"; $("frMax").setAttribute("aria-label", on ? "Restore SARA Friend size" : "Maximize SARA Friend");
        });
        window.addEventListener("online", paintOnline); window.addEventListener("offline", paintOnline);
        orb.addEventListener("click", () => { unlockVoice(); interruptOrTalk(); });
        handsBtn.addEventListener("click", () => setHands(!handsFree));
        micMute.addEventListener("click", () => { const on = micMute.getAttribute("aria-pressed") !== "true"; micMute.setAttribute("aria-pressed", String(on)); if (on) { stopListening(true); if (state === "listening") setState("idle"); } setState(state); });
        spkMute.addEventListener("click", () => { const on = spkMute.getAttribute("aria-pressed") !== "true"; spkMute.setAttribute("aria-pressed", String(on)); if (on) stopSpeaking(); setState(state); });
        replayBtn.addEventListener("click", () => { if (lastReply) speak(lastReply, true); });
        stopBtn.addEventListener("click", stopConversation);
        $("frQuick").addEventListener("click", (e) => { const b = e.target.closest("[data-say]"); if (b) { unlockVoice(); const q = QUICK[b.dataset.say]; send(lang === "en" ? q[1] : q[0]); } });
        $("frLang").addEventListener("change", (e) => setLang(e.target.value));
        $("frSetLang").addEventListener("change", (e) => setLang(e.target.value));
        $("frNeural").addEventListener("change", (e) => { store("saraFriendNeural", e.target.value); const f = VOICE_FAM[e.target.value]; if (f && lang === "auto") turnLang = f === "hi" ? "hinglish" : f; turnVoice = neuralFor(turnLang || "hinglish"); paintLangNow(); });
        $("frSpeed").addEventListener("click", (e) => { const b = e.target.closest("[data-speed]"); if (!b) return; store("saraFriendSpeed", b.dataset.speed); voicesUi(); });
        $("frSetReset").addEventListener("click", () => { ["saraFriendNeural", "saraFriendSpeed", "saraFriendVoice"].forEach(k => store(k, "")); setLang("auto"); turnLang = ""; turnVoice = ""; voicesUi(); $("frVoiceTestOut").textContent = "Defaults restored: Auto language, recommended voices, Natural speed."; });
        $("frCapFix").addEventListener("click", () => { const t = lastSpoken; stopSpeaking(); setMode("text"); input.value = t; input.focus(); $("frCapFix").hidden = true; });
        $("frSetBtn").addEventListener("click", () => { closeModeMenu(); const s = $("frSettings"); s.hidden = !s.hidden; $("frSetBtn").setAttribute("aria-expanded", String(!s.hidden)); if (!s.hidden) { renderMem(); voicesUi(); } });
        $("frSetClose").addEventListener("click", () => { $("frSettings").hidden = true; $("frSetBtn").setAttribute("aria-expanded", "false"); });
        $("frVoice").addEventListener("change", (e) => store("saraFriendVoice", e.target.value));

        document.querySelectorAll('input[name="frMem"]').forEach(r => r.addEventListener("change", () => setMemMode(r.value)));
        $("frMemAdd").addEventListener("submit", (e) => { e.preventDefault(); const r = addMemory($("frMemNew").value); if (r === "ok") $("frMemNew").value = ""; else $("frMemNew").setCustomValidity(r === "sensitive" ? "Passwords, PINs, keys and exact locations can't be saved." : "Memory is off."); $("frMemNew").reportValidity(); setTimeout(() => $("frMemNew").setCustomValidity(""), 2000); });
        $("frMemClear").addEventListener("click", () => { try { localStorage.removeItem("saraFriendMem"); sessionStorage.removeItem("saraFriendMem"); } catch (e) {} renderMem(); });
        $("frChatClear").addEventListener("click", () => { log = []; sset(sessionStorage, "saraFriendChat", []); renderAll(); });
        // No background listening: hiding the page stops the conversation.
        document.addEventListener("visibilitychange", () => { if (document.hidden && !win.hidden) stopConversation(); });
        window.addEventListener("pagehide", () => { music.stop(); stopConversation(); });
        // Leave Friend for good while it's parked behind the camera (e.g. "home screen kholo").
        function dismiss() {
          const wasParked = !!win.dataset.parked;
          delete win.dataset.parked;
          if (!win.hidden) { tw.close(); return; }
          music.stop(); stopConversation();
          if (wasParked && window.saraAudio.owns("friend")) window.saraAudio.enter("ASSISTANT_MODE");
        }
        return { open: () => tw.open(), close: () => tw.close(), dismiss, send, listenOnce: () => { unlockVoice(); return listen(); }, stop: stopConversation,
                 syncAudio: claimAudio,
                 get isOpen() { return !win.hidden; }, get active() { return isActive(); },
                 get state() { return state; }, get handsFree() { return handsFree; },
                 get mode() { return mode; }, setMode, music };
      })();
      window.friendBox = friendBox;

      // On phones the cloud notice hides itself after a short while.
      // (The notice is added after this script, so wait for the page to finish.)
      document.addEventListener("DOMContentLoaded", () => {
        const n = document.getElementById("saraCloudNote");
        if (n && window.matchMedia("(max-width: 767px), (orientation: landscape) and (max-width: 1000px) and (max-height: 500px)").matches) setTimeout(() => { if (n.isConnected) n.remove(); }, 12000);
      });


      // --- Notebook: auto-save, date name by default, rename renames the file ----
      const notebook = (() => {
        const list = document.getElementById("noteList");
        const nameEl = document.getElementById("noteName");
        const textEl = document.getElementById("noteText");
        const statusEl = document.getElementById("noteStatus");
        const footEl = document.getElementById("noteFoot");
        if (!list) return null;
        let current = null;      // saved name of the open note (null = not saved yet)
        let saveTimer = null, saving = false, pending = false;

        // "01-Oct-2026 05:26 PM"
        const MON = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
        const fmt = ts => {
          const d = new Date(ts * 1000);
          return String(d.getDate()).padStart(2, "0") + "-" + MON[d.getMonth()] + "-" + d.getFullYear() +
                 " " + d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
        };
        function status(text, cls) { statusEl.textContent = text; statusEl.className = "tw-status" + (cls ? " " + cls : ""); }
        const guideEl = document.getElementById("noteGuide");
        function updateGuide() {
          if (guideEl) guideEl.hidden = !!textEl.value.trim() || !!window.noteDictating;
        }
        function counts() {
          updateGuide();
          const t = textEl.value, words = (t.match(/[^ \\n\\t]+/g) || []).length;
          footEl.innerHTML = "";
          const a = document.createElement("span"); a.textContent = words + " words · " + t.length + " characters";
          const b = document.createElement("span"); b.textContent = "Saved in notes/" + (current || nameEl.value) + ".txt";
          footEl.append(a, b);
        }

        async function refreshList() {
          try {
            const d = await (await fetch("/notes")).json();
            list.replaceChildren();
            if (!d.notes.length) {
              const li = document.createElement("li"); li.className = "nl-empty"; li.textContent = "No notes yet.";
              list.append(li);
            }
            for (const n of d.notes) {
              const li = document.createElement("li"), b = document.createElement("button");
              b.type = "button";
              if (n.name === current) b.className = "active";
              const nm = document.createElement("span"); nm.className = "nl-name"; nm.textContent = n.name;
              const dt = document.createElement("span"); dt.className = "nl-date"; dt.textContent = fmt(n.modified);
              b.append(nm, dt);
              b.addEventListener("click", () => openNote(n.name));
              li.append(b); list.append(li);
            }
            return d;
          } catch (e) { status("Offline", "err"); return null; }
        }

        async function flush() {
          clearTimeout(saveTimer);
          if (saving) { pending = true; return; }
          if (current === null && !textEl.value.trim()) return;     // don't save empty new notes
          saving = true;
          status("Saving...");
          try {
            const body = { name: nameEl.value.trim(), text: textEl.value };
            if (current === null) body.is_new = true; else body.old_name = current;
            const d = await (await fetch("/notes/save", {
              method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
            })).json();
            if (!d.ok) throw new Error(d.error || "save failed");
            const renamed = d.name !== current;
            current = d.name;
            if (document.activeElement !== nameEl && nameEl.value !== d.name) nameEl.value = d.name;
            status("Saved ✓ " + new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" }), "ok");
            counts();
            if (renamed) refreshList(); else markActive();
          } catch (e) {
            status("Not saved: " + e.message, "err");
          } finally {
            saving = false;
            if (pending) { pending = false; flush(); }
          }
        }
        function markActive() {
          list.querySelectorAll("button").forEach(b => b.classList.toggle("active", b.querySelector(".nl-name")?.textContent === current));
        }
        function schedule() { status("Editing..."); counts(); clearTimeout(saveTimer); saveTimer = setTimeout(flush, 800); }

        async function openNote(name) {
          await flush();
          try {
            const d = await (await fetch("/notes/get?name=" + encodeURIComponent(name))).json();
            if (!d.ok) throw new Error(d.error);
            current = d.name; nameEl.value = d.name; textEl.value = d.text;
            status("Opened", "ok"); counts(); markActive();
            textEl.focus();
          } catch (e) { status("Couldn't open note", "err"); }
        }
        async function newNote() {
          await flush();
          const d = await refreshList();
          current = null;
          nameEl.value = (d && d.new_name) || "Note";
          textEl.value = "";
          status("New note: starts saving when you type");
          counts(); markActive();
          textEl.focus();
        }

        textEl.addEventListener("input", schedule);
        nameEl.addEventListener("input", schedule);
        nameEl.addEventListener("blur", () => { if (!nameEl.value.trim() && current) nameEl.value = current; flush(); });
        nameEl.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); textEl.focus(); } });
        document.getElementById("noteNew").addEventListener("click", newNote);
        // Undo link in the title bar (instead of browser pop-ups).
        function undoStatus(text, onUndo) {
          statusEl.className = "tw-status ok";
          statusEl.textContent = text + " ";
          const a = document.createElement("button");
          a.type = "button"; a.className = "tw-undo"; a.textContent = "Undo";
          a.addEventListener("click", () => { clearTimeout(t); onUndo(); });
          statusEl.append(a);
          const t = setTimeout(() => { if (a.isConnected) a.remove(); }, 8000);
        }

        // Delete immediately (no pop-up); Undo restores the note for 8 s.
        document.getElementById("noteDel").addEventListener("click", async () => {
          if (current === null) { textEl.value = ""; counts(); return; }
          await flush();
          const gone = { name: current, text: textEl.value };
          await fetch("/notes/delete?name=" + encodeURIComponent(gone.name), { method: "POST" });
          current = null;
          const d = await refreshList();
          if (d && d.notes.length) await openNote(d.notes[0].name); else await newNote();
          undoStatus('Deleted "' + gone.name + '".', async () => {
            await fetch("/notes/save", { method: "POST", headers: { "Content-Type": "application/json" },
                                         body: JSON.stringify({ name: gone.name, text: gone.text, is_new: true }) });
            await refreshList();
            await openNote(gone.name);
            status("Restored ✓", "ok");
          });
        });
        window.addEventListener("beforeunload", () => { if (saveTimer) flush(); });

        let opening = false;   // show() handles which note to load
        const w = toolWin("noteWin", "noteBtn", async () => {
          if (opening) return;
          const d = await refreshList();
          if (current === null && !textEl.value) {
            if (d && d.notes.length) openNote(d.notes[0].name); else newNote();
          } else textEl.focus();
        });
        // Voice: open the window on ``name`` (the server may have just written
        // to it, so reload it instead of saving the old text over it).
        // Daily WhatsApp schedule banner under the note.
        const schedBox = document.getElementById("noteSched");
        async function refreshSchedule() {
          try {
            const d = await (await fetch("/schedule")).json();
            const job = (d.jobs || []).find(j => j.kind === "whatsapp_note");
            schedBox.hidden = !job;
            if (job) {
              const [h, m, s] = job.time.split(":").map(Number);
              const t = new Date(2000, 0, 1, h, m, s).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit" });
              document.getElementById("noteSchedText").textContent =
                "📲 Every day at " + t + ", today's note is sent on WhatsApp to " + job.number_display + ".";
            }
          } catch (e) { schedBox.hidden = true; }
        }
        document.getElementById("noteSchedOff").addEventListener("click", async () => {
          // Turn off straight away; Undo puts the same schedule back.
          const d = await (await fetch("/schedule")).json().catch(() => ({}));
          const job = ((d && d.jobs) || []).find(j => j.kind === "whatsapp_note");
          await fetch("/schedule/clear?kind=whatsapp_note", { method: "POST" });
          refreshSchedule();
          if (job) undoStatus("Daily WhatsApp turned off.", async () => {
            await fetch("/schedule/whatsapp?number=" + encodeURIComponent(job.number) + "&at=" + encodeURIComponent(job.time), { method: "POST" });
            refreshSchedule();
            status("Daily WhatsApp is back on ✓", "ok");
          });
        });
        document.getElementById("noteBtn").addEventListener("click", refreshSchedule);

        // 🎤 Voice typing: what you say is typed at the end of the note (live
        // preview in the status line) and auto-saved. Sara's own listening is
        // paused meanwhile. Uses the language picked in the dashboard.
        const micBtn = document.getElementById("noteMic");
        const guideMic = document.getElementById("noteGuideMic");
        const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
        let dict = null, dictOn = false;
        function setMic(on) {
          dictOn = on;
          window.noteDictating = on;
          micBtn.classList.toggle("on", on);
          micBtn.setAttribute("aria-pressed", String(on));
          micBtn.title = on ? "Bolna band karne ke liye dabaiye" : "Click karke boliye: jo bolenge woh note mein likh jayega";
          document.getElementById("noteMicLabel").textContent = on ? "Rokein (sun rahi hoon...)" : "Bolkar likho";
          updateGuide();
        }
        function insertSpoken(text) {
          text = text.trim();
          if (!text) return;
          const v = textEl.value;
          const sep = !v || v.endsWith("\\n") ? "" : v.endsWith(" ") ? "" : " ";
          textEl.value = v + sep + text.charAt(0).toUpperCase() + text.slice(1);
          textEl.scrollTop = textEl.scrollHeight;
          schedule();                           // normal auto-save
        }
        function startDictation() {
          if (!SR) { status("Voice typing needs Chrome or Edge.", "err"); return; }
          if (window.saraVoice) window.saraVoice.pause();
          dict = new SR();
          dict.lang = (document.getElementById("langSelect") || {}).value || "en-IN";
          dict.continuous = true;
          dict.interimResults = true;
          dict.onresult = (e) => {
            let interim = "";
            for (let i = e.resultIndex; i < e.results.length; i++) {
              const r = e.results[i];
              if (r.isFinal) insertSpoken(r[0].transcript); else interim += r[0].transcript;
            }
            statusEl.className = "tw-status note-interim";
            statusEl.textContent = interim ? "🎤 " + interim : "🎤 Listening...";
          };
          dict.onerror = (e) => {
            if (e.error === "no-speech") return;   // keep listening
            status(e.error === "not-allowed" ? "Allow the microphone in the browser." : "Voice typing error: " + e.error, "err");
            stopDictation();
          };
          // Chrome ends continuous sessions after a pause: restart while on.
          dict.onend = () => { if (dictOn) { try { dict.start(); } catch (err) { stopDictation(); } } };
          setMic(true);
          try { dict.start(); status("🎤 Listening... speak now"); textEl.focus(); }
          catch (e) { stopDictation(); }
        }
        function stopDictation() {
          const was = dictOn;
          setMic(false);
          if (dict) { try { dict.stop(); } catch (e) {} dict = null; }
          if (was) { status("Voice typing off"); if (window.saraVoice) window.saraVoice.resume(); }
        }
        micBtn.addEventListener("click", () => (dictOn ? stopDictation() : startDictation()));
        guideMic.addEventListener("click", () => { if (!dictOn) startDictation(); });
        document.querySelector("#noteWin [data-close]").addEventListener("click", stopDictation);

        // 📲 Send: save, then send the open note on WhatsApp right now.
        const sendBtn = document.getElementById("noteSend");
        sendBtn.addEventListener("click", async () => {
          await flush();
          if (!textEl.value.trim()) { status("Write something first: the note is empty.", "err"); return; }
          if (current === null) { status("Saving first...", ""); await flush(); }
          // Sends straight to the saved number (the daily-schedule one); only
          // asks when no number has been saved yet.
          let num = "";
          try {
            const d = await (await fetch("/schedule")).json();
            const job = (d.jobs || []).find(j => j.kind === "whatsapp_note");
            num = job ? job.number_display : "";
          } catch (e) {}
          if (!num) {
            const asked = prompt("No WhatsApp number saved yet. Send this note to:", "");
            if (asked === null) return;
            num = asked.replace(/[^0-9+]/g, "");
            if (num.replace(/[^0-9]/g, "").length < 10) { status("Enter a valid 10-digit number.", "err"); return; }
          }
          sendBtn.disabled = true;
          status("Sending to " + num + "... WhatsApp opens; keep it in front for ~10 s.");
          try {
            const r = await (await fetch("/notes/send?name=" + encodeURIComponent(current || nameEl.value) +
                                         "&number=" + encodeURIComponent(num), { method: "POST" })).json();
            status(r.ok ? "✓ " + r.message : r.message, r.ok ? "ok" : "err");
          } catch (e) {
            status("Couldn't reach the server.", "err");
          } finally {
            setTimeout(() => { sendBtn.disabled = false; }, 4000);
          }
        });

        async function show(name) {
          refreshSchedule();
          if (!w) return;
          opening = true;
          w.open();
          opening = false;
          if (name && name === current) { clearTimeout(saveTimer); current = null; }
          const d = await refreshList();
          const exists = d && d.notes.some(n => n.name === name);
          if (name && exists) openNote(name);
          else if (name) { current = null; nameEl.value = name; textEl.value = ""; counts(); status("New note: starts saving when you type"); }
          else if (current === null && !textEl.value) {
            if (d && d.notes.length) openNote(d.notes[0].name); else newNote();
          }
        }
        return { open: w && w.open, show, flush };
      })();

      // --- 📱 Phone input window: how to connect, QR code, live status -----------
      window.phonePanel = (() => {
        const win = document.getElementById("phoneWin");
        if (!win) return null;
        const conn = document.getElementById("phConn"), connText = document.getElementById("phConnText");
        const urlEl = document.getElementById("phUrl"), qrBox = document.getElementById("phQr");
        const lanStep = document.getElementById("phLanStep"), lastEl = document.getElementById("phLast");
        let timer = null, qrUrl = "";

        win.querySelectorAll(".ph-tabs button").forEach(b => b.addEventListener("click", () => {
          win.querySelectorAll(".ph-tabs button").forEach(x => x.classList.toggle("on", x === b));
          win.querySelectorAll(".ph-pane").forEach(p => { p.hidden = p.dataset.pane !== b.dataset.tab; });
        }));

        function loadQrLib() {
          if (window.qrcode) return Promise.resolve(true);
          return new Promise(res => {
            const s = document.createElement("script");
            s.src = "https://cdnjs.cloudflare.com/ajax/libs/qrcode-generator/1.4.4/qrcode.min.js";
            s.onload = () => res(true); s.onerror = () => res(false);
            document.head.append(s);
          });
        }
        async function drawQr(url) {
          if (url === qrUrl) return;
          qrUrl = url;
          if (!(await loadQrLib())) { qrBox.textContent = "QR needs internet. Use the link instead."; return; }
          const qr = window.qrcode(0, "M");
          qr.addData(url); qr.make();
          const img = new Image(); img.alt = "QR code for " + url; img.src = qr.createDataURL(6, 0);
          qrBox.replaceChildren(img);
        }

        async function refresh() {
          try {
            const s = await (await fetch("/remote/status")).json();
            conn.classList.toggle("on", s.connected);
            connText.textContent = s.connected ? "Phone connected: " + (s.device || "phone") + " · ab phone se boliye" : "Phone connected nahi hai: neeche diye steps follow kijiye";
            const url = "http://" + s.lan_ip + ":" + s.port + "/remote";
            urlEl.textContent = url;
            document.getElementById("phAdb").textContent = "adb reverse tcp:" + s.port + " tcp:" + s.port;
            if (s.lan) {
              lanStep.classList.remove("warn");
              lanStep.innerHTML = "Sara LAN mode mein chal rahi hai ✓";
              drawQr(url);
            } else {
              lanStep.classList.add("warn");
              lanStep.innerHTML = "Sara abhi sirf is laptop ke liye chal rahi hai. Band karke aise chalaiye: <code>my-python-project serve --lan</code>";
              qrBox.textContent = "QR yahan dikhega jab Sara --lan mode mein chalegi.";
              qrUrl = "";
            }
          } catch (e) { connText.textContent = "Status nahi mila"; }
        }
        document.getElementById("phCopy").addEventListener("click", async () => {
          try { await navigator.clipboard.writeText(urlEl.textContent); document.getElementById("phoneStatus").textContent = "Link copied ✓"; } catch (e) {}
        });
        const w = toolWin("phoneWin", "phoneBtn", () => { refresh(); clearInterval(timer); timer = setInterval(() => { if (!win.hidden) refresh(); }, 4000); });
        win.querySelector("[data-close]").addEventListener("click", () => clearInterval(timer));
        return {
          refresh,
          last(text, reply) {
            lastEl.hidden = false;
            lastEl.textContent = "Last from phone: “" + text + "” → " + reply;
          },
        };
      })();

      // --- FM Radio window ----------------------------------------------------------
      // Stations from /radio/stations (Radio Browser). Plain MP3/AAC streams play
      // in an <audio>; HLS (.m3u8, e.g. All India Radio) through hls.js.
      // Sara's voice ducks the radio; Auto Mic stays off while it plays.
      window.radioBox = (() => {
        const win = document.getElementById("radioWin");
        if (!win) return null;
        const list = document.getElementById("radioList"), quick = document.getElementById("radioQuick");
        const nameEl = document.getElementById("radioName"), metaEl = document.getElementById("radioMeta");
        const stateEl = document.getElementById("radioState"), logo = document.getElementById("radioLogo");
        const playBtn = document.getElementById("radioPlay"), statusEl = document.getElementById("radioStatus");
        const vol = document.getElementById("radioVol"), volVal = document.getElementById("radioVolVal");
        const input = document.getElementById("radioQuery");
        const audio = new Audio();
        audio.preload = "none";
        let stations = [], current = null, hls = null, loadedQuery = null, wanted = false;
        window.radioPlaying = false;
        try { vol.value = localStorage.getItem("radioVol") || 80; } catch (e) {}
        volVal.textContent = vol.value + "%";

        function setState(text, live) {
          stateEl.textContent = text;
          win.classList.toggle("live", !!live);
          window.radioPlaying = !!live;
          playBtn.textContent = live || wanted ? "■" : "▶";
          statusEl.textContent = live ? "On air" : "";
          statusEl.className = "tw-status" + (live ? " ok" : "");
        }
        function el(tag, cls, text) { const n = document.createElement(tag); if (cls) n.className = cls; if (text != null) n.textContent = text; return n; }
        function favicon(box, s, fallback) {
          box.replaceChildren();
          if (s && s.favicon) {
            const img = el("img"); img.alt = ""; img.referrerPolicy = "no-referrer"; img.src = s.favicon;
            img.onerror = () => { box.textContent = fallback; };
            box.append(img);
          } else box.textContent = fallback;
        }
        function render() {
          if (!stations.length) { list.replaceChildren(el("li", "rd-empty", "Koi station nahi mila. Doosra naam try kijiye.")); return; }
          list.replaceChildren(...stations.map(s => {
            const li = el("li"), b = el("button", "rd-item" + (current && current.id === s.id ? " on" : ""));
            b.type = "button";
            const fav = el("span", "rd-fav"); favicon(fav, s, "📻");
            const txt = el("span", "rd-txt");
            txt.append(el("b", null, s.name), el("span", "rd-sub",
              [s.tags.slice(0, 3).join(" · "), s.bitrate ? s.bitrate + " kbps" : "", s.hls ? "HLS" : s.codec].filter(Boolean).join(" · ")));
            b.append(fav, txt);
            b.addEventListener("click", () => play(s));
            li.append(b);
            return li;
          }));
        }
        async function load(q) {
          q = (q || "").trim();
          if (q === loadedQuery && stations.length) return stations;
          list.replaceChildren(el("li", "rd-empty", q ? "'" + q + "' dhoondh rahi hoon..." : "Stations load ho rahe hain..."));
          try {
            const d = await (await fetch("/radio/stations?q=" + encodeURIComponent(q))).json();
            stations = d.stations || [];
            loadedQuery = q;
            if (!quick.children.length) {
              (d.quick || []).forEach(name => {
                const qb = el("button", null, name); qb.type = "button";
                qb.addEventListener("click", () => { input.value = name; search(name); });
                quick.append(qb);
              });
            }
            if (!d.ok) list.replaceChildren(el("li", "rd-empty", "Radio directory se connect nahi hua. Internet check kijiye."));
            else render();
          } catch (e) {
            list.replaceChildren(el("li", "rd-empty", "Server se stations nahi mile."));
          }
          return stations;
        }
        function search(q) {
          quick.querySelectorAll("button").forEach(b => b.classList.toggle("on", b.textContent === q));
          return load(q);
        }
        function loadHls() {
          if (window.Hls) return Promise.resolve(true);
          return new Promise(res => {
            const s = document.createElement("script");
            s.src = "https://cdnjs.cloudflare.com/ajax/libs/hls.js/1.5.13/hls.min.js";
            s.onload = () => res(true); s.onerror = () => res(false);
            document.head.append(s);
          });
        }
        function teardown() {
          if (hls) { try { hls.destroy(); } catch (e) {} hls = null; }
          audio.pause(); audio.removeAttribute("src"); audio.load();
        }
        async function play(s) {
          if (!s) return;
          if (typeof stopSpeaking === "function") stopSpeaking();
          if (window.quranBox && window.quranBox.playing) window.quranBox.stop();     // one audio at a time
          if (typeof mediaPlayer !== "undefined" && mediaPlayer.playing) mediaPlayer.stop();
          current = s; wanted = true;
          teardown();
          nameEl.textContent = s.name;
          metaEl.textContent = [s.tags.slice(0, 3).join(" · "), s.bitrate ? s.bitrate + " kbps" : "", s.country].filter(Boolean).join(" · ");
          favicon(logo, s, "📻");
          render();
          setState("TUNING...", false);
          audio.volume = vol.value / 100;
          try {
            if (s.hls && !audio.canPlayType("application/vnd.apple.mpegurl")) {
              if (!(await loadHls()) || !window.Hls.isSupported()) throw new Error("hls");
              hls = new window.Hls({ lowLatencyMode: true });
              hls.loadSource(s.url); hls.attachMedia(audio);
              hls.on(window.Hls.Events.ERROR, (_e, data) => { if (data.fatal) failed(); });
            } else {
              audio.src = s.url;
            }
            await audio.play();
          } catch (e) { failed(); }
        }
        function failed() {
          if (!wanted) return;
          setState("⚠ YE STATION ABHI NAHI CHAL RAHA", false);
          statusEl.textContent = "Doosra station chuniye";
          statusEl.className = "tw-status err";
          wanted = false; playBtn.textContent = "▶";
          window.radioPlaying = false;
        }
        function stop() {
          wanted = false;
          teardown();
          setState(current ? "STOPPED" : "CHUNIYE", false);
        }
        audio.addEventListener("playing", () => setState("● LIVE", true));
        audio.addEventListener("waiting", () => { if (wanted) setState("BUFFERING...", true); });
        audio.addEventListener("error", () => { if (wanted && !hls) failed(); });
        audio.addEventListener("pause", () => { if (wanted && !audio.ended) return; });
        playBtn.addEventListener("click", () => {
          if (wanted) stop();
          else if (current) play(current);
          else if (stations[0]) play(stations[0]);
        });
        vol.addEventListener("input", () => {
          volVal.textContent = vol.value + "%";
          try { localStorage.setItem("radioVol", vol.value); } catch (e) {}
        });
        // Duck the radio while Sara speaks (and restore after).
        setInterval(() => {
          const target = vol.value / 100 * (aiVisual.state === "speaking" ? 0.2 : 1);
          if (Math.abs(audio.volume - target) > 0.01) audio.volume += (target - audio.volume) * 0.5;
        }, 120);
        document.getElementById("radioSearch").addEventListener("submit", (e) => { e.preventDefault(); search(input.value); });

        const w = toolWin("radioWin", "radioBtn", () => load(loadedQuery || ""));
        return {
          open: async () => { if (w) w.open(); await load(loadedQuery || ""); },
          // Voice: "radio mirchi chalao" -> search and play the best match.
          async tune(query) {
            if (w) w.open();
            input.value = query || "";
            const found = await search(query || "");
            if (found.length) play(found[0]);
            return found.length > 0;
          },
          stop,
          get playing() { return window.radioPlaying; },
        };
      })();

      // --- Skills window: everything Sara can do (from /skills) -------------------
      window.skillsBox = (() => {
        const win = document.getElementById("skillsWin");
        if (!win) return null;
        const grid = document.getElementById("skillsGrid"), cats = document.getElementById("skillsCats");
        const search = document.getElementById("skillsSearch"), countEl = document.getElementById("skillsCount");
        let data = null, cat = "all";
        const norm = (t) => (t || "").toLowerCase();

        async function load() {
          if (data) return data;
          try { data = await (await fetch("/skills")).json(); }
          catch (e) { grid.innerHTML = '<div class="sk-empty">Skills list load nahi hui. Sara ka server chal raha hai?</div>'; return null; }
          countEl.textContent = data.count + " skills · " + data.examples + " example commands";
          const chip = (id, label, n) => {
            const b = document.createElement("button"); b.type = "button"; b.className = "sk-cat" + (id === cat ? " on" : "");
            b.setAttribute("role", "tab"); b.dataset.cat = id; b.textContent = label;
            if (n != null) { const i = document.createElement("i"); i.textContent = n; b.append(i); }
            b.addEventListener("click", () => { cat = id; cats.querySelectorAll(".sk-cat").forEach(x => x.classList.toggle("on", x === b)); render(); });
            return b;
          };
          cats.replaceChildren(chip("all", "Sab", data.count), ...data.categories.map(c => chip(c.id, c.icon + " " + c.title, c.skills.length)));
          return data;
        }

        function useExample(ex) {
          if (window.saraApp && window.saraApp.active) { window.saraApp.useExample(ex); return; }   // phone: use the chat
          const input = document.getElementById("cmdInput");
          if (!input) return;
          input.value = ex.text;
          if (ex.run && typeof runCustomCommand === "function") { runCustomCommand(); return; }
          input.focus();
          if (ex.edit) {                                   // select the part to replace (98XXXXXXXX, name@example.com ...)
            const m = ex.text.match(/98X+|name@example[.]com|realme buds/);
            if (m) input.setSelectionRange(m.index, m.index + m[0].length);
          } else input.setSelectionRange(input.value.length, input.value.length);
          input.classList.remove("sk-flash"); void input.offsetWidth; input.classList.add("sk-flash");
        }

        function render() {
          if (!data) return;
          const q = norm(search.value.trim());
          const out = [];
          for (const c of data.categories) {
            if (cat !== "all" && c.id !== cat && !q) continue;
            const skills = c.skills.filter(s => !q || norm(c.title + " " + s.title + " " + s.desc + " " + s.examples.map(e => e.text).join(" ")).includes(q));
            if (!skills.length) continue;
            const sec = document.createElement("div"); sec.className = "sk-sec";
            const ic = document.createElement("span"); ic.textContent = c.icon;
            sec.append(ic, c.title);
            out.push(sec);
            for (const s of skills) {
              const card = document.createElement("article"); card.className = "sk-card";
              const h = document.createElement("h5"); h.textContent = s.title;
              const p = document.createElement("p"); p.textContent = s.desc;
              const ex = document.createElement("div"); ex.className = "sk-ex";
              for (const e of s.examples) {
                const b = document.createElement("button"); b.type = "button";
                b.className = e.edit ? "edt" : e.run ? "" : "chk";
                b.title = e.edit ? "Command box mein aayega: hissa badal kar Enter dabaiye"
                        : e.run ? "Click karte hi chalega" : "Command box mein aayega: dekh kar Enter dabaiye";
                const i = document.createElement("i"); i.textContent = e.edit ? "✎" : e.run ? "▶" : "↵";
                const t = document.createElement("span"); t.textContent = e.text;
                b.append(i, t);
                b.addEventListener("click", () => useExample(e));
                ex.append(b);
              }
              if (!s.examples.length) {
                const em = document.createElement("em");
                em.textContent = "Phone ke browser mein " + location.origin + "/remote kholiye";
                ex.append(em);
              }
              card.append(h, p, ex);
              out.push(card);
            }
          }
          if (!out.length) {
            const d = document.createElement("div"); d.className = "sk-empty";
            d.textContent = "Is naam se koi skill nahi mili. Phir bhi Sara se seedha poochh sakte hain: wo AI se jawab degi.";
            out.push(d);
          }
          grid.replaceChildren(...out);
        }

        search.addEventListener("input", render);
        const w = toolWin("skillsWin", "skillsBtn", async () => { await load(); render(); setTimeout(() => search.focus(), 50); });
        return { open: async () => { if (w) w.open(); await load(); render(); } };
      })();

      // --- Quran window: audio tilawat (mp3quran.net), all 114 surahs ----------
      // 📖 button or "quran sunao" opens it; "surah yaseen sunao" plays here.
      // Plain MP3 audio (not YouTube), so it also plays where a web filter blocks
      // video sites. While it plays, Sara's Auto Mic and the globe music stay quiet.
      window.quranBox = (() => {
        const win = document.getElementById("quranWin");
        if (!win) return null;
        const $ = (id) => document.getElementById(id);
        const list = $("quranList"), hero = $("quranHero"), statusEl = $("quranStatus");
        const numEl = $("quranNum"), arEl = $("quranArabic"), nameEl = $("quranName"), metaEl = $("quranMeta");
        const msgEl = $("quranMsg"), resumeEl = $("quranResume");
        const seek = $("quranSeek"), curEl = $("quranCur"), durEl = $("quranDur");
        const playBtn = $("quranPlay"), reciterSel = $("quranReciter"), searchEl = $("quranSearch");
        const repeatBtn = $("quranRepeat"), autoBtn = $("quranAuto"), volEl = $("quranVol");
        const mini = $("quranMini"), miniState = $("quranMiniState"), miniTitle = $("quranMiniTitle");
        const miniPlay = $("quranMiniPlay"), miniBar = $("quranMiniBar");
        const ICON_PLAY = '<svg viewBox="0 0 24 24"><path d="M7 4v16l13-8z"/></svg>';
        const ICON_PAUSE = '<svg viewBox="0 0 24 24"><path d="M6 4h4v16H6zm8 0h4v16h-4z"/></svg>';
        const BISMILLAH = "بِسْمِ ٱللَّٰهِ ٱلرَّحْمَٰنِ ٱلرَّحِيمِ";   // Sara says this before a recitation
        const STAR = '<svg viewBox="0 0 100 100" aria-hidden="true"><polygon points="50,4 63.5,17.5 82.5,17.5 82.5,36.5 96,50 82.5,63.5 82.5,82.5 63.5,82.5 50,96 36.5,82.5 17.5,82.5 17.5,63.5 4,50 17.5,36.5 17.5,17.5 36.5,17.5"/><circle cx="50" cy="50" r="27"/></svg>';
        const DEFAULT_FAVS = [1, 18, 19, 23, 36, 55, 56, 67, 17];

        const store = {
          get(k, d) { try { const v = localStorage.getItem("sara.quran." + k); return v === null ? d : JSON.parse(v); } catch (e) { return d; } },
          set(k, v) { try { localStorage.setItem("sara.quran." + k, JSON.stringify(v)); } catch (e) {} },
        };
        let surahs = [], reciters = [], videos = [];      // videos: the YouTube favourites (voice compatibility)
        let current = 0, tab = "fav", loaded = null, lastSave = 0, switching = false;
        let favs = store.get("favs", DEFAULT_FAVS);
        let reciterId = store.get("reciter", "yasser");
        const audio = new Audio();
        audio.preload = "metadata";
        audio.volume = Math.min(1, Math.max(0, store.get("vol", 100) / 100));
        volEl.value = Math.round(audio.volume * 100);
        repeatBtn.setAttribute("aria-pressed", String(store.get("repeat", false)));
        autoBtn.setAttribute("aria-pressed", String(store.get("auto", true)));
        window.quranPlaying = false;

        const fmt = (s) => {
          if (!isFinite(s) || s < 0) return "0:00";
          s = Math.floor(s);
          const h = Math.floor(s / 3600), m = Math.floor((s % 3600) / 60), x = String(s % 60).padStart(2, "0");
          return h ? h + ":" + String(m).padStart(2, "0") + ":" + x : m + ":" + x;
        };
        const reciter = () => reciters.find(r => r.id === reciterId) || reciters[0];
        const surah = (n) => surahs[n - 1];
        const fill = (el, frac) => el.style.setProperty("--p", (Math.max(0, Math.min(1, frac)) * 100).toFixed(2) + "%");
        const pressed = (b) => b.getAttribute("aria-pressed") === "true";

        function setState(label, playing) {
          window.quranPlaying = !!playing;
          hero.classList.toggle("playing", !!playing && !audio.paused);
          const icon = audio.paused ? ICON_PLAY : ICON_PAUSE;
          playBtn.innerHTML = icon; miniPlay.innerHTML = icon;
          playBtn.setAttribute("aria-label", audio.paused ? "Play" : "Pause");
          statusEl.textContent = label || "";
          statusEl.className = "tw-status" + (playing ? " ok" : "");
          miniState.textContent = label ? label.toUpperCase() : "TILAWAT";
        }
        function showMsg(text, retry) {
          msgEl.hidden = !text;
          msgEl.textContent = text || "";
          if (text && retry) {
            const b = document.createElement("button"); b.type = "button"; b.textContent = "Dobara koshish";
            b.addEventListener("click", retry); msgEl.append(b);
          }
        }

        async function load() {
          if (loaded) return loaded;
          loaded = (async () => {
            try {
              const d = await (await fetch("/quran/catalog")).json();
              surahs = d.surahs || []; reciters = d.reciters || [];
              if (!reciters.some(r => r.id === reciterId)) reciterId = d.default_reciter || (reciters[0] && reciters[0].id);
            } catch (e) { surahs = []; }
            try { videos = (await (await fetch("/media/list?category=quran")).json()).songs || []; } catch (e) { videos = []; }
            reciterSel.replaceChildren(...reciters.map(r => {
              const o = document.createElement("option"); o.value = r.id; o.textContent = "Qari: " + r.name; return o;
            }));
            reciterSel.value = reciterId;
            if (!surahs.length) {
              loaded = null;
              showMsg("Surah list load nahi hui. Sara ka server chal raha hai?", () => { showMsg(""); load(); });
              return false;
            }
            showIdle(); render();
            return true;
          })();
          return loaded;
        }

        function showIdle() {
          numEl.textContent = "۞";
          arEl.textContent = BISMILLAH; arEl.classList.add("long");
          nameEl.textContent = "Tilawat ke liye koi surah chuniye";
          metaEl.textContent = "114 surahs · Sheikh " + (reciter() ? reciter().name : "");
          const last = store.get("last", null);
          if (last && surah(last.n)) {
            resumeEl.hidden = false;
            resumeEl.textContent = "▶ Jaari rakhein: Surah " + surah(last.n).name + (last.t > 5 ? " · " + fmt(last.t) + " se" : "");
          } else resumeEl.hidden = true;
        }
        function showSurah(n) {
          const s = surah(n);
          numEl.textContent = n;
          arEl.textContent = "سورة " + s.arabic; arEl.classList.toggle("long", s.arabic.length > 9);
          nameEl.textContent = "Surah " + s.name + (norm(s.meaning) === norm(s.name) ? "" : " · " + s.meaning);
          metaEl.textContent = s.ayahs + " ayat · Sheikh " + reciter().name;
          const v = videos.find(x => x.surah === n && x.video_id);
          if (v) {
            const a = document.createElement("a");
            a.href = "https://www.youtube.com/watch?v=" + encodeURIComponent(v.video_id);
            a.target = "_blank"; a.rel = "noopener"; a.textContent = "· YouTube par video ↗";
            metaEl.append(a);
          }
          resumeEl.hidden = true;
          miniTitle.textContent = "Surah " + s.name;
        }

        function norm(t) { return (t || "").toLowerCase().replace(/['’-]/g, "").replace(/ +/g, " ").trim(); }
        function render() {
          const q = norm(searchEl.value);
          let rows;
          if (q) {
            rows = surahs.filter(s => String(s.number) === q || norm(s.name).includes(q) || norm(s.name).replace(/^(al|an|ar|as|ash|at|ad|adh|az) /, "").startsWith(q)
              || s.arabic.includes(searchEl.value.trim()) || norm(s.meaning).includes(q));
          } else rows = tab === "fav" ? favs.map(surah).filter(Boolean) : surahs;
          if (!rows.length) {
            const li = document.createElement("li"); li.className = "qr-empty-list";
            li.textContent = q ? "Koi surah nahi mili." : "Abhi koi pasandida surah nahi. ☆ dabakar jodiye.";
            list.replaceChildren(li); return;
          }
          list.replaceChildren(...rows.map(s => {
            const li = document.createElement("li");
            const b = document.createElement("div");
            b.className = "qr-item" + (s.number === current ? " on" : "");
            b.setAttribute("role", "button"); b.tabIndex = 0;
            b.title = "Surah " + s.name + " chalayein";
            const n = document.createElement("span"); n.className = "qr-n";
            n.innerHTML = STAR;
            const nb = document.createElement("b"); nb.textContent = s.number; n.append(nb);
            const it = document.createElement("span"); it.className = "qr-it";
            const t = document.createElement("b"); t.textContent = s.name;
            const m = document.createElement("span");
            m.textContent = (norm(s.meaning) === norm(s.name) ? "Surah " + s.number : s.meaning) + " · " + s.ayahs + " ayat";
            it.append(t, m);
            const ar = document.createElement("span"); ar.className = "qr-ar"; ar.textContent = s.arabic;
            const star = document.createElement("button"); star.type = "button";
            const isFav = favs.includes(s.number);
            star.className = "qr-star" + (isFav ? " on" : ""); star.textContent = isFav ? "★" : "☆";
            star.title = isFav ? "Pasandida se hatayein" : "Pasandida mein jodein";
            star.setAttribute("aria-label", star.title);
            star.addEventListener("click", (e) => {
              e.stopPropagation();
              favs = favs.includes(s.number) ? favs.filter(x => x !== s.number) : [...favs, s.number];
              store.set("favs", favs); render();
            });
            b.append(n, it, ar, star);
            b.addEventListener("click", () => play(s.number));
            b.addEventListener("keydown", (e) => { if (e.key === "Enter" || e.key === " ") { e.preventDefault(); play(s.number); } });
            li.append(b);
            return li;
          }));
          const on = list.querySelector(".qr-item.on");
          if (on && !q) on.scrollIntoView({ block: "nearest" });
        }

        // opts.bismillah: Sara says Bismillah first (not before At-Tawbah, which has none).
        async function play(n, opts = {}) {
          if (!(await load())) return;
          n = Number(n);
          if (!surah(n)) return;
          const { bismillah = true, at = 0 } = opts;
          if (typeof stopSpeaking === "function") stopSpeaking();
          if (typeof mediaPlayer !== "undefined" && mediaPlayer.playing) mediaPlayer.stop();   // one audio at a time
          if (window.radioBox && window.radioBox.playing) window.radioBox.stop();
          switching = true;                                // ignore the old track's late "pause" event
          audio.pause();
          current = n;
          showMsg(""); showSurah(n); render();
          seek.disabled = true; seek.value = 0; fill(seek, 0); curEl.textContent = "0:00"; durEl.textContent = "0:00";
          if (bismillah && n !== 9 && typeof speakOut === "function") {
            setState("Bismillah", true);
            await speakOut(BISMILLAH);
            if (current !== n) return;                     // another surah was chosen meanwhile
          }
          switching = false;
          audio.src = reciter().server + String(n).padStart(3, "0") + ".mp3";
          if (at > 0) audio.addEventListener("loadedmetadata", () => { try { audio.currentTime = at; } catch (e) {} }, { once: true });
          setState("Load ho rahi hai…", true);
          try { await audio.play(); }
          catch (e) {
            if (current !== n) return;
            setState("", false);
            showMsg(e && e.name === "NotAllowedError" ? "Browser ne autoplay roka. ▶ dabaiye." : "Audio shuru nahi hui.", () => toggle());
          }
          mediaSession();
        }
        function toggle() {
          if (!current) { const last = store.get("last", null); return play(last ? last.n : (favs[0] || 1), { at: last ? last.t : 0 }); }
          if (audio.paused) { showMsg(""); audio.play().catch(() => showMsg("Audio shuru nahi hui.", () => play(current, { bismillah: false }))); }
          else audio.pause();
        }
        function stop() {
          audio.pause();
          if (current) store.set("last", { n: current, t: Math.floor(audio.currentTime || 0) });
          audio.removeAttribute("src"); audio.load();
          current = 0;
          setState("", false);
          seek.disabled = true; seek.value = 0; fill(seek, 0); curEl.textContent = "0:00"; durEl.textContent = "0:00";
          fill(miniBar, 0);
          showMsg(""); if (surahs.length) { showIdle(); render(); }
          mini.hidden = true;
        }
        const next = () => play(current ? (current % 114) + 1 : 1, { bismillah: false });
        const prev = () => {
          if (current && audio.currentTime > 5) { audio.currentTime = 0; return; }   // like any player: restart first
          play(current > 1 ? current - 1 : 114, { bismillah: false });
        };

        audio.addEventListener("playing", () => setState("Tilawat chal rahi hai", true));
        audio.addEventListener("pause", () => { if (current && !audio.ended && !switching) setState("Ruki hui", false); });
        audio.addEventListener("waiting", () => setState("Load ho rahi hai…", true));
        audio.addEventListener("loadedmetadata", () => { durEl.textContent = fmt(audio.duration); seek.disabled = false; });
        audio.addEventListener("timeupdate", () => {
          if (!audio.duration) return;
          const f = audio.currentTime / audio.duration;
          if (!seek.matches(":active")) { seek.value = Math.round(f * 1000); fill(seek, f); }
          curEl.textContent = fmt(audio.currentTime); fill(miniBar, f);
          const now = Date.now();
          if (now - lastSave > 5000) { lastSave = now; store.set("last", { n: current, t: Math.floor(audio.currentTime) }); }
        });
        audio.addEventListener("ended", () => {
          store.set("last", null);
          if (pressed(repeatBtn)) { audio.currentTime = 0; audio.play().catch(() => {}); return; }
          setState("Mukammal ✓", false);
          if (pressed(autoBtn)) setTimeout(() => { if (audio.ended) next(); }, 1500);
        });
        audio.addEventListener("error", () => {
          if (!current || !audio.getAttribute("src")) return;
          setState("", false);
          showMsg(navigator.onLine ? "Ye tilawat load nahi hui. Doosra qari chuniye ya dobara koshish karein."
                                   : "Internet nahi hai. Connection check karke dobara koshish karein.",
                  () => play(current, { bismillah: false, at: Math.floor(audio.currentTime || 0) }));
        });

        seek.addEventListener("input", () => {
          fill(seek, seek.value / 1000);
          if (audio.duration) curEl.textContent = fmt(audio.duration * seek.value / 1000);
        });
        seek.addEventListener("change", () => { if (audio.duration) audio.currentTime = audio.duration * seek.value / 1000; });
        volEl.addEventListener("input", () => { audio.volume = volEl.value / 100; fill(volEl, audio.volume); store.set("vol", Number(volEl.value)); });
        fill(volEl, audio.volume);
        for (const b of [repeatBtn, autoBtn]) b.addEventListener("click", () => {
          const on = !pressed(b); b.setAttribute("aria-pressed", String(on));
          store.set(b === repeatBtn ? "repeat" : "auto", on);
        });
        reciterSel.addEventListener("change", () => {
          reciterId = reciterSel.value; store.set("reciter", reciterId);
          if (current) play(current, { bismillah: false, at: 0 }); else showIdle();
        });
        searchEl.addEventListener("input", render);
        win.querySelectorAll(".qr-tabs button").forEach(b => b.addEventListener("click", () => {
          tab = b.dataset.tab;
          win.querySelectorAll(".qr-tabs button").forEach(x => { x.classList.toggle("on", x === b); x.setAttribute("aria-selected", String(x === b)); });
          render();
        }));
        resumeEl.addEventListener("click", () => { const l = store.get("last", null); if (l) play(l.n, { at: l.t }); });
        playBtn.addEventListener("click", toggle);
        miniPlay.addEventListener("click", toggle);
        $("quranPrev").addEventListener("click", prev);
        $("quranNext").addEventListener("click", next);
        win.querySelector("[data-close]").addEventListener("click", stop);   // closing ends the recitation
        // Keyboard (when the window has focus, not while typing): Space = play/pause, ←/→ = 10 s.
        win.addEventListener("keydown", (e) => {
          if (e.target.closest("input, select, textarea")) return;
          if (e.key === " " && !e.target.closest("button, [role=button]")) { e.preventDefault(); toggle(); }
          else if (e.key === "ArrowRight" && current) audio.currentTime = Math.min(audio.duration || 0, audio.currentTime + 10);
          else if (e.key === "ArrowLeft" && current) audio.currentTime = Math.max(0, audio.currentTime - 10);
        });

        // Headset / keyboard media keys and the Windows media overlay.
        function mediaSession() {
          if (!("mediaSession" in navigator) || !current) return;
          const s = surah(current);
          try {
            navigator.mediaSession.metadata = new MediaMetadata({ title: "Surah " + s.name + " (" + s.arabic + ")", artist: "Sheikh " + reciter().name, album: "Al-Qur'an al-Kareem" });
            navigator.mediaSession.setActionHandler("play", toggle);
            navigator.mediaSession.setActionHandler("pause", toggle);
            navigator.mediaSession.setActionHandler("previoustrack", prev);
            navigator.mediaSession.setActionHandler("nexttrack", next);
            navigator.mediaSession.setActionHandler("seekto", (d) => { if (d.seekTime != null) audio.currentTime = d.seekTime; });
          } catch (e) {}
        }

        // ▁ Minimise: hide the window, keep the recitation playing, show the mini player.
        $("quranMin").addEventListener("click", () => {
          win.hidden = true;
          miniTitle.textContent = current ? "Surah " + surah(current).name : "Quran";
          mini.hidden = false;
        });
        $("quranMiniOpen").addEventListener("click", () => { if (w) w.open(); });
        $("quranMiniStop").addEventListener("click", stop);
        // ⛶ Full screen: the recitation stage (big Arabic name + controls).
        $("quranFull").addEventListener("click", () => {
          if (document.fullscreenElement) { document.exitFullscreen().catch(() => {}); return; }
          const st = $("quranStage");
          (st.requestFullscreen ? st.requestFullscreen() : Promise.reject()).catch(() => {});
        });
        setState("", false);

        const w = toolWin("quranWin", "quranBtn", () => { mini.hidden = true; load(); });
        return {
          open: async () => { if (w) w.open(); await load(); },
          playSurah: async (n, opts) => { if (w) w.open(); await play(n, opts); },
          // Older voice payloads name a YouTube favourite: play that surah's audio.
          async playVideo(videoId) {
            await load();
            const v = videos.find(s => s.video_id === videoId);
            if (v && v.surah) { if (w) w.open(); play(v.surah); }
            return !!(v && v.surah);
          },
          has: (videoId) => videos.some(s => s.video_id === videoId),
          load, stop, toggle,
          get playing() { return window.quranPlaying; },
        };
      })();
      if (window.quranBox) window.quranBox.load();

      // --- Calculator: keypad + keyboard; safe parser (no eval) -----------------
      (() => {
        const exprEl = document.getElementById("calcExpr");
        const outEl = document.getElementById("calcOut");
        const histEl = document.getElementById("calcHist");
        const keys = document.getElementById("calcKeys");
        if (!keys) return;
        let expr = "", justEvaluated = false;

        // Recursive-descent parser: + - * / ( ), unary minus, postfix % (= /100).
        function evaluate(src) {
          let i = 0;
          const peek = () => src[i], eat = (c) => (src[i] === c ? (i++, true) : false);
          function number() {
            const m = /^[0-9]*\\.?[0-9]+|^[0-9]+\\.?/.exec(src.slice(i));
            if (!m) throw new Error("Invalid");
            i += m[0].length;
            return parseFloat(m[0]);
          }
          function factor() {
            let v;
            if (eat("-")) return -factor();
            if (eat("+")) return factor();
            if (eat("(")) { v = expression(); if (!eat(")")) throw new Error("Missing )"); }
            else v = number();
            while (eat("%")) v /= 100;
            return v;
          }
          function term() {
            let v = factor();
            for (;;) {
              if (eat("*")) v *= factor();
              else if (eat("/")) { const d = factor(); if (d === 0) throw new Error("Can't divide by 0"); v /= d; }
              else return v;
            }
          }
          function expression() {
            let v = term();
            for (;;) {
              if (eat("+")) v += term();
              else if (eat("-")) v -= term();
              else return v;
            }
          }
          const v = expression();
          if (i < src.length) throw new Error("Invalid");
          if (!Number.isFinite(v)) throw new Error("Too large");
          return Math.round(v * 1e10) / 1e10;
        }
        const pretty = s => s.replace(/\\*/g, "×").replace(/\\//g, "÷").replace(/-/g, "−");
        function show(out, err) {
          exprEl.textContent = pretty(expr);
          outEl.textContent = out;
          outEl.classList.toggle("err", !!err);
        }
        function preview() {
          if (!expr) return show("0");
          try { show(String(evaluate(expr))); } catch (e) { show(pretty(expr)); }
        }
        function press(k) {
          if (k === "C") { expr = ""; justEvaluated = false; return preview(); }
          if (k === "Backspace") { expr = expr.slice(0, -1); return preview(); }
          if (k === "=" || k === "Enter") {
            if (!expr) return;
            try {
              const v = evaluate(expr);
              const line = document.createElement("div");
              line.textContent = pretty(expr) + " = " + v;
              line.addEventListener("click", () => { expr = String(v); preview(); });
              histEl.prepend(line);
              while (histEl.children.length > 8) histEl.lastChild.remove();
              exprEl.textContent = pretty(expr) + " =";
              outEl.textContent = String(v); outEl.classList.remove("err");
              expr = String(v); justEvaluated = true;
            } catch (e) { show(e.message, true); }
            return;
          }
          if (!/^[0-9.+\\-*/()%]$/.test(k)) return;
          if (justEvaluated && /[0-9.(]/.test(k)) expr = "";   // new calculation after "="
          justEvaluated = false;
          expr += k;
          preview();
        }
        keys.addEventListener("click", (e) => { const b = e.target.closest("button[data-k]"); if (b) press(b.dataset.k); });
        document.getElementById("calcWin").addEventListener("keydown", (e) => {
          if (e.key === "Escape") return;
          const k = e.key === "x" ? "*" : e.key === "Delete" ? "C" : e.key;
          if (/^[0-9.+\\-*/()%]$/.test(k) || ["Enter", "=", "Backspace", "C"].includes(k)) { e.preventDefault(); press(k); }
        });
        const w = toolWin("calcWin", "calcBtn", () => document.getElementById("calcWin").focus());
        document.getElementById("calcWin").tabIndex = -1;
        // Voice: open the calculator, optionally solving ``e`` ("250*4/8").
        window.saraCalc = {
          show(e) {
            if (w) w.open();
            if (e) { expr = String(e).replace(/[^0-9.+\\-*/()%]/g, ""); justEvaluated = false; press("="); }
          },
        };
      })();

      // --- Globe screen: date / time / location + map box ----------------------
      (() => {
        const dateEl = document.getElementById("giDate");
        const timeEl = document.getElementById("giTime");
        const placeEl = document.getElementById("giPlace");
        const mapBtn = document.getElementById("giMapBtn");
        const mapBox = document.getElementById("giMap");
        const frame = document.getElementById("giMapFrame");
        const openLink = document.getElementById("giMapOpen");
        const foot = document.getElementById("giMapFoot");
        if (!dateEl || !mapBox) return;
        const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
        const pad = n => String(n).padStart(2, "0");
        let where = null;   // { lat, lon, place, source }

        // DD-Mon-YYYY · HH:MM:SS (local time)
        function tick() {
          const d = new Date();
          dateEl.textContent = pad(d.getDate()) + "-" + MONTHS[d.getMonth()] + "-" + d.getFullYear();
          timeEl.textContent = pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
        }
        tick();
        setInterval(tick, 1000);

        // where.precise: true once the browser gave a real position; until then
        // the IP city is shown with "≈" (it's only the internet provider's hub).
        function setWhere(lat, lon, place, source, precise, detail) {
          where = { lat, lon, place: place || "", source, precise: !!precise, detail: detail || "" };
          placeEl.textContent = where.place ? (precise ? "" : "≈ ") + where.place : lat.toFixed(4) + ", " + lon.toFixed(4);
          placeEl.title = where.detail || where.place;
          if (!mapBox.hidden) loadMap();
        }
        async function preciseFix(p) {
          const lat = p.coords.latitude, lon = p.coords.longitude;
          const src = "GPS ±" + Math.round(p.coords.accuracy) + " m";
          setWhere(lat, lon, where && where.precise ? where.place : "", src, true);
          const a = await placeFor(lat, lon);
          // Full address; the landmark is added only if the address doesn't
          // already start with it (avoids "WORLD TRADE TOWER — WORLD TRADE TOWER, ...").
          const detail = a && a.landmark && !(a.display || "").startsWith(a.landmark)
            ? a.landmark + " — " + a.display : (a && a.display) || "";
          if (a) setWhere(lat, lon, a.short + (a.country_code ? ", " + a.country_code : ""), src, true, detail);
        }
        (async () => {
          try {
            const n = await (await fetch("/netinfo")).json();
            const place = [n.city, n.country_code].filter(Boolean).join(", ");
            if (!(where && where.precise)) {
              if (n.lat != null && n.lon != null) setWhere(n.lat, n.lon, place, "IP location (approx.)", false);
              else placeEl.textContent = place ? "≈ " + place : "Location unavailable";
            }
          } catch (e) { if (!where) placeEl.textContent = "Offline"; }
        })();
        // Precise position from the browser (Wi-Fi / GPS): one fix when the page
        // loads. No continuous tracking (it used to be watchPosition).
        if (navigator.geolocation) {
          navigator.geolocation.getCurrentPosition(preciseFix, () => {},
            { enableHighAccuracy: true, timeout: 15000, maximumAge: 60000 });
        }

        function loadMap() {
          if (!where) { foot.textContent = "Locating..."; return; }
          const { lat, lon } = where, dx = 0.03, dy = 0.018;
          const src = "https://www.openstreetmap.org/export/embed.html?bbox=" +
            [lon - dx, lat - dy, lon + dx, lat + dy].map(v => v.toFixed(5)).join("%2C") +
            "&layer=mapnik&marker=" + lat.toFixed(5) + "%2C" + lon.toFixed(5);
          if (frame.src !== src) frame.src = src;
          openLink.href = "https://www.openstreetmap.org/?mlat=" + lat.toFixed(5) + "&mlon=" + lon.toFixed(5) + "#map=14/" + lat.toFixed(5) + "/" + lon.toFixed(5);
          foot.textContent = (where.detail || where.place || "").toUpperCase() + " · " +
            lat.toFixed(4) + "°, " + lon.toFixed(4) + "° · " + where.source;
          const credit = document.createElement("small");
          credit.textContent = "Map © OpenStreetMap contributors";
          foot.append(credit);
        }
        function toggleMap(show) {
          mapBox.hidden = !show;
          mapBtn.setAttribute("aria-expanded", String(show));
          if (show) loadMap();
        }
        mapBtn.addEventListener("click", () => toggleMap(mapBox.hidden));
        document.getElementById("giMapClose").addEventListener("click", () => toggleMap(false));
      })();

      // --- Globe sound: soft ambient hum + a radar ping per sweep --------------
      // Synthesised with Web Audio (no files). Starts after the first click or
      // key press (browser autoplay rule); plays only while the globe shows.
      window.saraGlobeSound = (() => {
        const btn = document.getElementById("giSoundBtn");
        const musicBtn = document.getElementById("giMusicBtn");
        const KEY = "saraGlobeSound", MUSIC_KEY = "saraGlobeMusic";
        let on = true, musicOn = true;
        try { on = localStorage.getItem(KEY) !== "off"; musicOn = localStorage.getItem(MUSIC_KEY) !== "off"; } catch (e) {}
        let ac = null, hum = null, music = null, echo = null;

        function paint() {
          if (btn) {
            btn.textContent = on ? "🔊" : "🔇";
            btn.classList.toggle("off", !on);
            btn.title = on ? "Sound effects: on" : "Sound effects: off";
          }
          if (musicBtn) {
            musicBtn.classList.toggle("off", !musicOn);
            musicBtn.title = musicOn ? "Soft music: on" : "Soft music: off";
            musicBtn.setAttribute("aria-pressed", String(musicOn));
          }
        }
        function globeVisible() {
          return noSignal.style.display !== "none" && !document.hidden;
        }
        // Part of the assistant's soundscape: silent whenever SARA Friend owns the speaker and mic
        // (the hum, music and pings would talk over Friend and be heard by Friend's microphone).
        const assistantAudio = () => !window.saraAudio || window.saraAudio.owns("assistant");
        function songPlaying() {
          try { return !!((mediaPlayer && mediaPlayer.playing) || window.quranPlaying || window.radioPlaying); } catch (e) { return !!(window.quranPlaying || window.radioPlaying); }
        }
        function ensure() {
          if (ac) return ac;
          const AC = window.AudioContext || window.webkitAudioContext;
          if (!AC) return null;
          ac = new AC();
          // Ambient hum: detuned low tones through a slowly breathing filter.
          const out = ac.createGain(); out.gain.value = 0; out.connect(ac.destination);
          const lp = ac.createBiquadFilter(); lp.type = "lowpass"; lp.frequency.value = 380; lp.Q.value = 4; lp.connect(out);
          for (const [f, type] of [[55, "sine"], [82.6, "triangle"], [110.3, "sine"]]) {
            const o = ac.createOscillator(); o.type = type; o.frequency.value = f;
            const g = ac.createGain(); g.gain.value = f > 100 ? 0.25 : 0.5;
            o.connect(g); g.connect(lp); o.start();
          }
          const lfo = ac.createOscillator(); lfo.frequency.value = 0.08;
          const lfoGain = ac.createGain(); lfoGain.gain.value = 160;
          lfo.connect(lfoGain); lfoGain.connect(lp.frequency); lfo.start();
          hum = out;

          // Music bus with a soft feedback echo for space.
          music = ac.createGain(); music.gain.value = 0; music.connect(ac.destination);
          echo = ac.createDelay(1.0); echo.delayTime.value = 0.42;
          const fb = ac.createGain(); fb.gain.value = 0.38;
          const wet = ac.createGain(); wet.gain.value = 0.5;
          const tone = ac.createBiquadFilter(); tone.type = "lowpass"; tone.frequency.value = 2200;
          echo.connect(tone); tone.connect(fb); fb.connect(echo); tone.connect(wet); wet.connect(music);
          return ac;
        }

        // --- Soft generative music: slow pad chords + gentle bells --------
        // A-minor feel; a new chord every 8 s, bells from a calm pentatonic.
        const hz = n => 440 * Math.pow(2, (n - 69) / 12);          // MIDI -> Hz
        const CHORDS = [[45, 52, 57, 60, 64], [41, 48, 57, 60, 64], [48, 55, 60, 64, 67], [43, 50, 59, 62, 67]];
        const BELLS = [69, 72, 74, 76, 79, 81, 84];                  // A C D E G A C
        let chordIdx = 0, nextChordAt = 0, nextBellAt = 0, lastBell = 3;

        function pad(notes, t0, dur) {
          for (const n of notes) {
            for (const det of [-4, 4]) {                               // two detuned voices
              const o = ac.createOscillator(), g = ac.createGain(), f = ac.createBiquadFilter();
              o.type = "triangle"; o.frequency.value = hz(n); o.detune.value = det;
              f.type = "lowpass"; f.frequency.value = 900;
              g.gain.setValueAtTime(0.0001, t0);
              g.gain.linearRampToValueAtTime(0.014, t0 + 2.5);          // slow swell
              g.gain.setValueAtTime(0.014, t0 + dur - 2);
              g.gain.linearRampToValueAtTime(0.0001, t0 + dur + 1.5);   // long release
              o.connect(f); f.connect(g); g.connect(music);
              o.start(t0); o.stop(t0 + dur + 1.6);
            }
          }
        }
        function bell(n, t0) {
          const o = ac.createOscillator(), o2 = ac.createOscillator(), g = ac.createGain();
          o.type = "sine"; o.frequency.value = hz(n);
          o2.type = "sine"; o2.frequency.value = hz(n) * 2.01;         // soft shimmer partial
          const g2 = ac.createGain(); g2.gain.value = 0.25;
          g.gain.setValueAtTime(0.0001, t0);
          g.gain.exponentialRampToValueAtTime(0.03, t0 + 0.02);
          g.gain.exponentialRampToValueAtTime(0.0001, t0 + 2.8);
          o.connect(g); o2.connect(g2); g2.connect(g);
          g.connect(music); g.connect(echo);
          o.start(t0); o2.start(t0); o.stop(t0 + 3); o2.stop(t0 + 3);
        }
        function schedule() {
          if (!ac || ac.state !== "running" || !music || !musicOn || !globeVisible() || songPlaying() || !assistantAudio()) {
            nextChordAt = 0; nextBellAt = 0;
            return;
          }
          const now = ac.currentTime, ahead = now + 0.6;
          if (!nextChordAt) { nextChordAt = now + 0.1; nextBellAt = now + 2; }
          while (nextChordAt < ahead) {
            pad(CHORDS[chordIdx], nextChordAt, 8);
            chordIdx = (chordIdx + 1) % CHORDS.length;
            nextChordAt += 8;
          }
          while (nextBellAt < ahead) {
            // Mostly small steps up or down the scale: calm, melodic.
            lastBell = Math.max(0, Math.min(BELLS.length - 1, lastBell + [-2, -1, -1, 1, 1, 2][Math.floor(Math.random() * 6)]));
            bell(BELLS[lastBell], nextBellAt);
            nextBellAt += 1.4 + Math.random() * 1.8;
          }
        }

        function update() {
          if (!ac || !hum) return;
          const st = aiVisual.state, visible = globeVisible(), mine = assistantAudio();
          if (!mine) {                                   // SARA Friend: cut at once, not a slow fade
            hum.gain.cancelScheduledValues(0); hum.gain.value = 0;
            music.gain.cancelScheduledValues(0); music.gain.value = 0;
            if (ac.state === "running") ac.suspend().catch(() => {});
            return;
          }
          hum.gain.setTargetAtTime(on && visible ? (st === "speaking" ? 0.006 : 0.018) : 0, ac.currentTime, 0.6);
          // Music: silent while listening (so the mic doesn't hear it) or when a
          // song plays; softer while Sara speaks.
          const m = musicOn && visible && !songPlaying() && st !== "listening" ? (st === "speaking" ? 0.35 : 1) : 0;
          music.gain.setTargetAtTime(m, ac.currentTime, m ? 1.2 : 0.25);
        }
        function ping() {
          if (!on || !ac || ac.state !== "running" || !globeVisible() || !assistantAudio()) return;
          const t0 = ac.currentTime;
          // Two quick tones with an echo: a classic sonar "ping".
          [[1320, 0, 0.05], [1760, 0.09, 0.03], [1320, 0.32, 0.015]].forEach(([f, dt, vol]) => {
            const o = ac.createOscillator(), g = ac.createGain();
            o.type = "sine"; o.frequency.setValueAtTime(f, t0 + dt);
            o.frequency.exponentialRampToValueAtTime(f * 0.92, t0 + dt + 0.5);
            g.gain.setValueAtTime(0.0001, t0 + dt);
            g.gain.exponentialRampToValueAtTime(vol, t0 + dt + 0.01);
            g.gain.exponentialRampToValueAtTime(0.0001, t0 + dt + 0.7);
            o.connect(g); g.connect(ac.destination);
            o.start(t0 + dt); o.stop(t0 + dt + 0.75);
          });
        }
        function wake() {
          if (!on && !musicOn) return;
          if (!assistantAudio()) return;                 // taps inside SARA Friend must not restart it
          ensure();
          if (ac && ac.state !== "running") ac.resume().catch(() => {});
          update();
        }
        ["pointerdown", "keydown"].forEach(ev => document.addEventListener(ev, wake, { passive: true }));
        if (btn) btn.addEventListener("click", (e) => {
          e.stopPropagation();
          on = !on;
          try { localStorage.setItem(KEY, on ? "on" : "off"); } catch (err) {}
          paint();
          if (on) wake(); else update();
        });
        if (musicBtn) musicBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          musicOn = !musicOn;
          try { localStorage.setItem(MUSIC_KEY, musicOn ? "on" : "off"); } catch (err) {}
          paint();
          if (musicOn) wake(); else update();
        });
        // Owner changes take effect immediately; the assistant's sound comes back when Friend closes.
        window.addEventListener("sara:audio", () => {
          if (!ac) return;
          if (assistantAudio()) { if (on || musicOn) { ac.resume().catch(() => {}); update(); } }
          else update();
        });
        setInterval(update, 500);     // follow camera on/off, tab hidden, listening / speaking
        setInterval(schedule, 200);   // music look-ahead scheduler
        paint();
        return { ping, get status() { return { ctx: ac ? ac.state : "none", hum: hum ? hum.gain.value : 0, music: music ? music.gain.value : 0 }; } };
      })();

      // --- Info card beside the face circle -----------------------------------
      // Built only from what the user types (link / name / question).
      const pcard = (() => {
        const wrap = document.querySelector(".video-wrap");
        const form = document.getElementById("pcardForm");
        const input = document.getElementById("pcardInput");
        const box = document.getElementById("pcard");
        if (!form || !box) return null;
        const SAVED = "saraCard:";

        function el(tag, cls, text) {
          const n = document.createElement(tag);
          if (cls) n.className = cls;
          if (text != null) n.textContent = text;
          return n;
        }
        function initials(name) {
          return (name || "?").split(/ +/).filter(Boolean).slice(0, 2).map(w => w[0].toUpperCase()).join("") || "?";
        }
        function saved(url) {
          try { return JSON.parse(localStorage.getItem(SAVED + url) || "null"); } catch (e) { return null; }
        }
        function save(url, data) {
          try { localStorage.setItem(SAVED + url, JSON.stringify(data)); } catch (e) {}
        }

        function open() { box.hidden = false; wrap.classList.add("has-card"); }
        function close() { box.hidden = true; box.replaceChildren(); wrap.classList.remove("has-card"); }

        function loading(q) {
          open();
          box.replaceChildren();
          const head = el("div", "pc-head");
          head.append(el("span", "pc-chip", "Looking up"), el("span", "pc-src", q.slice(0, 40)));
          box.append(head);
          for (const w of [70, 92, 55, 80]) { const s = el("div", "pc-skel"); s.style.width = w + "%"; box.append(s); }
        }

        function render(c) {
          // Details the user added for a blocked profile (e.g. LinkedIn).
          const mine = c.url ? saved(c.url) : null;
          if (mine) {
            c = { ...c, name: mine.name || c.name, headline: mine.headline || c.headline,
                  summary: mine.about || c.summary, notice: "",
                  facts: [["Company", mine.company], ["Location", mine.location]].filter(f => f[1]),
                  source: "Added by you" };
          }
          box.replaceChildren();
          const head = el("div", "pc-head");
          const chipText = c.kind === "answer" ? "AI Answer" : c.kind === "name" ? "Public info" : (c.platform || "Profile");
          head.append(el("span", "pc-chip " + (c.kind === "answer" ? "answer" : (c.platform || "")), chipText),
                      el("span", "pc-src", c.source || ""));
          const x = el("button", "pc-x", "×"); x.type = "button"; x.title = "Close"; x.onclick = close;
          head.append(x);
          box.append(head);

          const id = el("div", "pc-id");
          const shownName = c.name || (c.handle ? "@" + c.handle : "Profile");
          let av;
          if (c.image) {
            av = el("img", "pc-avatar"); av.src = c.image; av.alt = ""; av.referrerPolicy = "no-referrer";
            av.onerror = () => av.replaceWith(Object.assign(el("div", "pc-avatar", initials(shownName))));
          } else {
            av = el("div", "pc-avatar", c.kind === "answer" ? "AI" : initials(c.name || c.handle));
          }
          const who = el("div");
          who.append(el("div", "pc-name", c.kind === "answer" ? "Answer" : shownName));
          if (c.kind === "answer") who.append(el("div", "pc-headline", c.name));
          else if (c.headline) who.append(el("div", "pc-headline", c.headline));
          if (c.handle && c.name) who.append(el("div", "pc-handle", "@" + c.handle));
          id.append(av, who);
          box.append(id);

          if (c.summary) box.append(el("div", "pc-summary", c.summary));
          if (c.facts && c.facts.length) {
            const dl = el("dl", "pc-facts");
            for (const [k, v] of c.facts) dl.append(el("dt", null, k), el("dd", null, String(v)));
            box.append(dl);
          }
          if (c.notice) box.append(el("div", "pc-notice", c.notice));

          const actions = el("div", "pc-actions");
          if (c.url) {
            const a = el("a", "primary", c.kind === "profile" ? "Open profile ↗" : "Read more ↗");
            a.href = c.url; a.target = "_blank"; a.rel = "noopener";
            actions.append(a);
          }
          if (c.google) {
            const g = el("a", c.url ? "" : "primary", "Search on Google ↗");
            g.href = c.google; g.target = "_blank"; g.rel = "noopener";
            actions.append(g);
          }
          if (c.kind === "profile" && c.url) {
            const e = el("button", "", mine ? "Edit details" : "Add details"); e.type = "button";
            e.onclick = () => editForm(c, mine || {});
            actions.append(e);
          }
          box.append(actions);
          box.append(el("div", "pc-foot", "Shown from the text you entered — the face is not used for lookup."));
          if (c.blocked && !mine) editForm(c, {});
        }

        function editForm(c, cur) {
          box.querySelector(".pc-form")?.remove();
          const f = el("form", "pc-form");
          const fields = [["name", "Full name"], ["headline", "Headline, e.g. Python Developer"],
                          ["company", "Company"], ["location", "Location"]];
          for (const [k, ph] of fields) {
            const i = el("input"); i.name = k; i.placeholder = ph; i.value = cur[k] || ""; f.append(i);
          }
          const about = el("textarea"); about.name = "about"; about.placeholder = "About (optional)"; about.value = cur.about || "";
          f.append(about);
          const row = el("div", "pc-actions"); row.style.padding = "0";
          const ok = el("button", "primary", "Save to card"); ok.type = "submit";
          row.append(ok); f.append(row);
          f.onsubmit = (ev) => {
            ev.preventDefault();
            const data = Object.fromEntries(new FormData(f).entries());
            save(c.url, data);
            render(c);
          };
          box.querySelector(".pc-actions").after(f);
          f.querySelector("input").focus();
        }

        async function lookup(q) {
          q = (q || "").trim();
          if (!q) return;
          loading(q);
          try {
            const lang = isHindiUI() ? "hi" : "en";
            const r = await fetch("/profile/lookup?q=" + encodeURIComponent(q) + "&lang=" + lang);
            const d = await r.json();
            if (!d.ok) throw new Error(d.error || "lookup failed");
            render(d.card);
          } catch (e) {
            render({ kind: "name", name: q, facts: [], notice: "Couldn't fetch details right now. Try Search on Google.",
                     google: "https://www.google.com/search?q=" + encodeURIComponent(q) });
          }
        }

        // Search box: a round 🔍 button that opens on click and folds back
        // after 5 seconds without typing (any card stays open).
        const toggle = document.getElementById("pcardToggle");
        let foldTimer = null;
        function armFold() {
          clearTimeout(foldTimer);
          foldTimer = setTimeout(fold, 5000);
        }
        function unfold() {
          form.classList.remove("collapsed");
          toggle.setAttribute("aria-expanded", "true");
          toggle.setAttribute("aria-label", "Close search");
          setTimeout(() => input.focus(), 50);
          armFold();
        }
        function fold() {
          clearTimeout(foldTimer);
          form.classList.add("collapsed");
          toggle.setAttribute("aria-expanded", "false");
          toggle.setAttribute("aria-label", "Open search");
          input.blur();
        }
        toggle.addEventListener("click", () => (form.classList.contains("collapsed") ? unfold() : fold()));
        input.addEventListener("input", armFold);
        input.addEventListener("keydown", (e) => {
          if (e.key === "Escape") { e.stopPropagation(); fold(); } else armFold();
        });

        form.addEventListener("submit", (e) => { e.preventDefault(); lookup(input.value); armFold(); });
        document.addEventListener("keydown", (e) => {
          // Esc closes the card (the listening overlay handles its own Esc).
          if (e.key === "Escape" && !box.hidden && !voiceOverlay.classList.contains("active")) close();
        });
        return { lookup, close };
      })();

      startFlow();
      maybeOnboard();
    </script>
  </body>
</html>
"""

    # The dashboard page. CLOUD_MODE adds a small dismissible notice explaining
    # which desktop controls are off; the page is otherwise unchanged.
    _sara_page = _sara_html()
    if is_cloud:
        _sara_page = _with_cloud_banner(_sara_page)

    @app.get("/sara", response_class=HTMLResponse)
    def sara():
        return _sara_page

    # The SARA icon (green circle with an "S", same as the dashboard's inline
    # icon) for pages without their own <link rel="icon"> and for browsers
    # that request /favicon.ico directly. Served without login.
    @app.get("/favicon.ico")
    @app.get("/favicon.svg")
    def favicon():
        return Response(content=SARA_ICON_SVG, media_type="image/svg+xml",
                        headers={"Cache-Control": "public, max-age=86400"})

    @app.get("/logs/backend")
    def logs_backend(after: int = 0):
        return {"logs": backend_log.since(after)}

    @app.get("/events")
    def events(after_id: int = 0):
        evs = list_events(after_id)
        return {
            "events": [{"id": e.id, "ts": e.ts, "kind": e.kind, "message": e.message} for e in evs],
        }

    @app.get("/log")
    def add_log(message: str):
        ev = emit("custom", message)
        return {"ok": True, "message": ev.message, "id": ev.id}

    @app.get("/tts")
    async def tts(text: str, lang: str = "en", gender: str = "female", style: str = "", stream: int = 0,
                  voice: str = "", speed: str = ""):
        """Render text to a neural-voice MP3 (Edge TTS).

        Returns 503 if neural TTS is unavailable (not installed or no network)
        so the browser can fall back to its built-in speech synthesis.
        """
        from fastapi import Response

        from .neural_tts import speech_settings, synthesize

        if not text.strip():
            return Response(status_code=204)
        if is_cloud:
            text = text[:_MAX_TTS_CHARS]
        style = "friend" if style == "friend" else ""
        if style == "friend":
            # SARA Friend: the display text stays as written; the voice gets speech text (no markdown or
            # emoji, Roman Hindi/Urdu in the script its reader pronounces) and a voice of that language.
            from . import friend_lang as _fl
            from .neural_tts import FRIEND_SPEEDS, FRIEND_VOICES

            if lang in _fl.LANGS:
                text = _fl.speech_text(text, lang)
            fam = _fl.tts_voice_lang(lang)
            voice = voice if FRIEND_VOICES.get(voice, ("",))[0] == fam else ""
            speed = speed if speed in FRIEND_SPEEDS else "natural"
            lang = fam
            if not text.strip():
                return Response(status_code=204)
        else:
            voice, speed = "", ""
        key = (text, lang, gender, style, voice, speed, speech_settings())   # new speed/volume -> fresh audio
        cached = _tts_cache.get(key)
        if cached is not None:
            return Response(content=cached, media_type="audio/mpeg")
        if stream:
            # Progressive MP3: the browser starts playing at the first chunk. The first chunk is
            # awaited here, so a failure still answers 503 (the browser then falls back).
            from fastapi.responses import StreamingResponse

            from .neural_tts import synthesize_stream

            gen = synthesize_stream(text, lang=lang, gender=gender, style=style, voice=voice, speed=speed)
            try:
                head = await gen.__anext__()
            except Exception:  # noqa: BLE001
                return Response(status_code=503)

            async def body():
                parts = [head]
                yield head
                try:
                    async for piece in gen:
                        parts.append(piece)
                        yield piece
                except Exception:  # noqa: BLE001
                    return
                if len(_tts_cache) < _TTS_CACHE_MAX:
                    _tts_cache[key] = b"".join(parts)

            return StreamingResponse(body(), media_type="audio/mpeg", headers={"Cache-Control": "no-store"})
        try:
            audio = await synthesize(text, lang=lang, gender=gender, style=style, voice=voice, speed=speed)
        except Exception:  # noqa: BLE001
            return Response(status_code=503)
        if len(_tts_cache) < _TTS_CACHE_MAX:
            _tts_cache[key] = audio
        return Response(content=audio, media_type="audio/mpeg")

    @app.post("/run")
    def run(
        text: str,
        async_run: bool = False,
        delay_seconds: float = 0.0,
        camera_seconds: float = 10.0,
        countdown: bool = True,
        in_page: bool = False,
        reply_lang: str = "",
        allow_ai: bool = True,
    ):
        if is_cloud:
            text = text[:_MAX_COMMAND_CHARS]
            delay_seconds = min(max(delay_seconds, 0.0), 10.0)   # don't pin worker threads
        t = _normalize_text(text)

        def _maybe_countdown(delay: float) -> None:
            if delay <= 0:
                return
            steps = int(round(delay))
            current = 1
            while current <= steps:
                if t in {"open camera", "open cam", "start camera", "start cam"}:
                    emit("countdown", f"Signal in {current}s")
                sleep(1.0)
                current += 1

        if async_run:
            def _bg() -> None:
                set_muted(True)  # browser speaks; keep the server quiet
                emit("api", f"Job_Start: {text}")
                _maybe_countdown(delay_seconds)
                dispatch_command(text, camera_seconds=camera_seconds)

            threading.Thread(target=_bg, daemon=True).start()
            return {"ok": True, "message": "Job sent to background.", "text": text, "async": True, "kind": "queued"}

        _maybe_countdown(delay_seconds)
        set_muted(True)  # browser handles voice output for web requests
        try:
            r = dispatch_command(text, camera_seconds=camera_seconds, web_ui=in_page, reply_lang=reply_lang,
                                 allow_ai=allow_ai)
        finally:
            set_muted(False)
        return {"ok": r.ok, "message": r.message, "text": text, "async": False, "kind": r.kind, "data": r.data}

    # Face snapshots from the camera: saved as JPEG in captures/<YYYY-MM-DD>/
    # (on this laptop only) and listed in the Live detections log.
    captures_dir = Path(__file__).resolve().parents[2] / "captures"

    @app.post("/captures/save")
    async def captures_save(request: Request):
        import base64
        import re as _re
        from datetime import datetime as _dt

        body = await request.json()
        data_url = str(body.get("image") or "")
        if not data_url.startswith("data:image/jpeg;base64,"):
            return {"ok": False, "error": "expected a JPEG data URL"}
        raw = base64.b64decode(data_url.split(",", 1)[1])
        if len(raw) > 2_000_000:
            return {"ok": False, "error": "image too large"}
        label = _re.sub(r"[^A-Za-z0-9_]", "", str(body.get("label") or "FACE"))[:20] or "FACE"
        now = _dt.now()
        day = now.strftime("%Y-%m-%d")
        folder = captures_dir / day
        folder.mkdir(parents=True, exist_ok=True)
        name = f"{now.strftime('%H-%M-%S')}_{label}.jpg"
        (folder / name).write_bytes(raw)
        emit("face", f"Face snapshot saved: captures/{day}/{name}")
        return {"ok": True, "path": f"captures/{day}/{name}", "url": f"/captures/file/{day}/{name}"}

    @app.get("/captures/file/{day}/{name}")
    def captures_file(day: str, name: str):
        import re as _re

        from fastapi.responses import FileResponse

        if not _re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or not _re.fullmatch(r"[\w-]+\.jpg", name):
            return Response(status_code=404)
        p = captures_dir / day / name
        return FileResponse(p, media_type="image/jpeg") if p.is_file() else Response(status_code=404)

    # FM / internet radio (Radio Browser directory).
    @app.get("/radio/stations")
    def radio_stations(q: str = "", limit: int = 30):
        from . import radio

        try:
            return {"ok": True, "query": q, "stations": radio.stations(q, max(5, min(limit, 60))), "quick": radio.QUICK}
        except OSError as e:
            return {"ok": False, "error": str(e), "stations": [], "quick": radio.QUICK}

    # Playlists for the header buttons (e.g. 📖 Quran).
    @app.get("/media/list")
    def media_list(category: str = "quran"):
        from . import media

        items = media.CATEGORIES.get(category, [])
        return {"ok": bool(items), "category": category, "songs": [media.payload(s) for s in items]}

    # Skills window: everything Sara can do, with example commands.
    @app.get("/skills")
    def skills_catalog():
        from . import skills

        return skills.catalog()

    # Quran window: all 114 surahs + audio reciters (mp3quran.net).
    @app.get("/quran/catalog")
    def quran_catalog():
        from . import quran

        return quran.catalog()

    # --- Phone remote: the phone's browser sends voice / text commands ------
    # Reach it over USB (`adb reverse tcp:1309 tcp:1309`, phone opens
    # http://localhost:1309/remote) or on the same Wi-Fi / phone hotspot
    # (`serve --lan`, phone opens http://<laptop-ip>:1309/remote).
    phone_state = {"last_seen": 0.0, "device": ""}

    @app.get("/remote", response_class=HTMLResponse)
    def remote_page():
        return HTMLResponse(REMOTE_HTML)

    @app.post("/remote/ping")
    def remote_ping(device: str = ""):
        first = time.time() - phone_state["last_seen"] > 15
        phone_state.update(last_seen=time.time(), device=device[:60])
        if first:
            emit("phone", json.dumps({"event": "connected", "device": phone_state["device"]}))
        return {"ok": True}

    @app.get("/remote/status")
    def remote_status(request: Request):
        return {
            "connected": time.time() - phone_state["last_seen"] < 12,
            "device": phone_state["device"],
            "lan": os.environ.get("SARA_LAN") == "1",
            "lan_ip": _lan_ip(),
            "port": request.url.port or 1309,
        }

    @app.post("/remote/say")
    def remote_say(text: str, reply_lang: str = ""):
        """Run a phone command on the laptop; the dashboard acts on it and
        speaks the reply (via the "phone" event)."""
        text = (text or "").strip()[:500]
        if not text:
            return {"ok": False, "message": "Empty command."}
        phone_state["last_seen"] = time.time()
        set_muted(True)
        try:
            r = dispatch_command(text, web_ui=True, reply_lang=reply_lang)
        finally:
            set_muted(False)
        emit("phone", json.dumps({"event": "command", "text": text, "ok": r.ok,
                                  "message": r.message, "kind": r.kind, "data": r.data}, ensure_ascii=False))
        return {"ok": r.ok, "message": r.message, "kind": r.kind}

    return app


# Phone remote page (/remote): speak or type on the phone, Sara acts on the laptop.
REMOTE_HTML = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0b1220">
<title>Sara · Phone Remote</title>
<style>
  :root { --bg: #0b1220; --card: rgba(15, 23, 42, 0.85); --line: rgba(148, 163, 184, 0.16);
          --text: #e2e8f0; --muted: #94a3b8; --cyan: #22d3ee; --green: #34d399; --red: #f87171; }
  * { box-sizing: border-box; }
  html, body { margin: 0; background: var(--bg); color: var(--text);
    font-family: "Segoe UI", system-ui, -apple-system, Roboto, sans-serif; }
  body { min-height: 100dvh; display: flex; flex-direction: column;
    background: radial-gradient(600px 400px at 50% -10%, rgba(34, 211, 238, 0.12), transparent 70%), var(--bg); }
  header { display: flex; align-items: center; gap: 10px; padding: 14px 16px; border-bottom: 1px solid var(--line); }
  .logo { width: 34px; height: 34px; border-radius: 10px; display: grid; place-items: center; font-weight: 800;
    background: linear-gradient(135deg, #34d399, #10b981); color: #04121a; }
  .title b { display: block; font-size: 15px; letter-spacing: 1px; }
  .title span { font-size: 11px; color: var(--muted); }
  .pill { margin-left: auto; display: flex; align-items: center; gap: 6px; padding: 4px 10px; border-radius: 999px;
    border: 1px solid var(--line); font-size: 11px; color: var(--muted); }
  .pill i { width: 7px; height: 7px; border-radius: 50%; background: #64748b; }
  .pill.on { color: #a7f3d0; border-color: rgba(52, 211, 153, 0.4); }
  .pill.on i { background: var(--green); box-shadow: 0 0 8px var(--green); }
  main { flex: 1; display: flex; flex-direction: column; padding: 16px; gap: 14px; max-width: 560px; width: 100%; margin: 0 auto; }
  .lang { display: flex; gap: 6px; justify-content: center; }
  .lang button { padding: 6px 14px; border-radius: 999px; border: 1px solid var(--line); background: transparent;
    color: var(--muted); font: inherit; font-size: 12px; }
  .lang button.on { background: var(--cyan); color: #04121a; border-color: var(--cyan); font-weight: 700; }
  .micwrap { display: flex; flex-direction: column; align-items: center; gap: 10px; padding: 10px 0 4px; }
  #mic { width: 132px; height: 132px; border-radius: 50%; border: 0; cursor: pointer;
    background: radial-gradient(circle at 35% 30%, #67e8f9, #0ea5e9 60%, #0369a1);
    box-shadow: 0 12px 40px rgba(14, 165, 233, 0.45); display: grid; place-items: center; color: #04121a; }
  #mic svg { width: 54px; height: 54px; }
  #mic.on { background: radial-gradient(circle at 35% 30%, #fca5a5, #ef4444 60%, #991b1b); color: #fff;
    animation: pulse 1.3s infinite; }
  @keyframes pulse { 0% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0.6); } 70% { box-shadow: 0 0 0 22px rgba(239, 68, 68, 0); } 100% { box-shadow: 0 0 0 0 rgba(239, 68, 68, 0); } }
  #hint { font-size: 13px; color: var(--muted); text-align: center; min-height: 18px; }
  #live { font-size: 15px; color: #7dd3fc; text-align: center; min-height: 20px; font-style: italic; }
  .tip { font-size: 12px; line-height: 1.5; color: #fde68a; background: rgba(251, 191, 36, 0.08);
    border: 1px solid rgba(251, 191, 36, 0.3); border-radius: 10px; padding: 10px 12px; }
  .row { display: flex; gap: 8px; }
  #text { flex: 1; min-width: 0; height: 48px; padding: 0 14px; border-radius: 12px; border: 1px solid var(--line);
    background: rgba(0, 0, 0, 0.3); color: var(--text); font: inherit; font-size: 15px; outline: none; }
  #text:focus { border-color: var(--cyan); }
  #send { height: 48px; padding: 0 18px; border-radius: 12px; border: 0; font: inherit; font-weight: 700;
    background: linear-gradient(135deg, #34d399, #10b981); color: #04121a; }
  .chips { display: flex; flex-wrap: wrap; gap: 8px; }
  .chips button { padding: 8px 12px; border-radius: 999px; border: 1px solid var(--line); background: var(--card);
    color: var(--text); font: inherit; font-size: 12.5px; }
  .label { font-size: 10px; font-weight: 700; letter-spacing: 1.6px; color: var(--muted); text-transform: uppercase; }
  #log { display: flex; flex-direction: column; gap: 8px; }
  .msg { padding: 10px 12px; border-radius: 12px; font-size: 14px; line-height: 1.45; max-width: 88%; word-wrap: break-word; }
  .me { align-self: flex-end; background: rgba(34, 211, 238, 0.14); border: 1px solid rgba(34, 211, 238, 0.35); }
  .sara { align-self: flex-start; background: var(--card); border: 1px solid var(--line); }
  .sara.err { border-color: rgba(248, 113, 113, 0.45); }
  .msg small { display: block; font-size: 10px; color: var(--muted); margin-top: 4px; }
</style>
</head>
<body>
<header>
  <div class="logo">S</div>
  <div class="title"><b>SARA</b><span>Phone remote</span></div>
  <div class="pill" id="pill"><i></i><span id="pillText">Connecting...</span></div>
</header>
<main>
  <div class="lang" role="group" aria-label="Language">
    <button type="button" data-lang="hi-IN" class="on">हिंदी / Hinglish</button>
    <button type="button" data-lang="en-IN">English</button>
  </div>

  <div class="micwrap">
    <button id="mic" type="button" aria-label="Tap and speak">
      <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="2" width="6" height="12" rx="3"/><path d="M5 10a7 7 0 0 0 14 0M12 17v4M8 21h8"/></svg>
    </button>
    <div id="hint">Tap the mic and speak · Mic dabaiye aur boliye</div>
    <div id="live"></div>
  </div>
  <div class="tip" id="tip" hidden>
    Is connection par phone ka direct mic browser allow nahi karta. Neeche box mein
    <b>keyboard ka 🎤 (voice typing)</b> dabaiye aur boliye, phir <b>Send</b>.
    Ya USB cable se jodiye (laptop par 📱 Phone window dekhiye), tab bada mic button chalega.
  </div>

  <div class="row">
    <input id="text" type="text" placeholder="Type or speak a command..." autocomplete="off" enterkeyhint="send">
    <button id="send" type="button">Send</button>
  </div>

  <div class="label">Quick commands</div>
  <div class="chips">
    <button type="button" data-cmd="notebook kholo">📒 Notebook kholo</button>
    <button type="button" data-fill="notebook me likho: ">✍️ Notebook me likho…</button>
    <button type="button" data-cmd="notes whatsapp pe bhejo">📤 Notes WhatsApp pe bhejo</button>
    <button type="button" data-cmd="quran sunao">📖 Quran</button>
    <button type="button" data-cmd="calculator kholo">🧮 Calculator</button>
    <button type="button" data-cmd="aaj ka mausam kaisa hai">🌤️ Mausam</button>
    <button type="button" data-cmd="news dikhao">📰 News</button>
  </div>

  <div class="label">Conversation</div>
  <div id="log"></div>
</main>
<script>
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  const mic = document.getElementById("mic"), live = document.getElementById("live");
  const hint = document.getElementById("hint"), input = document.getElementById("text");
  const log = document.getElementById("log");
  let lang = localStorage.getItem("remoteLang") || "hi-IN", rec = null, listening = false;

  document.querySelectorAll(".lang button").forEach(b => {
    b.classList.toggle("on", b.dataset.lang === lang);
    b.onclick = () => {
      lang = b.dataset.lang; localStorage.setItem("remoteLang", lang);
      document.querySelectorAll(".lang button").forEach(x => x.classList.toggle("on", x === b));
    };
  });

  function add(cls, text, note) {
    const d = document.createElement("div");
    d.className = "msg " + cls;
    d.textContent = text;
    if (note) { const s = document.createElement("small"); s.textContent = note; d.append(s); }
    log.prepend(d);
  }

  async function say(text) {
    text = (text || "").trim();
    if (!text) return;
    add("me", text);
    input.value = "";
    try {
      const r = await (await fetch("/remote/say?text=" + encodeURIComponent(text) + "&reply_lang=" + (lang.startsWith("hi") ? "hi" : "en"), { method: "POST" })).json();
      add("sara" + (r.ok ? "" : " err"), r.message || "Done.", "Sara (laptop par bhi bol rahi hai)");
    } catch (e) {
      add("sara err", "Laptop se connection nahi hua. Sara chal rahi hai?");
    }
  }

  // Big mic: the phone's own speech recognition (needs a secure page:
  // http://localhost via USB works; plain http over Wi-Fi doesn't).
  const micOk = !!SR && window.isSecureContext;
  if (!micOk) {
    document.getElementById("tip").hidden = false;
    hint.textContent = "Keyboard ka 🎤 use karein (neeche box mein)";
    mic.style.opacity = 0.45;
  }
  mic.onclick = () => {
    if (!micOk) { input.focus(); return; }
    if (listening) { rec && rec.stop(); return; }
    rec = new SR();
    rec.lang = lang; rec.interimResults = true; rec.continuous = false;
    rec.onstart = () => { listening = true; mic.classList.add("on"); hint.textContent = "Sun rahi hoon... boliye"; live.textContent = ""; };
    rec.onresult = (e) => {
      let txt = "", final = false;
      for (const r of e.results) { txt += r[0].transcript; final = final || r.isFinal; }
      live.textContent = txt;
      if (final) { live.textContent = ""; say(txt); }
    };
    rec.onerror = (e) => { hint.textContent = e.error === "not-allowed" ? "Mic permission dijiye (browser settings)" : "Phir se try karein (" + e.error + ")"; };
    rec.onend = () => { listening = false; mic.classList.remove("on"); if (hint.textContent.startsWith("Sun")) hint.textContent = "Tap the mic and speak · Mic dabaiye aur boliye"; };
    rec.start();
  };

  document.getElementById("send").onclick = () => say(input.value);
  input.addEventListener("keydown", e => { if (e.key === "Enter") say(input.value); });
  document.querySelectorAll(".chips button").forEach(b => b.onclick = () => {
    if (b.dataset.cmd) say(b.dataset.cmd);
    else { input.value = b.dataset.fill; input.focus(); }
  });

  // Heartbeat: the laptop shows "Phone connected".
  const pill = document.getElementById("pill"), pillText = document.getElementById("pillText");
  const device = (navigator.userAgent.match(/\(([^;)]+);\s*([^;)]+)/) || [])[2] || "Phone";
  async function ping() {
    try {
      await fetch("/remote/ping?device=" + encodeURIComponent(device), { method: "POST" });
      pill.classList.add("on"); pillText.textContent = "Laptop connected";
    } catch (e) { pill.classList.remove("on"); pillText.textContent = "Not connected"; }
  }
  ping(); setInterval(ping, 4000);
</script>
</body>
</html>
"""


app = create_app()

