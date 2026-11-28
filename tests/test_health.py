"""Tests for the lightweight /health endpoint used by Render and cron-job.org."""

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient  # noqa: E402

from my_python_project import server  # noqa: E402


@pytest.fixture
def client(monkeypatch):
    # Don't start the Gmail/WhatsApp watchers during tests.
    monkeypatch.setenv("SMTP_PASSWORD", "")
    monkeypatch.setenv("SARA_EMAIL_ALERTS", "0")
    monkeypatch.setenv("SARA_WHATSAPP_ALERTS", "0")
    return TestClient(server.create_app())


def test_health_get_returns_200(client):
    r = client.get("/health")
    assert r.status_code == 200
    assert r.json() == {"ok": True, "status": "healthy"}
    assert r.headers["cache-control"] == "no-store"


def test_health_head_returns_200(client):
    r = client.head("/health")
    assert r.status_code == 200
    assert r.content == b""


def test_health_exposes_nothing_sensitive(client):
    body = client.get("/health").text.lower()
    for word in ("key", "token", "pin", "password", "secret", "version", "host", "ip"):
        assert word not in body


def test_health_open_even_when_pin_lock_enabled(monkeypatch):
    monkeypatch.setenv("SARA_PIN", "4321")
    monkeypatch.setenv("SMTP_PASSWORD", "")
    c = TestClient(server.create_app())
    assert c.get("/health").status_code == 200
    # Other routes are still protected by the PIN.
    assert c.get("/netinfo").status_code == 401


def test_health_does_not_call_ai(client, monkeypatch):
    from my_python_project import ai

    def boom(*_a, **_k):
        raise AssertionError("/health must not invoke the AI")

    for name in dir(ai):
        obj = getattr(ai, name)
        if callable(obj) and not name.startswith("__") and getattr(obj, "__module__", "") == ai.__name__:
            monkeypatch.setattr(ai, name, boom)
    assert client.get("/health").status_code == 200
