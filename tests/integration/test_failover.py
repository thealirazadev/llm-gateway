import json
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select

from app.db import session_scope
from app.models import Attempt
from app.models import Request as RequestRow
from tests.conftest import openai_chunk, openai_response, openai_usage_chunk, sse_upstream

BODY = {"model": "chat", "messages": [{"role": "user", "content": "hi"}]}


def auth(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


@pytest.fixture
def two_routes(seed_route, seed_price) -> None:
    seed_route(model="chat", provider_model="primary", position=1)
    seed_route(model="chat", provider_model="backup", position=2)
    seed_price(provider_model="primary", input_usd="100", output_usd="100")
    seed_price(provider_model="backup", input_usd="0.40", output_usd="1.60")


def primary_fails_with(failure):
    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["model"] == "primary":
            if isinstance(failure, int):
                return httpx.Response(failure, json={"error": {"message": "upstream says no"}})
            return failure(request)
        return httpx.Response(200, json=openai_response())

    return handler


def connect_timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectTimeout("timed out", request=request)


def no_choices(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"id": "x", "choices": [], "usage": {}})


def null_message(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json={"id": "x", "choices": [{"message": None}], "usage": {}})


@pytest.mark.parametrize(
    "failure",
    [500, 429, 401, 403, 404, connect_timeout, no_choices, null_message],
    ids=[
        "5xx",
        "429",
        "bad-provider-key",
        "forbidden",
        "retired-model",
        "timeout",
        "malformed-200",
        "null-message",
    ],
)
async def test_retryable_failure_fails_over_and_bills_only_the_answering_route(
    client: httpx.AsyncClient, api_key: str, two_routes, upstream, failure
) -> None:
    upstream(primary_fails_with(failure))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 200
    with session_scope() as session:
        row = session.scalar(select(RequestRow))
        attempts = list(session.scalars(select(Attempt).order_by(Attempt.position)))
    assert [a.provider_model for a in attempts] == ["primary", "backup"]
    assert [a.outcome == "ok" for a in attempts] == [False, True]
    assert row.provider_model == "backup"
    assert Decimal(row.cost_usd) == Decimal("0.000227")


async def test_client_error_does_not_fail_over(
    client: httpx.AsyncClient, api_key: str, two_routes, upstream
) -> None:
    upstream(primary_fails_with(400))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 400
    assert response.json()["error"]["code"] == "upstream_rejected"
    with session_scope() as session:
        attempts = list(session.scalars(select(Attempt)))
        row = session.scalar(select(RequestRow))
    assert [a.provider_model for a in attempts] == ["primary"]
    assert row.status == "failed"


@pytest.mark.parametrize(
    ("status_code", "expected_status", "expected_code"),
    [(503, 502, "upstream_error"), (429, 429, "upstream_rate_limited")],
)
async def test_exhausted_routes_return_one_error(
    client: httpx.AsyncClient,
    api_key: str,
    two_routes,
    upstream,
    status_code: int,
    expected_status: int,
    expected_code: str,
) -> None:
    upstream(lambda request: httpx.Response(status_code, json={"error": {"message": "down"}}))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == expected_status
    assert response.json()["error"]["code"] == expected_code
    with session_scope() as session:
        assert len(list(session.scalars(select(Attempt)))) == 2


async def test_a_rejected_provider_key_is_never_relayed_to_the_caller(
    client: httpx.AsyncClient, api_key: str, two_routes, upstream
) -> None:
    leak = "Incorrect API key provided: sk-fake-****test."
    upstream(lambda request: httpx.Response(401, json={"error": {"message": leak}}))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"
    assert "sk-" not in response.text


async def test_a_model_the_provider_does_not_have_is_never_relayed_to_the_caller(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route(model="chat", provider_model="gpt-retired")
    seed_price(provider_model="gpt-retired")
    message = "The model `gpt-retired` does not exist or you do not have access to it."
    error = {"error": {"message": message, "code": "model_not_found"}}
    upstream(lambda request: httpx.Response(404, json=error))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"
    assert "gpt-retired" not in response.text


GEMINI_BAD_KEY = {
    "error": {
        "code": 400,
        "message": "API key not valid. Please pass a valid API key.",
        "status": "INVALID_ARGUMENT",
        "details": [
            {
                "@type": "type.googleapis.com/google.rpc.ErrorInfo",
                "reason": "API_KEY_INVALID",
                "domain": "googleapis.com",
            }
        ],
    }
}


@pytest.mark.parametrize("stream", [False, True], ids=["call", "stream"])
async def test_a_gemini_bad_key_400_fails_over_and_is_never_relayed(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream, stream: bool
) -> None:
    """Gemini reports the gateway's own invalid key as 400, not 401; it is still not a bad
    request from the caller, so it must fail over like any other credential rejection."""
    seed_route(model="chat", provider="gemini", provider_model="gemini-2.0-flash", position=1)
    seed_route(model="chat", provider_model="backup", position=2)
    seed_price(provider="gemini", provider_model="gemini-2.0-flash")
    seed_price(provider_model="backup")

    def handler(request: httpx.Request) -> httpx.Response:
        if "generativelanguage" in request.url.host:
            return httpx.Response(400, json=GEMINI_BAD_KEY)
        if stream:
            return sse_upstream(
                openai_chunk({"role": "assistant", "content": "Hi"}),
                openai_chunk({}, finish_reason="stop"),
                openai_usage_chunk(),
            )(request)
        return httpx.Response(200, json=openai_response())

    upstream(handler)

    response = await client.post(
        "/v1/chat/completions", headers=auth(api_key), json=dict(BODY, stream=stream)
    )

    assert response.status_code == 200
    assert "API key" not in response.text
    assert response.headers["X-LGW-Provider"] == "openai"
    if stream:
        assert '"content":"Hi"' in response.text
        assert response.text.rstrip().endswith("data: [DONE]")
    with session_scope() as session:
        attempts = list(session.scalars(select(Attempt).order_by(Attempt.position)))
    assert [(a.provider, a.status_code) for a in attempts] == [("gemini", 400), ("openai", 200)]


async def test_a_gemini_bad_key_on_the_only_route_is_a_plain_upstream_error(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    seed_route(model="chat", provider="gemini", provider_model="gemini-2.0-flash")
    seed_price(provider="gemini", provider_model="gemini-2.0-flash")
    upstream(lambda request: httpx.Response(400, json=GEMINI_BAD_KEY))

    response = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)

    assert response.status_code == 502
    assert response.json()["error"]["code"] == "upstream_error"
    assert "API key" not in response.text
