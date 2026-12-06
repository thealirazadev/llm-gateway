"""Prompt tokens a provider served from its cache are recorded and costed at the cached rate.

184 prompt tokens, 128 of them cached, and 96 completion tokens at $0.40 / $1.60 per million with
cached input at $0.10: 56 x 0.40 + 128 x 0.10 + 96 x 1.60 = $0.000189, against $0.000227 when
every prompt token is charged in full.
"""

import json
from decimal import Decimal

import httpx
from sqlalchemy import select

from app.db import session_scope
from app.models import Request as RequestRow
from tests.conftest import openai_chunk, openai_response, sse_upstream

BODY = {"model": "gpt-4.1-mini", "messages": [{"role": "user", "content": "hi"}]}
OPENAI_USAGE = {
    "prompt_tokens": 184,
    "completion_tokens": 96,
    "total_tokens": 280,
    "prompt_tokens_details": {"cached_tokens": 128},
}
GEMINI_USAGE = {
    "promptTokenCount": 184,
    "cachedContentTokenCount": 128,
    "candidatesTokenCount": 96,
    "totalTokenCount": 280,
}
GEMINI_CANDIDATE = {"content": {"parts": [{"text": "Hello there."}], "role": "model"}, "index": 0}


def auth(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


def recorded() -> tuple[int | None, Decimal]:
    with session_scope() as session:
        row = session.scalar(select(RequestRow))
    return row.cached_prompt_tokens, Decimal(row.cost_usd)


async def test_openai_cached_tokens_cost_the_cached_rate(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price(cached_usd="0.10")
    upstream(lambda request: httpx.Response(200, json=openai_response() | {"usage": OPENAI_USAGE}))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 200
    assert recorded() == (128, Decimal("0.000189"))


async def test_openai_streamed_cached_tokens_cost_the_cached_rate(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price(cached_usd="0.10")
    usage = json.dumps(
        {"id": "c", "object": "chat.completion.chunk", "choices": [], "usage": OPENAI_USAGE}
    )
    upstream(
        sse_upstream(
            openai_chunk({"role": "assistant", "content": "Hi"}),
            openai_chunk({}, finish_reason="stop"),
            usage,
            "[DONE]",
        )
    )

    body = dict(BODY, stream=True)
    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 200
    assert recorded() == (128, Decimal("0.000189"))


async def test_a_price_without_a_cached_rate_charges_cached_tokens_in_full(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price()
    upstream(lambda request: httpx.Response(200, json=openai_response() | {"usage": OPENAI_USAGE}))

    await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert recorded() == (128, Decimal("0.000227"))


async def test_gemini_cached_tokens_cost_the_cached_rate(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route(model="gemini-flash", provider="gemini", provider_model="gemini-2.5-flash")
    seed_price(provider="gemini", provider_model="gemini-2.5-flash", cached_usd="0.10")
    candidate = GEMINI_CANDIDATE | {"finishReason": "STOP"}
    upstream(
        lambda request: httpx.Response(
            200, json={"candidates": [candidate], "usageMetadata": GEMINI_USAGE}
        )
    )

    body = dict(BODY, model="gemini-flash")
    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 200
    assert recorded() == (128, Decimal("0.000189"))


async def test_gemini_streamed_cached_tokens_cost_the_cached_rate(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route(model="gemini-flash", provider="gemini", provider_model="gemini-2.5-flash")
    seed_price(provider="gemini", provider_model="gemini-2.5-flash", cached_usd="0.10")
    last = GEMINI_CANDIDATE | {"finishReason": "STOP"}
    upstream(
        sse_upstream(
            json.dumps({"candidates": [GEMINI_CANDIDATE]}),
            json.dumps({"candidates": [last], "usageMetadata": GEMINI_USAGE}),
        )
    )

    body = dict(BODY, model="gemini-flash", stream=True)
    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    assert response.status_code == 200
    assert recorded() == (128, Decimal("0.000189"))


async def test_the_response_reports_cached_tokens_the_way_openai_does(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price()
    upstream(lambda request: httpx.Response(200, json=openai_response() | {"usage": OPENAI_USAGE}))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.json()["usage"]["prompt_tokens_details"] == {"cached_tokens": 128}


async def test_the_streamed_usage_chunk_reports_cached_tokens(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route(model="gemini-flash", provider="gemini", provider_model="gemini-2.5-flash")
    seed_price(provider="gemini", provider_model="gemini-2.5-flash")
    upstream(
        sse_upstream(
            json.dumps(
                {
                    "candidates": [GEMINI_CANDIDATE | {"finishReason": "STOP"}],
                    "usageMetadata": GEMINI_USAGE,
                }
            )
        )
    )

    body = dict(BODY, model="gemini-flash", stream=True, stream_options={"include_usage": True})
    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=body)

    usage = [
        json.loads(line[6:])["usage"]
        for line in response.text.splitlines()
        if line.startswith("data: {") and '"usage"' in line
    ]
    assert usage == [
        {
            "prompt_tokens": 184,
            "completion_tokens": 96,
            "total_tokens": 280,
            "prompt_tokens_details": {"cached_tokens": 128},
        }
    ]


async def test_usage_without_cache_hits_has_no_details(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price()
    upstream(lambda request: httpx.Response(200, json=openai_response()))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert "prompt_tokens_details" not in response.json()["usage"]
