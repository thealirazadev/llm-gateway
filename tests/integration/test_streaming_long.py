"""A long stream is relayed and accounted for in full: every delta reaches the client, and the
estimate for a stream that never reported usage covers the whole generated text."""

import json

import httpx

from app.db import session_scope
from app.models import Request as RequestRow
from app.services.cost import estimate_tokens
from tests.conftest import openai_chunk, sse_payloads, sse_upstream

DELTAS = [f"w{i} " for i in range(3000)]


async def test_a_long_stream_without_usage_is_estimated_from_every_delta(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route()
    seed_price()
    upstream(
        sse_upstream(
            openai_chunk({"role": "assistant", "content": ""}),
            *(openai_chunk({"content": piece}) for piece in DELTAS),
            openai_chunk({}, finish_reason="stop"),
            "[DONE]",
        )
    )

    response = await client.post(
        "/v1/chat/completions",
        headers={"Authorization": f"Bearer {api_key}"},
        json={
            "model": "gpt-4.1-mini",
            "messages": [{"role": "user", "content": "hi"}],
            "stream": True,
        },
    )

    relayed = "".join(
        choice["delta"].get("content") or ""
        for payload in sse_payloads(response.text)
        if payload != "[DONE]"
        for choice in json.loads(payload).get("choices", [])
    )
    assert relayed == "".join(DELTAS)
    with session_scope() as session:
        row = session.get(RequestRow, response.headers["X-LGW-Request-Id"])
    assert row.status == "ok"
    assert row.tokens_estimated is True
    assert row.completion_tokens == estimate_tokens("".join(DELTAS))
