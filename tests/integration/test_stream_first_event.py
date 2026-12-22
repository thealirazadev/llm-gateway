"""A stream that fails before its first event fails over like a rejected stream head."""

import json
from collections.abc import AsyncIterator
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.db import session_scope
from app.models import Attempt
from app.models import Request as RequestRow
from tests.conftest import openai_chunk, openai_usage_chunk, sse_payloads

BODY = {"model": "chat", "messages": [{"role": "user", "content": "hi"}], "stream": True}

BACKUP_STREAM = (
    openai_chunk({"role": "assistant", "content": ""}),
    openai_chunk({"content": "From the backup."}),
    openai_chunk({}, finish_reason="stop"),
    openai_usage_chunk(),
    "[DONE]",
)


def auth(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


@pytest.fixture
def two_routes(seed_route, seed_price) -> None:
    seed_route(model="chat", provider_model="primary", position=1)
    seed_route(model="chat", provider_model="backup", position=2)
    seed_price(provider_model="primary", input_usd="100", output_usd="100")
    seed_price(provider_model="backup", input_usd="0.40", output_usd="1.60")


def sse(*payloads: str) -> AsyncIterator[bytes]:
    async def body() -> AsyncIterator[bytes]:
        for payload in payloads:
            yield f"data: {payload}\n\n".encode()

    return body()


def stalls_before_the_first_event(request: httpx.Request) -> AsyncIterator[bytes]:
    async def body() -> AsyncIterator[bytes]:
        raise httpx.ReadTimeout("no first chunk", request=request)
        yield b""  # pragma: no cover

    return body()


def drops_before_the_first_event(request: httpx.Request) -> AsyncIterator[bytes]:
    async def body() -> AsyncIterator[bytes]:
        raise httpx.RemoteProtocolError("peer closed", request=request)
        yield b""  # pragma: no cover

    return body()


PRIMARY_FAILURES = {
    "error-event": (
        lambda request: sse(json.dumps({"error": {"message": "overloaded", "type": "server"}})),
        "http_error",
    ),
    "empty-stream": (lambda request: sse(), "bad_response"),
    "malformed-first-chunk": (lambda request: sse("{not json"), "bad_response"),
    "read-timeout": (stalls_before_the_first_event, "timeout"),
    "connection-drop": (drops_before_the_first_event, "connect_error"),
}


def handler_with(primary_body):
    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"content-type": "text/event-stream"}
        if json.loads(request.content)["model"] == "primary":
            return httpx.Response(200, content=primary_body(request), headers=headers)
        return httpx.Response(200, content=sse(*BACKUP_STREAM), headers=headers)

    return handler


@pytest.mark.parametrize("failure", PRIMARY_FAILURES, ids=list(PRIMARY_FAILURES))
async def test_a_stream_that_fails_before_its_first_event_fails_over(
    client: httpx.AsyncClient, api_key: str, two_routes, upstream, failure: str
) -> None:
    primary_body, outcome = PRIMARY_FAILURES[failure]
    upstream(handler_with(primary_body))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 200
    payloads = sse_payloads(response.text)
    assert payloads[-1] == "[DONE]"
    assert "error" not in response.text
    with session_scope() as session:
        row = session.scalar(select(RequestRow))
        attempts = list(session.scalars(select(Attempt).order_by(Attempt.id)))
    assert [(a.provider_model, a.outcome) for a in attempts] == [
        ("primary", outcome),
        ("backup", "ok"),
    ]
    assert row.status == "ok"
    assert row.provider_model == "backup"
    # Only the backup's reported usage is billed: 184 in and 96 out at 0.40 and 1.60.
    assert Decimal(row.cost_usd) == Decimal("0.000227")


async def test_a_lone_route_that_fails_before_its_first_event_is_a_json_error_costing_nothing(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route(model="chat", provider_model="primary")
    seed_price(provider_model="primary")
    upstream(handler_with(PRIMARY_FAILURES["error-event"][0]))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"
    with session_scope() as session:
        row = session.scalar(select(RequestRow))
        attempt = session.scalar(select(Attempt))
    assert row.status == "failed"
    assert Decimal(row.cost_usd) == Decimal("0")
    assert attempt.outcome == "http_error"


async def test_a_prompt_gemini_blocks_while_streaming_fails_over_like_the_unstreamed_call(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    # Gemini answers a blocked prompt with 200 and one chunk holding promptFeedback and usage
    # but no candidates. Unstreamed, that is a malformed response and fails over; streamed, it
    # must too, rather than commit the stream to a route with no answer.
    seed_route(model="chat", provider="gemini", provider_model="gemini-flash", position=1)
    seed_route(model="chat", provider_model="backup", position=2)
    seed_price(provider="gemini", provider_model="gemini-flash")
    seed_price(provider_model="backup", input_usd="0.40", output_usd="1.60")
    blocked = json.dumps(
        {
            "promptFeedback": {"blockReason": "SAFETY"},
            "usageMetadata": {"promptTokenCount": 9, "totalTokenCount": 9},
        }
    )

    def handler(request: httpx.Request) -> httpx.Response:
        headers = {"content-type": "text/event-stream"}
        if "generativelanguage" in request.url.host:
            return httpx.Response(200, content=sse(blocked), headers=headers)
        return httpx.Response(200, content=sse(*BACKUP_STREAM), headers=headers)

    upstream(handler)

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 200
    assert sse_payloads(response.text)[-1] == "[DONE]"
    with session_scope() as session:
        row = session.scalar(select(RequestRow))
        attempts = list(session.scalars(select(Attempt).order_by(Attempt.id)))
    assert [(a.provider, a.outcome) for a in attempts] == [
        ("gemini", "bad_response"),
        ("openai", "ok"),
    ]
    assert row.provider_model == "backup"
