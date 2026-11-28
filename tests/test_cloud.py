"""LOCAL_MODE / CLOUD_MODE: mode detection, desktop-command blocking, auth,
rate limiting and security headers for the Render deployment."""

from __future__ import annotations

import hashlib

import pytest

from my_python_project import cloud, security

# --- mode detection ------------------------------------------------------------


@pytest.fixture
def clean_env(monkeypatch):
    for k in ("SARA_MODE", "RENDER", "RENDER_SERVICE_ID"):
        monkeypatch.delenv(k, raising=False)
    return monkeypatch


def test_default_is_local(clean_env):
    assert cloud.mode() == cloud.LOCAL_MODE
    assert not cloud.is_cloud()


def test_explicit_cloud(clean_env):
    clean_env.setenv("SARA_MODE", "CLOUD")
    assert cloud.is_cloud()


def test_render_is_auto_detected(clean_env):
    clean_env.setenv("RENDER", "true")
    assert cloud.is_cloud()


def test_explicit_local_overrides_render(clean_env):
    clean_env.setenv("RENDER", "true")
    clean_env.setenv("SARA_MODE", "local")
    assert not cloud.is_cloud()


@pytest.mark.parametrize("path", ["/bluetooth", "/bluetooth/scan", "/ac/state", "/ac/ask",
                                  "/schedule", "/schedule/whatsapp", "/notes/send",
                                  "/captures/save", "/remote", "/remote/say"])
def test_desktop_paths_are_blocked(path):
    assert cloud.is_blocked_path(path)


@pytest.mark.parametrize("path", ["/", "/sara", "/run", "/tts", "/health", "/notes",
                                  "/notes/save", "/news/headlines", "/acme", "/remoteish"])
def test_cloud_safe_paths_are_not_blocked(path):
    assert not cloud.is_blocked_path(path)


def test_desktop_only_decorator(clean_env):
    calls = []

    @cloud.desktop_only(False)
    def power_off():
        calls.append(1)
        return True

    assert power_off() is True
    clean_env.setenv("SARA_MODE", "cloud")
    assert power_off() is False
    assert calls == [1]


# --- command routing in CLOUD_MODE ------------------------------------------------


@pytest.fixture
def cloud_mode(clean_env):
    clean_env.setenv("SARA_MODE", "cloud")
    from my_python_project import actions

    clean_env.setattr(actions, "speak", lambda *a, **k: False)
    return clean_env


BLOCKED = {
    "shutdown karo": "System power control",
    "system restart karo": "System power control",
    "lock the system": "System power control",
    "open chrome": "Opening desktop apps",
    "chrome band karo": "Closing desktop apps",
    "whatsapp 9876543210 hello bhejo": "WhatsApp",
    "bluetooth on karo": "Bluetooth",
    "ac chalao": "AC control",
    "matrix animation chalao": "The full-screen animation",
    "D drive ke folders dikhao": "Browsing this computer's files",
    "desktop par test naam ka folder banao": "Creating files and folders",
}


@pytest.mark.parametrize("text,feature", BLOCKED.items())
def test_cloud_blocks_desktop_commands(cloud_mode, text, feature):
    from my_python_project import actions, apps, system, whatsapp

    def boom(*_a, **_k):
        raise AssertionError("desktop side effect reached in CLOUD_MODE")

    for mod, name in ((system, "request_power"), (system, "do_lock"), (apps, "launch_app"),
                      (apps, "close_by_name"), (whatsapp, "handle_whatsapp")):
        cloud_mode.setattr(mod, name, boom)

    assert actions._cloud_blocked_feature(text) == feature
    r = actions.dispatch_command(text, web_ui=True)
    assert r.ok is False
    assert "own computer" in r.message or "अपने कंप्यूटर" in r.message


@pytest.mark.parametrize("text", [
    "hello", "toss a coin", "12 plus 5 kitna hai", "aaj ka mausam kaisa hai",
    "news dikhao", "quran sunao", "open youtube", "shutdown kaise karte hain",
])
def test_cloud_allows_safe_commands(cloud_mode, text):
    from my_python_project import actions

    assert actions._cloud_blocked_feature(text) is None


