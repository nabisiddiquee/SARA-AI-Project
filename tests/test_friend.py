"""SARA Friend: Gemini companion backend (language, routing, privacy, safeguards,
endpoints). Gemini is always faked here: no network, no key, no cost."""

from __future__ import annotations

import base64
import json
import logging

import pytest
from fastapi.testclient import TestClient

from my_python_project import friend, server


class FakeModels:
    def __init__(self, text="Hello friend!", exc=None):
        self.text, self.exc, self.calls = text, exc, []

    def generate_content(self, *, model, contents, config):
        self.calls.append({"model": model, "contents": contents, "config": config})
        if self.exc:
            raise self.exc

        class R:
            pass

        r = R()
        r.text = self.text
        return r


class FakeClient:
    def __init__(self, models):
        self.models = models


@pytest.fixture
def gemini(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-key-not-real")
    models = FakeModels()
    monkeypatch.setattr(friend, "_client", lambda: FakeClient(models))
    return models


class ApiErr(Exception):
    def __init__(self, code, msg):
        super().__init__(msg)
        self.code = code


# --- language -----------------------------------------------------------------------


@pytest.mark.parametrize("text,lang", [
    ("Hello, how are you today?", "en"),
    ("आज मौसम कैसा है?", "hi"),
    ("آپ کیسے ہیں؟", "ur"),
    ("Kya haal hai yaar, ek kahani sunao", "hinglish"),
    ("Shukriya janab, aap bohat ache hain", "roman_ur"),
])
def test_detect_language(text, lang):
    assert friend.detect_language(text) == lang


def test_system_prompt_is_an_honest_companion():
    s = friend.build_system("auto", [])
    for must in ("AI companion", "never a human", "physically present", "emotional dependency",
                 "ORIGINAL", "Never invent live information"):
        assert must in s, must
    assert "Urdu (Nastaliq/Arabic) script" in friend.build_system("ur", [])
    assert "Devanagari" in friend.build_system("hi", [])
    assert "Reply in English." in friend.build_system("en", [])
    assert "Roman Urdu -> Roman Urdu" in friend.build_system("auto", [])


# --- routing: conversation vs actions ------------------------------------------------


@pytest.mark.parametrize("text,expect", [
    ("Camera open karo", ("camera", "open")), ("Camera chalu karo", ("camera", "open")),
    ("Open camera", ("camera", "open")), ("Camera dikhao", ("camera", "open")),
    ("Camera band karo", ("camera", "close")), ("Close camera", ("camera", "close")),
    ("Fullscreen camera", ("camera", "fullscreen")), ("Front camera kholo", ("camera", "front")),
    ("Back camera kholo", ("camera", "back")), ("Switch camera", ("camera", "switch")),
    ("Photo khicho", ("camera", "photo")), ("Take a picture", ("camera", "photo")),
    ("Mirror mode on", ("camera", "mirror")), ("Camera minimize karo", ("camera", "minimize")),
    ("Home screen kholo", ("camera", "home")), ("Mere samne kya hai?", ("camera", "vision")),
    ("What can you see?", ("camera", "vision")), ("कैमरा खोलो", ("camera", "open")),
])
def test_camera_commands(text, expect):
    a = friend.route_message(text)
    assert a and (a["type"], a.get("op")) == expect, (text, a)


@pytest.mark.parametrize("text,kind", [
    ("Mujhe Patna jana hai", "maps"), ("Patna ka route dikhao", "maps"), ("Nearby park dikhao", "maps"),
    ("Radio chalao", "run"), ("Mujhe Quran ki tilawat sunao", "open"), ("Kal ka weather kaisa hai?", "run"),
    ("Aaj market ka kya haal hai?", "run"), ("Ek note save kar do", "open"),
    ("Chalo kahin ghoomne chalte hain", "suggest_travel"), ("Weekend ka trip plan karo", "suggest_travel"),
    ("Long drive par chalein", "suggest_travel"),
])
def test_tool_requests_are_actions(text, kind):
    a = friend.route_message(text)
    assert a and a["type"] == kind, (text, a)


def test_note_save_needs_confirmation_and_route_keeps_source():
    assert friend.route_message("Ek note save kar do")["confirm"] is True
    a = friend.route_message("Noida se Patna jana hai")
    assert a["source"] == "Noida" and a["destination"] == "Patna"
    assert friend.route_message("Mujhe Patna jana hai")["source"] == ""


@pytest.mark.parametrize("text", ["Ek kahani sunao", "Koi funny joke sunao", "Urdu mein nazm sunao", "Ek ghazal sunao",
                                  "Kuch shayari sunao", "Mujhe hasaao", "Let's play a game", "Antakshari khelein",
                                  "Tell me something interesting", "Ek motivational story sunao"])
def test_entertainment_is_conversation(text):
    assert friend.route_message(text) is None


# --- privacy ------------------------------------------------------------------------


@pytest.mark.parametrize("bad", ["my password is hunter2", "PIN 0000", "api key AIzaSyDfakefakefakefakefakefake1234",
                                 "I live at 28.61291, 77.22950", "OTP 123456", "token ghp_abcdefghijklmnopqrstuv"])
def test_sensitive_memories_are_dropped(bad):
    assert friend.is_sensitive(bad)
    assert friend.clean_memories([bad, "I like ghazals"]) == ["I like ghazals"]


def test_memory_and_history_limits():
    mems = friend.clean_memories([f"likes topic {i}" for i in range(30)])
    assert len(mems) == friend.MAX_MEMORY_ITEMS
    hist = friend.clean_history([{"role": "user", "text": f"m{i}"} for i in range(50)], 6)
    assert len(hist) == 6 and hist[-1]["text"] == "m49"
    assert friend.clean_history([{"role": "assistant", "text": "x" * 5000}], 4)[0] == {"role": "model", "text": "x" * friend.MAX_MESSAGE_CHARS}


# --- Gemini calls -------------------------------------------------------------------


def test_chat_uses_gemini_with_limits_and_memories(gemini, monkeypatch):
    monkeypatch.setenv("GEMINI_MODEL", "gemini-3.5-flash-lite")
    r = friend.chat("Ek kahani sunao", history=[{"role": "user", "text": "hi"}, {"role": "model", "text": "hello"}],
                    lang="auto", memories=["Likes bedtime stories", "my pin is 1234"])
    call = gemini.calls[0]
    assert r.ok and r.text == "Hello friend!" and call["model"] == "gemini-3.5-flash-lite"
    assert len(call["contents"]) == 3
    assert call["config"].max_output_tokens == 700
    assert "Likes bedtime stories" in call["config"].system_instruction
    assert "1234" not in call["config"].system_instruction


def test_no_key_never_calls_another_provider(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    from my_python_project import ai

    monkeypatch.setattr(ai, "ask_ai", lambda *a, **k: pytest.fail("paid fallback must not be used"))
    r = friend.chat("hello")
    assert not r.ok and r.status == "no_key" and "GEMINI_API_KEY" in r.text


@pytest.mark.parametrize("code,msg,status", [
    (429, "RESOURCE_EXHAUSTED: Quota exceeded for metric generate_content_free_tier_requests, limit per day", "quota"),
    (429, "RESOURCE_EXHAUSTED: Too many requests, retry in 20s", "rate_limited"),
    (400, "INVALID_ARGUMENT: API key not valid. Please pass a valid API key. API_KEY_INVALID", "auth"),
    (401, "UNAUTHENTICATED", "auth"),
    (403, "PERMISSION_DENIED: API key not valid", "auth"),
    (404, "NOT_FOUND: models/gemini-x is not found for API version v1beta", "model_unavailable"),
    (400, "INVALID_ARGUMENT: Request contains an invalid argument.", "invalid_request"),
    (500, "INTERNAL", "service"),
    (503, "UNAVAILABLE: The model is overloaded.", "service"),
    (504, "DEADLINE_EXCEEDED", "timeout"),
])
def test_gemini_errors_are_friendly(monkeypatch, code, msg, status):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(friend, "_client", lambda: FakeClient(FakeModels(exc=ApiErr(code, msg))))
    r = friend.chat("Kya haal hai yaar")
    assert not r.ok and r.status == status
    assert r.text != friend._msg("error", "hinglish")          # a specific message, not the generic one
    if status == "quota":
        assert "quota" in r.text.lower()


class ConnectTimeout(Exception):
    pass


class ConnectError(Exception):
    pass


@pytest.mark.parametrize("exc,status", [
    (ConnectTimeout("timed out"), "timeout"),
    (ConnectError("Name or service not known"), "network"),
    (ImportError("No module named 'google.genai'"), "sdk_missing"),
])
def test_transport_errors_are_classified(monkeypatch, exc, status):
    monkeypatch.setenv("GEMINI_API_KEY", "k")

    def boom():
        raise exc

    monkeypatch.setattr(friend, "_client", boom)
    r = friend.chat("hello there")
    assert not r.ok and r.status == status


def test_diagnostic_lines_are_sanitized(monkeypatch, capsys):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFAKE-TEST-KEY-NOT-REAL-0000000000")
    monkeypatch.setattr(friend, "_client", lambda: FakeClient(FakeModels(exc=ApiErr(429, "RESOURCE_EXHAUSTED quota per day"))))
    friend.log_config()
    friend.chat("my private story about Springfield")
    out = capsys.readouterr().out
    assert "GEMINI_KEY_PRESENT=true" in out and "GEMINI_MODEL=" in out
    assert "GEMINI_REQUEST_STATUS=429" in out and "GEMINI_ERROR_CATEGORY=quota" in out and "GEMINI_QUOTA_EXCEEDED=true" in out
    assert "AIza" not in out and "Springfield" not in out


def test_client_has_a_request_timeout(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    c = friend._client()
    assert c._api_client._http_options.timeout == friend.REQUEST_TIMEOUT_MS


@pytest.mark.parametrize("status,http", [("auth", 502), ("model_unavailable", 502), ("timeout", 504), ("service", 503)])
def test_friend_chat_http_status_per_error(client, monkeypatch, status, http):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(friend, "chat", lambda *a, **k: friend.Reply(False, friend._msg(status, "en"), status))
    r = client.post("/friend/chat", json={"message": "tell me something nice"})
    assert r.status_code == http and r.json()["status"] == status and r.json()["text"] == friend._msg(status, "en")


def test_vision_sends_one_image_and_checks_size(gemini):
    img = base64.b64encode(b"\xff\xd8\xff fake jpeg").decode()
    r = friend.vision(img, "image/jpeg", "Mere samne kya hai?")
    assert r.ok and len(gemini.calls) == 1
    assert friend.vision(img, "image/gif", "x").status == "bad_image"
    big = base64.b64encode(b"x" * (friend.MAX_IMAGE_BYTES + 1)).decode()
    assert friend.vision(big, "image/jpeg", "x").status == "too_large"


def test_failures_log_no_content(monkeypatch, caplog):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(friend, "_client", lambda: FakeClient(FakeModels(exc=ApiErr(500, "boom"))))
    seen = []
    from my_python_project import backend_log

    monkeypatch.setattr(backend_log, "add", lambda *a, **k: seen.append(a))
    with caplog.at_level(logging.DEBUG):
        friend.chat("my secret story about Patna trip")
    assert seen and all("Patna" not in str(x) for x in seen) and "Patna" not in caplog.text


def test_budget_and_cooldown():
    b = friend.Budget(2)
    assert b.take() and b.take() and not b.take()
    assert friend.Budget(0).take()
    c = friend.Cooldown(10)
    assert c.wait_left("a") == 0 and c.wait_left("a") > 0 and c.wait_left("b") == 0


# --- endpoints ----------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("SARA_MODE", "local")
    monkeypatch.setenv("SARA_PIN", "")
    monkeypatch.setenv("SARA_FRIEND_COOLDOWN_MS", "0")
    return TestClient(server.create_app())


def test_chat_endpoint_actions_skip_the_ai(client, gemini):
    r = client.post("/friend/chat", json={"message": "Camera open karo"}).json()
    assert r["status"] == "action" and r["action"] == {"type": "camera", "op": "open"}
    r = client.post("/friend/chat", json={"message": "Nearby park dikhao"}).json()
    assert r["action"]["type"] == "maps" and r["action"]["google_url"].startswith("https://www.google.com/maps/")
    assert gemini.calls == []


def test_chat_endpoint_conversation_and_travel_suggestion(client, gemini):
    r = client.post("/friend/chat", json={"message": "Ek kahani sunao", "lang": "hi"}).json()
    assert r["ok"] and r["text"] == "Hello friend!" and r["model"]
    r = client.post("/friend/chat", json={"message": "Chalo kahin ghoomne chalte hain"}).json()
    assert r["ok"] and r["suggest"][0]["app"] == "maps"


def test_chat_endpoint_quota_and_validation(client, monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "k")
    monkeypatch.setattr(friend, "_client", lambda: FakeClient(FakeModels(exc=ApiErr(429, "RESOURCE_EXHAUSTED quota"))))
    res = client.post("/friend/chat", json={"message": "hello"})
    assert res.status_code == 429 and res.json()["status"] == "quota"
    assert client.post("/friend/chat", json={"message": ""}).status_code == 400
    assert client.post("/friend/chat", content=b"not json").status_code == 400


def test_daily_limit_blocks_before_gemini(monkeypatch, gemini):
    monkeypatch.setenv("SARA_MODE", "local")
    monkeypatch.setenv("SARA_PIN", "")
    monkeypatch.setenv("SARA_FRIEND_DAILY_LIMIT", "1")
    monkeypatch.setenv("SARA_FRIEND_COOLDOWN_MS", "0")
    c = TestClient(server.create_app())
    assert c.post("/friend/chat", json={"message": "hi"}).status_code == 200
    res = c.post("/friend/chat", json={"message": "hi again"})
    assert res.status_code == 429 and res.json()["status"] == "quota" and len(gemini.calls) == 1


def test_vision_endpoint_requires_consent(client, gemini):
    img = base64.b64encode(b"\xff\xd8\xff jpeg").decode()
    assert client.post("/friend/vision", json={"image": img, "mime": "image/jpeg"}).json()["status"] == "consent_required"
    assert gemini.calls == []
    r = client.post("/friend/vision", json={"image": img, "mime": "image/jpeg", "consent": True, "question": "kya hai"})
    assert r.status_code == 200 and r.json()["ok"] and len(gemini.calls) == 1


def test_config_never_exposes_the_key(client, gemini):
    d = client.get("/friend/config").json()
    assert d["enabled"] is True and d["model"] == friend.DEFAULT_MODEL
    assert "test-key-not-real" not in str(d)


def test_friend_endpoints_require_login_in_cloud(monkeypatch):
    monkeypatch.setenv("SARA_MODE", "cloud")
    monkeypatch.setenv("SARA_PIN", "k7m2qx")
    monkeypatch.setenv("SARA_SECRET_KEY", "t")
    c = TestClient(server.create_app(), base_url="https://testserver")
    for method, path in (("get", "/friend/config"), ("post", "/friend/chat"), ("post", "/friend/vision")):
        assert getattr(c, method)(path).status_code == 401


def test_run_can_refuse_the_ai_fallback(client, monkeypatch):
    from my_python_project import ai

    monkeypatch.setattr(ai, "ask_ai", lambda *a, **k: pytest.fail("Friend tool calls must not reach the paid AI"))
    r = client.post("/run", params={"text": "tell me a philosophical riddle about clouds", "allow_ai": "false", "in_page": "true"})
    assert r.status_code == 200 and r.json()["ok"] is False


def test_bluetooth_state_in_cloud_says_desktop_only(monkeypatch):
    # The page stops polling /bluetooth/state when it sees mode == "cloud".
    monkeypatch.setenv("SARA_MODE", "cloud")
    monkeypatch.setenv("SARA_PIN", "k7m2qx")
    monkeypatch.setenv("SARA_SECRET_KEY", "t")
    from my_python_project import bluetooth

    monkeypatch.setattr(bluetooth, "state", lambda: pytest.fail("cloud must not query Bluetooth"))
    c = TestClient(server.create_app(), base_url="https://testserver")
    c.post("/login", data={"pin": "k7m2qx"})
    r = c.get("/bluetooth/state")
    assert r.status_code == 403 and r.json()["mode"] == "cloud" and r.json()["ok"] is False


def test_bluetooth_state_local_mode_unchanged(client, monkeypatch):
    from my_python_project import bluetooth

    monkeypatch.setattr(bluetooth, "state", lambda: {"available": True, "paired": []})
    assert client.get("/bluetooth/state").json() == {"available": True, "paired": []}


# --- the real SDK client lifecycle (earlier tests mocked the whole SDK and hid a production bug) -------

def _fake_google(monkeypatch, status, body, *, get_body=None):
    """Only the wire is faked (the transport of whichever httpx the SDK picked): the real google-genai
    Client, its lifecycle and its error mapping all run, and no request ever leaves the machine."""
    import importlib

    monkeypatch.setenv("GEMINI_API_KEY", "AIzaFAKE-TEST-KEY-NOT-REAL-0000000000")
    sent = []
    for name in ("httpx", "httpx2"):
        try:
            lib = importlib.import_module(name)
        except ImportError:
            continue

        def handle(self, request, _lib=lib):
            sent.append(str(request.url))
            if request.method == "GET" and get_body is not None:
                return _lib.Response(200, json=get_body, request=request)
            return _lib.Response(status, json=body, request=request)

        monkeypatch.setattr(lib.HTTPTransport, "handle_request", handle)
    return sent


_OK_BODY = {"candidates": [{"content": {"role": "model", "parts": [{"text": "Hello from the fake Google"}]},
                            "finishReason": "STOP"}]}


def test_real_sdk_client_is_not_closed_before_the_request_is_sent(monkeypatch):
    # Regression: `_client().models.generate_content(...)` closed the temporary Client first, so every
    # call died locally with "RuntimeError: Cannot send a request, as the client has been closed".
    sent = _fake_google(monkeypatch, 200, _OK_BODY)
    r = friend.chat("Hello there", settings=friend.Settings.from_env())
    assert sent, "the request never left the application"
    assert r.ok and r.status == "ok" and "fake Google" in r.text


def test_real_sdk_vision_request_is_sent_too(monkeypatch):
    import base64

    sent = _fake_google(monkeypatch, 200, _OK_BODY)
    png = base64.b64encode(b"\x89PNG\r\n\x1a\n" + b"0" * 64).decode()
    r = friend.vision(png, "image/png", "what is this?", settings=friend.Settings.from_env())
    assert sent and r.ok


@pytest.mark.parametrize("status,body,cat", [
    (400, {"error": {"code": 400, "message": "API key not valid. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}}, "auth"),
    (403, {"error": {"code": 403, "message": "denied", "status": "PERMISSION_DENIED"}}, "auth"),
    (404, {"error": {"code": 404, "message": "models/x is not found", "status": "NOT_FOUND"}}, "model_unavailable"),
    (429, {"error": {"code": 429, "message": "Quota exceeded for metric per day", "status": "RESOURCE_EXHAUSTED"}}, "quota"),
    (503, {"error": {"code": 503, "message": "overloaded", "status": "UNAVAILABLE"}}, "service"),
])
def test_real_sdk_upstream_errors_keep_their_category_and_status(monkeypatch, capsys, status, body, cat):
    _fake_google(monkeypatch, status, body)
    r = friend.chat("a private message about my day", settings=friend.Settings.from_env())
    out = capsys.readouterr().out
    assert not r.ok and r.status == cat, (r.status, out)
    assert f"GEMINI_UPSTREAM_HTTP_STATUS={status}" in out and "GEMINI_EXCEPTION_TYPE=" in out
    assert f"GEMINI_ERROR_CATEGORY={cat}" in out and "GEMINI_SDK_VERSION=" in out and "GEMINI_KEY_PRESENT=true" in out
    assert "GEMINI_ERROR_MESSAGE=" in out and "RuntimeError" not in out
    assert "AIza" not in out and "private message" not in out


def test_diagnostic_message_is_sanitized_and_short():
    err = RuntimeError("bad key=AIzaFAKE-TEST-KEY-NOT-REAL-0000000000&x=1 " + "z" * 500)
    msg = friend._safe_message(err)
    assert "AIza" not in msg and "key=" not in msg and len(msg) <= 200


def test_diagnose_reports_model_and_generation(monkeypatch):
    model = friend.Settings.from_env().model
    _fake_google(monkeypatch, 200, _OK_BODY, get_body={"name": "models/" + model})
    d = friend.diagnose(friend.Settings.from_env())
    assert d["key_present"] and d["model_available"] is True and d["generate_ok"] is True
    assert "AIza" not in json.dumps(d) and d["sdk_version"] != ""


def test_diagnose_route_requires_no_key_and_never_leaks(client, monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    r = client.get("/friend/diagnose")
    assert r.status_code in (200, 401)
    if r.status_code == 200:
        assert r.json()["key_present"] is False and r.json()["error_category"] == "no_key"
