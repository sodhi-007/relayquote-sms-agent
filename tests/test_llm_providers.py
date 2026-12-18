"""AI providers: OpenAI and Azure OpenAI requests, and the safe Twilio default."""

from __future__ import annotations

import json
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings, clear_settings_cache
from app.llm_client import _STRICT_KEYWORDS, LLMClient, strict_json_schema
from app.schemas import CriticVerdict, ExtractedIntake, ProposalDraft, ProposalReplyIntent
from test_pipeline import test_client  # noqa: F401  (fixture)

_INTENT = {"kind": "question", "changes": [], "new_requests": [], "drop_requests": [], "answer": ""}


def _settings(**overrides: object) -> Settings:
    base = {"mock_llm": False, "openai_model": "chat-deploy"}
    return Settings(_env_file=None, **{**base, **overrides})


def _reply(url: str, content: object = _INTENT, status: int = 200, text: str = "") -> httpx.Response:
    if status != 200:
        return httpx.Response(status, text=text, request=httpx.Request("POST", url))
    body = {"choices": [{"message": {"content": json.dumps(content) if content is not None else None}}]}
    return httpx.Response(200, json=body, request=httpx.Request("POST", url))


@pytest.fixture()
def http(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    client = MagicMock()
    client.post.side_effect = lambda url, **_: _reply(url)
    monkeypatch.setattr("app.llm_client.get_http_client", lambda: client)
    return client


def _call(settings: Settings, model: str | None = None) -> ProposalReplyIntent:
    return LLMClient(settings)._call_structured(
        system_prompt="sys", user_payload={"client_message": "hi"}, schema_cls=ProposalReplyIntent,
        schema_name="reply_intent", model=model,
    )


def test_azure_openai_calls_the_deployment_with_an_api_key(http: MagicMock) -> None:
    cfg = _settings(
        llm_provider="azure_openai",
        azure_openai_endpoint="https://example-res.openai.azure.com/",
        azure_openai_api_key="test-azure-key",
    )
    assert _call(cfg, model="proposal-deploy").kind == "question"
    args, kwargs = http.post.call_args
    assert args[0] == (
        "https://example-res.openai.azure.com/openai/deployments/proposal-deploy/chat/completions"
        "?api-version=2024-10-21"
    )
    assert kwargs["headers"]["api-key"] == "test-azure-key" and "Authorization" not in kwargs["headers"]
    assert kwargs["json"]["response_format"]["type"] == "json_schema"

    _call(cfg)  # no model given: the chat deployment
    assert "/deployments/chat-deploy/" in http.post.call_args.args[0]


def test_openai_route_is_unchanged(http: MagicMock) -> None:
    _call(_settings(llm_provider="openai", openai_api_key="test-openai-key"))
    args, kwargs = http.post.call_args
    assert args[0] == "https://api.openai.com/v1/chat/completions"
    assert kwargs["headers"]["Authorization"] == "Bearer test-openai-key"
    assert kwargs["json"]["model"] == "chat-deploy"


def test_missing_azure_settings_fail_clearly(http: MagicMock) -> None:
    with pytest.raises(RuntimeError, match="AZURE_OPENAI_ENDPOINT"):
        _call(_settings(llm_provider="azure_openai", azure_openai_api_key="k"))
    http.post.assert_not_called()


def test_models_that_refuse_a_temperature_are_retried_without_it(http: MagicMock) -> None:
    replies = iter([
        lambda url: _reply(url, status=400, text='{"error": {"message": "Unsupported value: temperature"}}'),
        lambda url: _reply(url),
    ])
    http.post.side_effect = lambda url, **_: next(replies)(url)
    _call(_settings(llm_provider="openai", openai_api_key="k"))
    first, second = http.post.call_args_list
    assert "temperature" in first.kwargs["json"] and "temperature" not in second.kwargs["json"]


def test_an_empty_reply_counts_as_a_failure(http: MagicMock) -> None:
    http.post.side_effect = lambda url, **_: _reply(url, content=None)
    with pytest.raises(ValueError, match="empty"):
        _call(_settings(llm_provider="openai", openai_api_key="k"))


def test_twilio_webhook_rejects_unsigned_requests_by_default(
    test_client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("VERIFY_TWILIO_SIGNATURE", raising=False)
    monkeypatch.delenv("TWILIO_AUTH_TOKEN", raising=False)
    clear_settings_cache()
    assert Settings(_env_file=None).verify_twilio_signature is True
    resp = test_client.post(
        "/webhooks/twilio", data={"From": "+14165550999", "Body": "Hello", "MessageSid": "SMfake1"}
    )
    assert resp.status_code == 403


def _schema_nodes(node: object):
    """Every schema node (not the field-name maps under properties / $defs)."""
    if isinstance(node, dict):
        yield node
        for key, value in node.items():
            if key in ("properties", "$defs"):
                for sub in value.values():
                    yield from _schema_nodes(sub)
            elif isinstance(value, (dict, list)):
                yield from _schema_nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _schema_nodes(item)


def _objects(node: object):
    if isinstance(node, dict):
        if node.get("type") == "object":
            yield node
        for value in node.values():
            yield from _objects(value)
    elif isinstance(node, list):
        for item in node:
            yield from _objects(item)


@pytest.mark.parametrize("schema_cls", [ExtractedIntake, ProposalDraft, ProposalReplyIntent, CriticVerdict])
def test_schemas_sent_to_openai_are_strict(schema_cls: type) -> None:
    schema = strict_json_schema(schema_cls)
    objects = list(_objects(schema))
    assert objects, "expected at least one object schema"
    for obj in objects:
        assert obj["additionalProperties"] is False
        assert sorted(obj["required"]) == sorted(obj["properties"])
    for node in _schema_nodes(schema):
        assert set(node) <= _STRICT_KEYWORDS, sorted(set(node) - _STRICT_KEYWORDS)


def test_openai_request_uses_strict_mode(http: MagicMock) -> None:
    _call(_settings(openai_api_key="test-key"))
    sent = http.post.call_args.kwargs["json"]["response_format"]["json_schema"]
    assert sent["strict"] is True and sent["schema"]["additionalProperties"] is False
