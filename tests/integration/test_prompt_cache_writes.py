"""Anthropic prompt-cache reads and writes are counted, recorded and costed.

Anthropic reports `input_tokens` without the cached part: reads arrive as
`cache_read_input_tokens` and writes as `cache_creation_input_tokens`. The gateway reports all
three as prompt tokens, the OpenAI way, with reads as `cached_tokens` and writes as
`cache_write_tokens` in `prompt_tokens_details`.

At $0.40 in, $1.60 out, $0.10 cached reads and $0.50 cache writes per million:
- 56 uncached + 128 read, 96 out: 56 x 0.40 + 128 x 0.10 + 96 x 1.60 = $0.000189
- 56 uncached + 128 written, 96 out: 56 x 0.40 + 128 x 0.50 + 96 x 1.60 = $0.000240
- the same writes on a price with no write rate: 184 x 0.40 + 96 x 1.60 = $0.000227
"""

import json
from decimal import Decimal

import httpx
from sqlalchemy import select

from app.db import session_scope
from app.models import Request as RequestRow
from tests.conftest import sse_upstream

BODY = {"model": "claude-sonnet", "messages": [{"role": "user", "content": "hi"}]}
READS = {"input_tokens": 56, "cache_read_input_tokens": 128, "output_tokens": 96}
WRITES = {
    "input_tokens": 56,
    "cache_creation_input_tokens": 128,
    "cache_read_input_tokens": 0,
    "output_tokens": 96,
}


def auth(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def response(usage: dict) -> dict:
    return {
        "id": "msg_01ABC",
        "type": "message",
        "role": "assistant",
        "content": [{"type": "text", "text": "Hello there."}],
        "stop_reason": "end_turn",
        "usage": usage,
    }


def stream(usage: dict) -> tuple[str, ...]:
    start_usage = {key: value for key, value in usage.items() if key != "output_tokens"}
    return (
        json.dumps(
            {
                "type": "message_start",
                "message": {"id": "msg_01ABC", "content": [], "usage": start_usage},
            }
        ),
        json.dumps(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": "Hello there."},
            }
        ),
        json.dumps(
            {
                "type": "message_delta",
                "delta": {"stop_reason": "end_turn"},
                "usage": {"output_tokens": usage["output_tokens"]},
            }
        ),
        json.dumps({"type": "message_stop"}),
    )


def route(seed_route, seed_price, **rates: str) -> None:
    seed_route(
        model="claude-sonnet", provider="anthropic", provider_model="claude-3-5-haiku-latest"
    )
    seed_price(provider="anthropic", provider_model="claude-3-5-haiku-latest", **rates)


def recorded() -> tuple[int | None, int | None, int | None, Decimal]:
    with session_scope() as session:
        row = session.scalar(select(RequestRow))
    return (
        row.prompt_tokens,
        row.cached_prompt_tokens,
        row.cache_write_prompt_tokens,
        Decimal(row.cost_usd),
    )


async def test_anthropic_cache_reads_are_prompt_tokens_at_the_cached_rate(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    route(seed_route, seed_price, cached_usd="0.10", cache_write_usd="0.50")
    upstream(lambda request: httpx.Response(200, json=response(READS)))

    reply = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert reply.status_code == 200
    assert reply.json()["usage"] == {
        "prompt_tokens": 184,
        "completion_tokens": 96,
        "total_tokens": 280,
        "prompt_tokens_details": {"cached_tokens": 128},
    }
    assert recorded() == (184, 128, 0, Decimal("0.000189"))


async def test_anthropic_cache_writes_are_prompt_tokens_at_the_write_rate(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    route(seed_route, seed_price, cached_usd="0.10", cache_write_usd="0.50")
    upstream(lambda request: httpx.Response(200, json=response(WRITES)))

    reply = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert reply.status_code == 200
    assert reply.json()["usage"] == {
        "prompt_tokens": 184,
        "completion_tokens": 96,
        "total_tokens": 280,
        "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 128},
    }
    assert recorded() == (184, 0, 128, Decimal("0.000240"))


async def test_a_price_without_a_write_rate_charges_writes_at_the_input_rate(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    route(seed_route, seed_price)
    upstream(lambda request: httpx.Response(200, json=response(WRITES)))

    await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert recorded() == (184, 0, 128, Decimal("0.000227"))


async def test_anthropic_streamed_cache_writes_are_recorded_and_reported(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    route(seed_route, seed_price, cached_usd="0.10", cache_write_usd="0.50")
    upstream(sse_upstream(*stream(WRITES)))

    body = dict(BODY, stream=True, stream_options={"include_usage": True})
    reply = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert reply.status_code == 200
    usage = [
        json.loads(line[6:])["usage"]
        for line in reply.text.splitlines()
        if line.startswith("data: {") and '"usage"' in line
    ]
    assert usage == [
        {
            "prompt_tokens": 184,
            "completion_tokens": 96,
            "total_tokens": 280,
            "prompt_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 128},
        }
    ]
    assert recorded() == (184, 0, 128, Decimal("0.000240"))


async def test_anthropic_streamed_cache_reads_cost_the_cached_rate(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    route(seed_route, seed_price, cached_usd="0.10")
    upstream(sse_upstream(*stream(READS)))

    body = dict(BODY, stream=True)
    reply = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert reply.status_code == 200
    assert recorded() == (184, 128, 0, Decimal("0.000189"))


async def test_providers_without_cache_writes_record_none(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    from tests.conftest import openai_response

    seed_route()
    seed_price()
    upstream(lambda request: httpx.Response(200, json=openai_response()))

    body = dict(BODY, model="gpt-4.1-mini")
    reply = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert reply.status_code == 200
    assert recorded() == (184, 0, 0, Decimal("0.000227"))
