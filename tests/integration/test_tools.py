"""Tool calling through the OpenAI surface: validation, passthrough, PII, cache, streaming."""

import json

import httpx
import pytest
from sqlalchemy import update

from app.db import session_scope
from app.models import VirtualKey
from tests.conftest import openai_chunk, openai_usage_chunk, sse_payloads, sse_upstream

WEATHER = {
    "type": "function",
    "function": {
        "name": "get_weather",
        "description": "Current weather for a city.",
        "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
    },
}
CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "get_weather", "arguments": '{"city": "Lahore"}'},
}
BODY = {
    "model": "gpt-4.1-mini",
    "messages": [
        {"role": "user", "content": "Weather in Lahore? Email me at ali@example.com"},
        {"role": "assistant", "content": None, "tool_calls": [CALL]},
        {"role": "tool", "tool_call_id": "call_1", "content": "31C and clear"},
    ],
    "tools": [WEATHER],
    "tool_choice": "auto",
}


def auth(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def tool_call_response(arguments: str) -> dict:
    return {
        "id": "chatcmpl-upstream",
        "created": 1753600000,
        "choices": [
            {
                "index": 0,
                "message": {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": "call_2",
                            "type": "function",
                            "function": {"name": "send_email", "arguments": arguments},
                        }
                    ],
                },
                "finish_reason": "tool_calls",
            }
        ],
        "usage": {"prompt_tokens": 50, "completion_tokens": 10, "total_tokens": 60},
    }


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "tool", "content": "orphan"}],
        [{"role": "user", "content": "x", "tool_call_id": "call_1"}],
        [{"role": "user", "content": "x", "tool_calls": [CALL]}],
        [
            {
                "role": "assistant",
                "tool_calls": [dict(CALL, function={"name": "f", "arguments": "[1]"})],
            }
        ],
        [{"role": "user", "content": None}],
    ],
)
async def test_malformed_tool_turns_are_rejected_before_any_upstream_call(
    client: httpx.AsyncClient, api_key: str, seed_route, messages: list
) -> None:
    seed_route()
    body = {"model": "gpt-4.1-mini", "messages": messages}

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 400


async def test_tool_choice_must_name_a_declared_tool(
    client: httpx.AsyncClient, api_key: str, seed_route
) -> None:
    seed_route()
    body = dict(BODY, tool_choice={"type": "function", "function": {"name": "nope"}})

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 400
    assert "tool_choice" in response.json()["error"]["message"]


async def test_tool_turns_pass_through_redacted_and_calls_come_back_restored(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price()
    with session_scope() as session:
        session.execute(update(VirtualKey).values(cache_enabled=True))
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(request.content))
        # The model echoes the placeholder it was given; the client must get the address back.
        return httpx.Response(200, json=tool_call_response('{"to": "<pii_email_1>"}'))

    upstream(handler)

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 200
    assert response.headers["X-LGW-Cache"] == "bypass"
    assert seen["tools"] == [WEATHER]
    assert seen["tool_choice"] == "auto"
    assert seen["messages"][1] == {"role": "assistant", "content": None, "tool_calls": [CALL]}
    assert seen["messages"][2] == {
        "role": "tool",
        "content": "31C and clear",
        "tool_call_id": "call_1",
    }
    assert "ali@example.com" not in json.dumps(seen)
    choice = response.json()["choices"][0]
    assert choice["finish_reason"] == "tool_calls"
    assert choice["message"]["content"] is None
    arguments = choice["message"]["tool_calls"][0]["function"]["arguments"]
    assert json.loads(arguments) == {"to": "ali@example.com"}


async def test_streamed_tool_call_arguments_are_restored_across_fragments(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price()
    start = {"index": 0, "id": "call_2", "type": "function"}
    fragments = ['{"to": "<pii_em', 'ail_1>"}']
    upstream(
        sse_upstream(
            openai_chunk({"role": "assistant", "content": None}),
            openai_chunk(
                {"tool_calls": [dict(start, function={"name": "send_email", "arguments": ""})]}
            ),
            *(
                openai_chunk({"tool_calls": [{"index": 0, "function": {"arguments": part}}]})
                for part in fragments
            ),
            openai_chunk({}, finish_reason="tool_calls"),
            openai_usage_chunk(50, 10),
            "[DONE]",
        )
    )

    response = await client.post(
        "/v1/chat/completions", headers=auth(api_key), json=dict(BODY, stream=True)
    )

    arguments = ""
    finish = None
    for payload in sse_payloads(response.text)[:-1]:
        for choice in json.loads(payload)["choices"]:
            for call in choice["delta"].get("tool_calls") or []:
                arguments += call.get("function", {}).get("arguments", "")
            finish = choice["finish_reason"] or finish
    assert json.loads(arguments) == {"to": "ali@example.com"}
    assert finish == "tool_calls"


ANTHROPIC_REPLY = {
    "id": "msg_1",
    "type": "message",
    "role": "assistant",
    "model": "claude-3-5-haiku-latest",
    "content": [{"type": "text", "text": "Done."}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 20, "output_tokens": 2},
}


@pytest.mark.parametrize("provider", ["anthropic", "openai"])
async def test_redacted_tool_arguments_stay_valid_json(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream, provider: str
) -> None:
    # 1734567890127 is a millisecond timestamp that happens to pass the Luhn check, so it is
    # redacted as a card. As a bare JSON number it must become a quoted placeholder, or the
    # arguments stop being JSON (and the Anthropic adapter, which parses them, fails).
    seed_route(provider=provider, provider_model="upstream-model")
    seed_price(provider=provider, provider_model="upstream-model")
    arguments = '{"since": 1734567890127, "note": "mail ali@example.com", "limit": 5}'
    call = {"id": "call_1", "type": "function", "function": {"name": "f", "arguments": arguments}}
    request = {
        "model": "gpt-4.1-mini",
        "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ],
    }
    seen: dict = {}

    def handler(upstream_request: httpx.Request) -> httpx.Response:
        seen.update(json.loads(upstream_request.content))
        reply = ANTHROPIC_REPLY if provider == "anthropic" else tool_call_response("{}")
        return httpx.Response(200, json=reply)

    upstream(handler)

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=request)

    assert response.status_code == 200
    if provider == "anthropic":
        sent = seen["messages"][1]["content"][0]["input"]
    else:
        sent = json.loads(seen["messages"][1]["tool_calls"][0]["function"]["arguments"])
    assert sent == {"since": "<pii_card_1>", "note": "mail <pii_email_1>", "limit": 5}


def test_tool_arguments_with_nothing_to_redact_are_sent_as_written() -> None:
    from app.routes.chat import _redact_arguments
    from app.services.redaction import Redactor

    arguments = '{ "city" :  "Lahore",\n "days": [1, 2.5, true, null] }'
    assert _redact_arguments(arguments, Redactor()) == arguments
    assert _redact_arguments("", Redactor()) == ""