def test_cloud_reply_follows_language(cloud_mode):
    from my_python_project import actions

    r = actions.dispatch_command("shutdown karo", web_ui=True, reply_lang="hi")
    assert "कंप्यूटर" in r.message


def test_local_mode_still_reaches_desktop_handlers(clean_env):
    from my_python_project import actions, system

    clean_env.setattr(actions, "speak", lambda *a, **k: False)
    seen = []
    clean_env.setattr(system, "request_power",
                      lambda kind, **k: seen.append(kind) or "Shutting down after confirmation")
    actions.dispatch_command("shutdown karo", web_ui=True)
    system.clear_pending()
    assert seen == ["shutdown"]


def test_low_level_guards_are_noops_in_cloud(cloud_mode):
    from my_python_project import apps, filesystem, system, whatsapp

    assert system.do_shutdown(0) is False
    assert system.do_restart(0) is False
    assert apps.launch_app({"label": "x", "candidates": []}) is False
    ok, msg = whatsapp.send_message("9876543210", "hi")
    assert ok is False and "own computer" in msg
    ok, _ = filesystem.create_entry("evil", "/tmp")
    assert ok is False


# --- HTTP server --------------------------------------------------------------------

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from my_python_project import server  # noqa: E402

GOOD_PIN = "correct-horse-42"


def _client(monkeypatch, *, mode="cloud", pin=GOOD_PIN, **env) -> TestClient:
    monkeypatch.setenv("SARA_MODE", mode)
    monkeypatch.setenv("SARA_PIN", pin)        # "" still shadows any local .env value
    monkeypatch.setenv("SARA_SECRET_KEY", "test-secret")
    for k, v in env.items():
        monkeypatch.setenv(k, str(v))
    # https so the Secure cookie set in CLOUD_MODE is sent back.
    return TestClient(server.create_app(), base_url="https://testserver")


def _login(c: TestClient, pin: str = GOOD_PIN):
    return c.post("/login", data={"pin": pin}, follow_redirects=False)


