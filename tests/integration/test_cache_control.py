"""`cache_control` on a message or a tool reaches Anthropic and is dropped for other providers.

Anthropic caches a prompt prefix only when the request marks where the prefix ends. Clients of
OpenAI-compatible gateways mark it with Anthropic's own object, `{"type": "ephemeral"}`, on the
message or tool that ends the prefix.
"""

import json

import httpx

from tests.conftest import openai_response

EPHEMERAL = {"type": "ephemeral"}
ANTHROPIC_RESPONSE = {
    "id": "msg_01ABC",
    "type": "message",
    "role": "assistant",
    "content": [{"type": "text", "text": "Hello there."}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 184, "output_tokens": 96},
}
TOOL = {
    "type": "function",
    "function": {"name": "lookup", "parameters": {"type": "object", "properties": {}}},
}


def auth(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def anthropic_route(seed_route, seed_price) -> None:
    seed_route(
        model="claude-sonnet", provider="anthropic", provider_model="claude-3-5-haiku-latest"
    )
    seed_price(provider="anthropic", provider_model="claude-3-5-haiku-latest")


def capture(seen: list[dict], reply: dict):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json=reply)

    return handler


async def test_marked_system_and_user_messages_carry_cache_control_to_anthropic(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    anthropic_route(seed_route, seed_price)
    seen: list[dict] = []
    upstream(capture(seen, ANTHROPIC_RESPONSE))
    body = {
        "model": "claude-sonnet",
        "messages": [
            {"role": "system", "content": "Long shared instructions.", "cache_control": EPHEMERAL},
            {"role": "system", "content": "Per-user note."},
            {"role": "user", "content": "A long document.", "cache_control": EPHEMERAL},
            {"role": "user", "content": "The question."},
        ],
    }

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 200
    payload = seen[0]
    assert payload["system"] == [
        {"type": "text", "text": "Long shared instructions.", "cache_control": EPHEMERAL},
        {"type": "text", "text": "Per-user note."},
    ]
    assert payload["messages"] == [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "A long document.", "cache_control": EPHEMERAL},
                {"type": "text", "text": "The question."},
            ],
        }
    ]


async def test_a_ttl_and_a_marked_tool_reach_anthropic(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    anthropic_route(seed_route, seed_price)
    seen: list[dict] = []
    upstream(capture(seen, ANTHROPIC_RESPONSE))
    one_hour = {"type": "ephemeral", "ttl": "1h"}
    body = {
        "model": "claude-sonnet",
        "messages": [{"role": "user", "content": "hi", "cache_control": one_hour}],
        "tools": [TOOL | {"cache_control": EPHEMERAL}],
    }

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 200
    assert seen[0]["messages"] == [
        {"role": "user", "content": [{"type": "text", "text": "hi", "cache_control": one_hour}]}
    ]
    assert seen[0]["tools"][0]["cache_control"] == EPHEMERAL


async def test_unmarked_requests_reach_anthropic_unchanged(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    anthropic_route(seed_route, seed_price)
    seen: list[dict] = []
    upstream(capture(seen, ANTHROPIC_RESPONSE))
    body = {
        "model": "claude-sonnet",
        "messages": [
            {"role": "system", "content": "You are terse."},
            {"role": "user", "content": "hi"},
        ],
        "tools": [TOOL],
    }

    await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert seen[0]["system"] == "You are terse."
    assert seen[0]["messages"] == [{"role": "user", "content": "hi"}]
    assert "cache_control" not in seen[0]["tools"][0]


async def test_openai_never_receives_cache_control(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price()
    seen: list[dict] = []
    upstream(capture(seen, openai_response()))
    body = {
        "model": "gpt-4.1-mini",
        "messages": [{"role": "system", "content": "Rules.", "cache_control": EPHEMERAL}]
        + [{"role": "user", "content": "hi"}],
        "tools": [TOOL | {"cache_control": EPHEMERAL}],
    }

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 200
    assert seen[0]["messages"] == [
        {"role": "system", "content": "Rules."},
        {"role": "user", "content": "hi"},
    ]
    assert seen[0]["tools"] == [TOOL]


async def test_an_unknown_cache_control_is_rejected(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    anthropic_route(seed_route, seed_price)
    seen: list[dict] = []
    upstream(capture(seen, ANTHROPIC_RESPONSE))

    for marker in ({"type": "persistent"}, {"type": "ephemeral", "ttl": "1d"}, "ephemeral"):
        body = {
            "model": "claude-sonnet",
            "messages": [{"role": "user", "content": "hi", "cache_control": marker}],
        }
        response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

        assert response.status_code == 400
        assert response.json()["error"]["code"] == "invalid_request"
    assert seen == []


async def test_a_marked_tool_result_carries_cache_control_to_anthropic(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    anthropic_route(seed_route, seed_price)
    seen: list[dict] = []
    upstream(capture(seen, ANTHROPIC_RESPONSE))
    call = {"id": "toolu_1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}
    body = {
        "model": "claude-sonnet",
        "messages": [
            {"role": "user", "content": "look it up"},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {
                "role": "tool",
                "tool_call_id": "toolu_1",
                "content": "a long result",
                "cache_control": EPHEMERAL,
            },
        ],
        "tools": [TOOL],
    }

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 200
    assert seen[0]["messages"][-1] == {
        "role": "user",
        "content": [
            {
                "type": "tool_result",
                "tool_use_id": "toolu_1",
                "content": "a long result",
                "cache_control": EPHEMERAL,
            }
        ],
    }


async def test_gemini_never_receives_cache_control(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route(model="gemini-flash", provider="gemini", provider_model="gemini-2.5-flash")
    seed_price(provider="gemini", provider_model="gemini-2.5-flash")
    seen: list[dict] = []
    candidate = {
        "content": {"parts": [{"text": "Hello there."}], "role": "model"},
        "finishReason": "STOP",
        "index": 0,
    }
    upstream(capture(seen, {"candidates": [candidate]}))
    body = {
        "model": "gemini-flash",
        "messages": [
            {"role": "system", "content": "Rules.", "cache_control": EPHEMERAL},
            {"role": "user", "content": "hi", "cache_control": EPHEMERAL},
        ],
        "tools": [TOOL | {"cache_control": EPHEMERAL}],
    }

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 200
    assert "cache_control" not in json.dumps(seen[0])
