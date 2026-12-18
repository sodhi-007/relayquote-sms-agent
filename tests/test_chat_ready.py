"""Public web chat: client-facing page by default, rate limits that protect the AI credit."""

from __future__ import annotations

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from app.chat_limits import WINDOW_SECONDS, check_chat_limits, client_ip
from app.config import Settings, clear_settings_cache
from test_pipeline import test_client  # noqa: F401  (fixture)


def _limits(monkeypatch: pytest.MonkeyPatch, per_ip: int = 0, per_day: int = 0, dev_key: str = "") -> None:
    monkeypatch.setenv("CHAT_MESSAGES_PER_10MIN", str(per_ip))
    monkeypatch.setenv("CHAT_NEW_CHATS_PER_DAY", str(per_day))
    if dev_key:
        monkeypatch.setenv("DEV_API_KEY", dev_key)
    clear_settings_cache()


def _say(client: TestClient, phone: str, body: str = "Hello", headers: dict | None = None) -> int:
    return client.post("/dev/simulate", json={"phone": phone, "body": body}, headers=headers or {}).status_code


def test_chat_page_is_client_facing_by_default(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PORTFOLIO_URL", "https://portfolio.example.com")
    clear_settings_cache()
    page = test_client.get("/chat").text
    assert "const DEBUG = false;" in page
    assert ">Getting started<" in page and "INITIAL_CONTACT</span>" not in page
    assert 'href="https://portfolio.example.com"' in page
    assert "Never share passwords or payment details" in page


def test_debug_view_and_portfolio_link_are_settings(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CHAT_DEBUG", "true")
    monkeypatch.setenv("PORTFOLIO_URL", "javascript:alert(1)")
    clear_settings_cache()
    page = test_client.get("/chat").text
    assert "const DEBUG = true;" in page
    assert "javascript:alert" not in page  # only http(s) links are shown


def test_messages_per_visitor_are_limited(test_client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    _limits(monkeypatch, per_ip=3, dev_key="dev-secret")
    assert [_say(test_client, "web-1") for _ in range(3)] == [200, 200, 200]
    resp = test_client.post("/dev/simulate", json={"phone": "web-1", "body": "Hello"})
    assert resp.status_code == 429 and "wait" in resp.json()["detail"]
    assert _say(test_client, "web-1", headers={"X-Api-Key": "dev-secret"}) == 200  # scripts and evals


def test_new_chats_per_day_are_limited_but_existing_chats_continue(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    _limits(monkeypatch, per_day=2)
    assert _say(test_client, "web-a") == 200
    assert _say(test_client, "web-b") == 200
    assert _say(test_client, "web-c") == 429
    assert _say(test_client, "web-a", "Speak with Angad") == 200


def test_overlong_messages_are_refused(test_client: TestClient) -> None:
    assert _say(test_client, "web-long", "x" * 4001) == 422


def _request(forwarded: str = "", host: str = "10.0.0.9") -> Request:
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded else []
    return Request({"type": "http", "headers": headers, "client": (host, 1234)})


def test_client_ip_uses_the_address_azure_appends() -> None:
    assert client_ip(_request("1.1.1.1, 203.0.113.7:51234")) == "203.0.113.7"
    assert client_ip(_request("2001:db8::1")) == "2001:db8::1"
    assert client_ip(_request()) == "10.0.0.9"


def test_the_window_slides() -> None:
    settings = Settings(_env_file=None, chat_messages_per_10min=2, chat_new_chats_per_day=0)
    req = _request("198.51.100.4")
    check_chat_limits(req, "web-x", settings, now=1000.0)
    check_chat_limits(req, "web-x", settings, now=1001.0)
    with pytest.raises(HTTPException):
        check_chat_limits(req, "web-x", settings, now=1002.0)
    check_chat_limits(req, "web-x", settings, now=1000.0 + WINDOW_SECONDS + 1)