@pytest.mark.parametrize("pin", ["", "1234", "12345"])
def test_cloud_without_strong_pin_fails_closed(monkeypatch, pin):
    c = _client(monkeypatch, pin=pin)
    assert c.get("/health").status_code == 200
    for path in ("/", "/sara", "/login", "/run?text=hi", "/notes"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code == 503, path
        assert "SARA_PIN" in r.text


def test_cloud_minimum_pin_length_is_six():
    assert cloud.CLOUD_MIN_PIN_LENGTH == 6


def test_cloud_accepts_six_character_pin(monkeypatch):
    c = _client(monkeypatch, pin="482915")
    assert c.get("/sara", follow_redirects=False).headers["location"] == "/login"
    assert _login(c, "48291").headers["location"] == "/login?error=1"
    assert _login(c, "482915").headers["location"] == "/sara"
    assert c.get("/sara").status_code == 200


def test_cloud_misconfigured_message_mentions_six(monkeypatch):
    r = _client(monkeypatch, pin="12345").get("/sara")
    assert r.status_code == 503 and "at least 6 characters" in r.text


def test_login_page_minlength_cloud_only(monkeypatch):
    page = _client(monkeypatch).get("/login").text
    assert 'minlength="6"' in page and "required" in page
    local = _client(monkeypatch, mode="local", pin="1234").get("/login").text
    assert "minlength" not in local


def test_cloud_login_flow_and_banner(monkeypatch):
    c = _client(monkeypatch)
    r = c.get("/", follow_redirects=False)
    assert r.status_code in (302, 307) and r.headers["location"] == "/login"
    assert c.get("/sara", follow_redirects=False).headers["location"] == "/login"
    assert c.get("/notes").status_code == 401

    bad = _login(c, "wrong-pin-000")
    assert bad.headers["location"] == "/login?error=1"

    ok = _login(c)
    assert ok.status_code == 303 and ok.headers["location"] == "/sara"
    cookie = ok.headers["set-cookie"].lower()
    assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie

    page = c.get("/sara")
    assert page.status_code == 200
    assert "saraCloudNote" in page.text and "Cloud mode" in page.text
    assert c.get("/session").json()["mode"] == "cloud"


def test_cloud_blocks_desktop_routes_after_login(monkeypatch):
    c = _client(monkeypatch)
    _login(c)
    for method, path in (("get", "/bluetooth/state"), ("post", "/bluetooth/scan"),
                         ("get", "/ac/state"), ("post", "/notes/send?name=x"),
                         ("get", "/schedule"), ("post", "/remote/say?text=hi")):
        r = getattr(c, method)(path)
        assert r.status_code == 403, path
        assert r.json()["mode"] == "cloud"


def test_cloud_hides_api_docs(monkeypatch):
    c = _client(monkeypatch)
    _login(c)
    for path in ("/docs", "/redoc", "/openapi.json"):
        assert c.get(path).status_code == 404


def test_security_headers(monkeypatch):
    c = _client(monkeypatch)
    for path in ("/health", "/login"):
        h = c.get(path).headers
        assert h["x-content-type-options"] == "nosniff"
        assert h["x-frame-options"] == "SAMEORIGIN"
        assert "microphone=(self)" in h["permissions-policy"]
        assert h["strict-transport-security"].startswith("max-age=")


def test_local_mode_has_no_hsts_and_keeps_docs(monkeypatch):
    c = _client(monkeypatch, mode="local", pin="")
    assert "strict-transport-security" not in c.get("/health").headers
    assert c.get("/openapi.json").status_code == 200


def test_old_unsigned_pin_hash_cookie_is_rejected(monkeypatch):
    c = _client(monkeypatch)
    legacy = hashlib.sha256(f"sara-pin::{GOOD_PIN}".encode()).hexdigest()
    c.cookies.set("sara_auth", legacy)
    assert c.get("/notes").status_code == 401


def test_login_brute_force_lockout(monkeypatch):
    c = _client(monkeypatch)
    for _ in range(5):
        assert _login(c, "nope-nope").headers["location"] == "/login?error=1"
    # Even the right PIN is refused while locked out.
    assert _login(c).headers["location"] == "/login?error=2"
    assert "Too many attempts" in c.get("/login?error=2").text


def test_login_global_cap_stops_ip_rotation(monkeypatch):
    c = _client(monkeypatch)
    for i in range(30):
        c.post("/login", data={"pin": "guess"}, headers={"X-Forwarded-For": f"10.0.0.{i}"},
               follow_redirects=False)
    r = c.post("/login", data={"pin": GOOD_PIN}, headers={"X-Forwarded-For": "10.9.9.9"},
               follow_redirects=False)
    assert r.headers["location"] == "/login?error=2"


def test_heavy_endpoint_rate_limit(monkeypatch):
    c = _client(monkeypatch, SARA_HEAVY_RATE_LIMIT=2)
    _login(c)
    monkeypatch.setattr(server, "dispatch_command", _fake_dispatch)
    assert c.post("/run?text=hello").status_code == 200
    assert c.post("/run?text=hello").status_code == 200
    r = c.post("/run?text=hello")
    assert r.status_code == 429
    assert int(r.headers["retry-after"]) >= 1


def test_daily_ai_budget(monkeypatch):
    c = _client(monkeypatch, SARA_AI_DAILY_LIMIT=1)
    _login(c)
    monkeypatch.setattr(server, "dispatch_command", _fake_dispatch)
    assert c.post("/run?text=hello").status_code == 200
    r = c.post("/run?text=hello")
    assert r.status_code == 429 and "Daily AI" in r.json()["error"]


def test_general_rate_limit(monkeypatch):
    c = _client(monkeypatch, SARA_RATE_LIMIT=3)
    codes = [c.get("/login").status_code for _ in range(4)]
    assert codes == [200, 200, 200, 429]
    assert c.get("/health").status_code == 200       # monitors are never throttled


def test_oversized_body_rejected(monkeypatch):
    c = _client(monkeypatch)
    _login(c)
    r = c.post("/notes/save", content=b"x" * 1_000_001, headers={"content-type": "application/json"})
    assert r.status_code == 413


def test_cloud_caps_command_length(monkeypatch):
    c = _client(monkeypatch)
    _login(c)
    seen = []

    def fake(text, **_k):
        seen.append(text)
        return _fake_dispatch(text)

    monkeypatch.setattr(server, "dispatch_command", fake)
    c.post("/run", params={"text": "a" * 5000})
    assert len(seen[0]) == server._MAX_COMMAND_CHARS


def test_factory_app_serves_root_redirect(monkeypatch):
    """Regression: `/` used to be registered only on the module-level app, so
    `uvicorn ...:create_app --factory` returned 404 for the home page."""
    c = _client(monkeypatch, mode="local", pin="")
    for path in ("/", "/ui"):
        r = c.get(path, follow_redirects=False)
        assert r.status_code in (302, 307) and r.headers["location"] == "/sara"


def test_local_mode_unchanged_short_pin_and_no_limits(monkeypatch):
    c = _client(monkeypatch, mode="local", pin="1234")
    r = _login(c, "1234")
    assert r.headers["location"] == "/sara"
    assert "secure" not in r.headers["set-cookie"].lower()
    for _ in range(50):
        assert c.get("/health").status_code == 200
    assert c.get("/bluetooth/state").status_code != 403


class _R:
    ok, message, kind, data = True, "ok", "chat", None


def _fake_dispatch(text, **_k):
    return _R()


# --- security primitives --------------------------------------------------------------


def test_sliding_window_limiter():
    lim = security.SlidingWindowLimiter(2, 10)
    assert lim.hit("a", now=0)[0] and lim.hit("a", now=1)[0]
    ok, retry = lim.hit("a", now=2)
    assert not ok and 1 <= retry <= 9
    assert lim.hit("b", now=2)[0]          # separate key
    assert lim.hit("a", now=10.5)[0]       # oldest hit expired


def test_limiter_disabled_and_bounded():
    assert security.SlidingWindowLimiter(0, 60).hit("x") == (True, 0)
    lim = security.SlidingWindowLimiter(1, 60, max_keys=10)
    for i in range(50):
        lim.hit(f"k{i}", now=1)
    assert len(lim._hits) <= 11


def test_daily_budget():
    b = security.DailyBudget(2)
    assert [b.take(), b.take(), b.take()] == [True, True, False]
    assert security.DailyBudget(0).take()


def test_session_token_depends_on_secret_and_pin():
    t = security.session_token("1234", "s1")
    assert t != security.session_token("1234", "s2")
    assert t != security.session_token("1235", "s1")
    assert security.tokens_match(t, t)
    assert not security.tokens_match(None, t)
    assert not security.tokens_match("", t)


def test_client_ip():
    h = {"x-forwarded-for": "1.2.3.4, 10.0.0.1"}
    assert security.client_ip(h, "10.0.0.1", behind_proxy=True) == "1.2.3.4"
    assert security.client_ip(h, "10.0.0.1", behind_proxy=False) == "10.0.0.1"
    assert security.client_ip({}, None, behind_proxy=True) == "unknown"


def test_cli_serve_uses_port_env(monkeypatch):
    from my_python_project import cli

    monkeypatch.setenv("PORT", "10000")
    args = cli.build_parser().parse_args(["serve"])
    assert args.port == 10000
    monkeypatch.setenv("PORT", "not-a-number")
    assert cli.build_parser().parse_args(["serve"]).port == 1309


# --- SSRF guard (user-typed links in /profile/lookup) ------------------------------


@pytest.mark.parametrize("url", [
    "http://localhost:10000/health", "http://127.0.0.1/", "http://[::1]/",
    "http://169.254.169.254/latest/meta-data/", "http://10.0.0.5/", "http://192.168.1.1/",
    "http://172.16.0.1/", "http://100.64.0.1/", "http://0.0.0.0/",
    "file:///etc/passwd", "ftp://93.184.215.14/", "gopher://93.184.215.14/", "http:///nohost",
])
def test_ssrf_guard_blocks_internal_targets(url):
    assert not security.is_public_http_url(url)


def test_ssrf_guard_allows_public_ip():
    assert security.is_public_http_url("https://93.184.215.14/")   # literal: no DNS needed


def test_profile_lookup_never_fetches_internal_hosts(monkeypatch):
    from my_python_project import profile_lookup

    def boom(*_a, **_k):
        raise AssertionError("internal URL was fetched")

    monkeypatch.setattr(profile_lookup._OPENER, "open", boom)
    assert profile_lookup._get("http://169.254.169.254/latest/meta-data/") == (0, "")
    assert profile_lookup._get("http://localhost:10000/notes") == (0, "")


# --- PIN startup diagnostics & environment loading ---------------------------------


def _diag(raw_pin, **kw):
    kw.setdefault("cloud_mode", True)
    kw.setdefault("cookie_secret_present", True)
    kw.setdefault("environ", {})
    lines = cloud.auth_diagnostics(raw_pin, **kw)
    return dict(line.split("=", 1) for line in lines if "=" in line and not line.startswith("HINT")), lines


@pytest.mark.parametrize("raw,present,valid,ready", [
    (None, "false", "false", "false"),        # missing
    ("", "false", "false", "false"),          # empty
    ("   ", "false", "false", "false"),       # whitespace only
    ("12345", "true", "false", "false"),      # invalid: too short
    ("k7m2qx", "true", "true", "true"),       # valid: exactly 6
    ("  k7m2qx  ", "true", "true", "true"),   # valid, padded
])
def test_auth_diagnostics_cases(raw, present, valid, ready):
    d, lines = _diag(raw)
    assert d["SARA_PIN_PRESENT"] == present
    assert d["SARA_PIN_LENGTH_VALID"] == valid
    assert d["CLOUD_MODE_ENABLED"] == "true"
    assert d["AUTH_READY"] == ready
    assert ("cloud mode is locked" in " ".join(lines)) == (ready == "false")
    assert ("exists but is empty" in " ".join(lines)) == (raw is not None and not raw.strip())


def test_auth_diagnostics_local_mode_is_always_ready():
    d, _ = _diag(None, cloud_mode=False)
    assert d["AUTH_READY"] == "true" and d["CLOUD_MODE_ENABLED"] == "false"


def test_auth_diagnostics_cookie_secret_flag_does_not_gate_readiness():
    d, lines = _diag("k7m2qx", cookie_secret_present=False)
    assert d["COOKIE_SECRET_PRESENT"] == "false" and d["AUTH_READY"] == "true"
    assert "SARA_SECRET_KEY is not set" in " ".join(lines)


@pytest.mark.parametrize("name", ["sara_pin", "SARA_PIN ", " SARA_PIN", "SARA-PIN", "SARA_PIN_CODE", "PIN"])
def test_auth_diagnostics_flags_mistyped_names(name):
    d, lines = _diag(None, environ={name: "k7m2qx", "PATH": "/bin"})
    assert repr(name) in d["SARA_PIN_SIMILAR_NAMES"]
    assert "k7m2qx" not in " ".join(lines)
    assert "name must be exactly SARA_PIN" in " ".join(lines)


def test_auth_diagnostics_no_similar_names():
    d, _ = _diag("k7m2qx", environ={"SARA_PIN": "k7m2qx", "PATH": "/bin", "SARA_CITY": "x"})
    assert d["SARA_PIN_SIMILAR_NAMES"] == "none"


def test_startup_diagnostics_never_print_the_pin(monkeypatch, capsys):
    private_pin = "zq9Wk7mX2v"
    _client(monkeypatch, pin=private_pin)
    out = capsys.readouterr().out
    for line in ("SARA_PIN_PRESENT=true", "SARA_PIN_LENGTH_VALID=true", "COOKIE_SECRET_PRESENT=true",
                 "CLOUD_MODE_ENABLED=true", "AUTH_READY=true"):
        assert f"[sara] {line}" in out
    assert private_pin not in out and "test-" not in out
    assert str(len(private_pin)) not in out          # not even the length


def test_startup_diagnostics_report_missing_pin(monkeypatch, capsys):
    monkeypatch.delenv("SARA_PIN", raising=False)
    monkeypatch.delenv("SARA_SECRET_KEY", raising=False)
    monkeypatch.setenv("SARA_MODE", "cloud")
    monkeypatch.setattr("my_python_project.ai._load_dotenv", lambda: [])
    c = TestClient(server.create_app(), base_url="https://testserver")
    out = capsys.readouterr().out
    assert "[sara] SARA_PIN_PRESENT=false" in out
    assert "[sara] COOKIE_SECRET_PRESENT=false" in out
    assert "[sara] AUTH_READY=false" in out
    assert c.get("/health").status_code == 200
    assert c.get("/login").status_code == 503
    assert c.get("/").status_code == 503


def test_render_secret_file_dotenv_is_loaded(monkeypatch, tmp_path):
    """A PIN added as a Render Secret File (/etc/secrets/.env) is picked up,
    but a real environment variable still wins over it."""
    import os

    from my_python_project import ai

    secret_file = tmp_path / "secrets.env"
    secret_file.write_text("export SARA_PIN=k7m2qx\nSARA_CITY=FromSecretFile\n", encoding="utf-8")
    monkeypatch.setattr(ai, "_RENDER_SECRET_DOTENV", secret_file)
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SARA_PIN", raising=False)
    monkeypatch.setenv("SARA_CITY", "FromHost")
    monkeypatch.setenv("SARA_MODE", "cloud")
    monkeypatch.setenv("SARA_SECRET_KEY", "test-key")
    try:
        assert str(secret_file) in ai._load_dotenv()
        assert os.environ["SARA_PIN"] == "k7m2qx"
        assert os.environ["SARA_CITY"] == "FromHost"
        c = TestClient(server.create_app(), base_url="https://testserver")
        assert c.get("/login").status_code == 200
        assert _login(c, "k7m2qx").headers["location"] == "/sara"
    finally:
        monkeypatch.delenv("SARA_PIN", raising=False)


@pytest.mark.parametrize("path", ["/favicon.ico", "/favicon.svg"])
def test_sara_favicon_served_even_when_locked(monkeypatch, path):
    for pin in ("", GOOD_PIN):
        r = _client(monkeypatch, pin=pin).get(path)
        assert r.status_code == 200
        assert r.headers["content-type"].startswith("image/svg+xml")
        assert b'fill="#10b981"' in r.content and b">S</text>" in r.content


def test_login_page_links_sara_icon(monkeypatch):
    assert 'href="/favicon.svg"' in _client(monkeypatch).get("/login").text


def test_full_auth_flow_with_six_char_pin(monkeypatch):
    c = _client(monkeypatch, pin="k7m2qx")
    assert c.get("/health").status_code == 200
    assert c.get("/login").status_code == 200
    for bad in ("k7m2qy", "k7m2q", "", "K7M2QX"):
        assert _login(c, bad).headers["location"] == "/login?error=1"
    assert c.get("/notes").status_code == 401
    assert _login(c, "k7m2qx").headers["location"] == "/sara"
    assert c.get("/notes").status_code == 200


@pytest.mark.parametrize("raw", ["   ", "\t\n"])
def test_whitespace_only_pin_counts_as_missing(monkeypatch, raw):
    assert _client(monkeypatch, pin=raw).get("/login").status_code == 503


def test_pin_with_surrounding_whitespace_is_trimmed(monkeypatch):
    c = _client(monkeypatch, pin="  k7m2qx\n")
    assert c.get("/login").status_code == 200
    assert _login(c, "k7m2qx").headers["location"] == "/sara"


def test_dotenv_file_never_overrides_host_environment(monkeypatch, tmp_path):
    """A stray .env must not replace the value the host (Render) injects."""
    import os

    (tmp_path / ".env").write_text("SARA_PIN=123\nSARA_EXTRA_PROBE=from-file\n", encoding="utf-8")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("SARA_PIN", "k7m2qx")
    monkeypatch.delenv("SARA_EXTRA_PROBE", raising=False)
    monkeypatch.setenv("SARA_MODE", "cloud")
    c = TestClient(server.create_app(), base_url="https://testserver")
    assert os.environ["SARA_PIN"] == "k7m2qx"                 # host value kept
    assert os.environ.get("SARA_EXTRA_PROBE") == "from-file"  # file only fills gaps
    monkeypatch.delenv("SARA_EXTRA_PROBE", raising=False)
    assert c.get("/login").status_code == 200
