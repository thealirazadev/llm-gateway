import asyncio
import json
from datetime import timedelta
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import select, text

from app.auth import generate_key
from app.config import get_settings
from app.db import session_scope
from app.models import BudgetPeriod, Reservation, VirtualKey, utcnow
from app.models import Request as RequestRow
from app.services.budget import reserve, sweep_stale_reservations
from tests.conftest import openai_chunk, openai_response, openai_usage_chunk, sse_upstream

# max_tokens 1000 at $1000 per million output tokens: every request holds exactly $1.00.
BODY = {
    "model": "gpt-4.1-mini",
    "messages": [{"role": "user", "content": "hi"}],
    "max_tokens": 1000,
}


def auth(api_key: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {api_key}"}


@pytest.fixture
def budget_key(db) -> object:
    def _create(limit_usd: str) -> str:
        raw_key, key_hash, last4 = generate_key()
        with session_scope() as session:
            session.add(
                VirtualKey(
                    name="budget-key",
                    key_hash=key_hash,
                    key_last4=last4,
                    cache_enabled=False,
                    active=True,
                    monthly_budget_usd=Decimal(limit_usd),
                    created_at=utcnow(),
                )
            )
        return raw_key

    return _create


@pytest.fixture
def priced_route(seed_route, seed_price) -> None:
    seed_route()
    seed_price(input_usd="0", output_usd="1000")


def period() -> BudgetPeriod:
    with session_scope() as session:
        row = session.scalar(select(BudgetPeriod))
        session.expunge_all()
        return row


def reservation_states() -> list[str]:
    with session_scope() as session:
        return [r.state for r in session.scalars(select(Reservation))]


async def test_request_over_budget_is_rejected_before_any_upstream_call(
    client: httpx.AsyncClient, budget_key, priced_route, upstream
) -> None:
    calls = []
    upstream(lambda request: calls.append(request) or httpx.Response(200, json=openai_response()))

    response = await client.post(
        "/v1/chat/completions", headers=auth(budget_key("0.50")), json=BODY
    )

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "insufficient_quota"
    assert calls == []
    with session_scope() as session:
        assert session.scalar(select(RequestRow.status)) == "failed"
    assert reservation_states() == []


async def test_success_commits_actual_cost_and_frees_the_hold(
    client: httpx.AsyncClient, budget_key, priced_route, upstream
) -> None:
    upstream(lambda request: httpx.Response(200, json=openai_response(completion_tokens=96)))

    response = await client.post(
        "/v1/chat/completions", headers=auth(budget_key("10.00")), json=BODY
    )

    assert response.status_code == 200
    row = period()
    assert Decimal(row.spent_usd) == Decimal("0.096")
    assert Decimal(row.reserved_usd) == 0
    assert reservation_states() == ["committed"]


async def test_upstream_rejection_releases_the_hold(
    client: httpx.AsyncClient, budget_key, priced_route, upstream
) -> None:
    upstream(lambda request: httpx.Response(400, json={"error": {"message": "bad"}}))

    response = await client.post(
        "/v1/chat/completions", headers=auth(budget_key("10.00")), json=BODY
    )

    assert response.status_code == 400
    row = period()
    assert Decimal(row.spent_usd) == 0
    assert Decimal(row.reserved_usd) == 0
    assert reservation_states() == ["released"]


async def test_streamed_request_commits_its_cost_when_the_stream_ends(
    client: httpx.AsyncClient, budget_key, priced_route, upstream
) -> None:
    upstream(
        sse_upstream(
            openai_chunk({"role": "assistant", "content": "Hi"}),
            openai_chunk({}, finish_reason="stop"),
            openai_usage_chunk(completion_tokens=96),
            "[DONE]",
        )
    )

    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=auth(budget_key("10.00")),
        json={**BODY, "stream": True},
    ) as response:
        assert response.status_code == 200
        await response.aread()

    row = period()
    assert Decimal(row.spent_usd) == Decimal("0.096")
    assert Decimal(row.reserved_usd) == 0
    assert reservation_states() == ["committed"]


async def test_concurrent_requests_admit_only_what_the_budget_covers(
    client: httpx.AsyncClient, budget_key, priced_route, upstream
) -> None:
    async def slow_ok(request: httpx.Request) -> httpx.Response:
        # Hold every admitted request upstream until all ten have tried to reserve.
        await asyncio.sleep(0.2)
        return httpx.Response(200, json=openai_response(completion_tokens=96))

    upstream(slow_ok)
    key = budget_key("3.00")

    responses = await asyncio.gather(
        *(client.post("/v1/chat/completions", headers=auth(key), json=BODY) for _ in range(10))
    )

    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200] * 3 + [429] * 7
    row = period()
    assert Decimal(row.spent_usd) == Decimal("0.288")
    assert Decimal(row.reserved_usd) == 0


def _expire_and_sweep() -> None:
    """What the sweeper does to a request that runs past LGW_RESERVATION_TTL_SECONDS."""
    with session_scope() as session:
        for reservation in session.scalars(select(Reservation)):
            reservation.expires_at = utcnow() - timedelta(seconds=1)
    sweep_stale_reservations()


async def test_a_request_swept_mid_flight_still_commits_its_cost(
    client: httpx.AsyncClient, budget_key, priced_route, upstream
) -> None:
    def swept_then_ok(request: httpx.Request) -> httpx.Response:
        _expire_and_sweep()
        return httpx.Response(200, json=openai_response(completion_tokens=96))

    upstream(swept_then_ok)

    response = await client.post(
        "/v1/chat/completions", headers=auth(budget_key("10.00")), json=BODY
    )

    assert response.status_code == 200
    row = period()
    assert Decimal(row.spent_usd) == Decimal("0.096")
    assert Decimal(row.reserved_usd) == 0
    assert reservation_states() == ["committed"]
    with session_scope() as session:
        request = session.scalar(select(RequestRow))
    assert (request.status, request.error_code) == ("ok", None)
    assert Decimal(request.cost_usd) == Decimal("0.096")


async def test_a_stream_swept_mid_flight_still_commits_its_cost(
    client: httpx.AsyncClient, budget_key, priced_route, upstream
) -> None:
    stream = sse_upstream(
        openai_chunk({"role": "assistant", "content": "Hi"}),
        openai_chunk({}, finish_reason="stop"),
        openai_usage_chunk(completion_tokens=96),
        "[DONE]",
    )

    def swept_then_stream(request: httpx.Request) -> httpx.Response:
        _expire_and_sweep()
        return stream(request)

    upstream(swept_then_stream)

    async with client.stream(
        "POST",
        "/v1/chat/completions",
        headers=auth(budget_key("10.00")),
        json={**BODY, "stream": True},
    ) as response:
        assert response.status_code == 200
        await response.aread()

    row = period()
    assert Decimal(row.spent_usd) == Decimal("0.096")
    assert Decimal(row.reserved_usd) == 0
    assert reservation_states() == ["committed"]
    with session_scope() as session:
        assert session.scalar(select(RequestRow.status)) == "ok"


async def test_the_hold_does_not_undercount_a_non_latin_prompt(
    client: httpx.AsyncClient, budget_key, seed_route, seed_price, upstream
) -> None:
    """300 CJK characters can cost about 900 tokens; a chars/4 estimate held only 75.

    At $1000 per million input tokens that held $0.08 against a $0.50 budget and let a
    request worth up to $0.90 through. The hold must cover the prompt's worst case.
    """
    seed_route()
    seed_price(input_usd="1000", output_usd="0")
    calls = []
    upstream(lambda request: calls.append(request) or httpx.Response(200, json=openai_response()))
    body = dict(BODY, messages=[{"role": "user", "content": "数据" * 150}])

    response = await client.post(
        "/v1/chat/completions", headers=auth(budget_key("0.50")), json=body
    )

    assert response.status_code == 429
    assert response.json()["error"]["code"] == "insufficient_quota"
    assert calls == []
    assert Decimal(period().reserved_usd) == 0


async def test_the_hold_prices_the_prompt_at_the_cache_write_rate_when_higher(
    client: httpx.AsyncClient, budget_key, seed_route, seed_price, upstream
) -> None:
    """A prompt written to the provider's cache costs the write rate, not the input rate.

    "hi" is estimated at 8 prompt tokens: $0.008 at $1000 per million input tokens fits a $0.010
    budget, but the same prompt written to the cache at $2000 per million costs $0.016.
    """
    seed_route()
    seed_price(input_usd="1000", output_usd="0", cache_write_usd="2000")
    calls = []
    upstream(lambda request: calls.append(request) or httpx.Response(200, json=openai_response()))

    response = await client.post(
        "/v1/chat/completions", headers=auth(budget_key("0.010")), json=BODY
    )

    assert response.status_code == 429
    assert calls == []


async def test_a_settled_hold_leaves_no_residue_in_reserved(
    client: httpx.AsyncClient, budget_key, seed_route, seed_price, upstream
) -> None:
    """A hold finer than the stored 6 decimals used to leave a remainder in reserved_usd.

    8 prompt tokens at $0.40 plus 1000 output tokens at $1.60 per million is $0.0016032. The
    unrounded amount was added to reserved_usd but the stored, rounded $0.001603 was taken off,
    so every such request left $0.0000002 reserved forever. Holds are now whole micro-dollars,
    rounded up so they never undercount.
    """
    seed_route()
    seed_price()
    upstream(lambda request: httpx.Response(200, json=openai_response()))

    response = await client.post(
        "/v1/chat/completions", headers=auth(budget_key("10.00")), json=BODY
    )

    assert response.status_code == 200
    with session_scope() as session:
        assert session.execute(text("SELECT reserved_usd FROM budget_periods")).scalar() == 0
        assert session.execute(text("SELECT amount_usd FROM reservations")).scalar() == 0.001604


async def test_sweeper_releases_a_hold_that_was_never_settled(budget_key, db) -> None:
    budget_key("5.00")
    with session_scope() as session:
        key = session.scalar(select(VirtualKey))
        session.add(
            RequestRow(
                id="01STALEREQUEST000000000000",
                key_id=key.id,
                model="gpt-4.1-mini",
                status="in_flight",
                streamed=False,
                cache_hit=False,
                created_at=utcnow(),
            )
        )
        session.flush()
        held = reserve(
            session,
            "01STALEREQUEST000000000000",
            key.id,
            key.monthly_budget_usd,
            Decimal("2.00"),
            expires_at=utcnow() - timedelta(seconds=1),
        )
    assert held is not None
    assert Decimal(period().reserved_usd) == Decimal("2.00")

    sweep_stale_reservations()

    assert Decimal(period().reserved_usd) == 0
    assert reservation_states() == ["released"]
    with session_scope() as session:
        request = session.scalar(select(RequestRow))
    assert (request.status, request.error_code) == ("failed", "swept")


async def test_sweeper_closes_a_stale_row_of_a_key_without_a_budget(api_key, db) -> None:
    """A key without a budget holds no reservation, so a crash mid-request used to leave its
    row in_flight forever, counted by `lgw usage` and never finalized."""
    ttl = timedelta(seconds=get_settings().lgw_reservation_ttl_seconds)
    with session_scope() as session:
        key = session.scalar(select(VirtualKey))
        for request_id, age in (("01STALE", ttl + timedelta(seconds=1)), ("01FRESH", ttl / 2)):
            session.add(
                RequestRow(
                    id=request_id.ljust(26, "0"),
                    key_id=key.id,
                    model="gpt-4.1-mini",
                    status="in_flight",
                    streamed=False,
                    cache_hit=False,
                    created_at=utcnow() - age,
                )
            )

    sweep_stale_reservations()

    with session_scope() as session:
        rows = {
            row.id[:7]: (row.status, row.error_code) for row in session.scalars(select(RequestRow))
        }
    assert rows == {"01STALE": ("failed", "swept"), "01FRESH": ("in_flight", None)}


async def test_request_without_max_tokens_is_capped_upstream_at_what_it_held(
    client: httpx.AsyncClient, budget_key, priced_route, upstream
) -> None:
    """The hold covers LGW_DEFAULT_MAX_OUTPUT_TOKENS, so the upstream call must be capped there."""
    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["payload"] = json.loads(request.content)
        with session_scope() as session:
            seen["held"] = session.scalar(select(Reservation.amount_usd))
        return httpx.Response(200, json=openai_response(completion_tokens=10))

    upstream(handler)
    body = {key: value for key, value in BODY.items() if key != "max_tokens"}

    response = await client.post("/v1/chat/completions", headers=auth(budget_key("5")), json=body)

    assert response.status_code == 200
    # 1024 default output tokens at $1000 per million.
    assert Decimal(seen["held"]) == Decimal("1.024")
    assert seen["payload"]["max_completion_tokens"] == 1024


async def test_verify_ignores_requests_made_before_the_key_had_a_budget(
    client: httpx.AsyncClient, api_key: str, seed_route, seed_price, upstream
) -> None:
    from sqlalchemy import update

    from app.services.usage import reconcile

    seed_route()
    seed_price()
    upstream(lambda request: httpx.Response(200, json=openai_response()))
    before = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)
    # What `lgw keys set-budget` does, partway through the month.
    with session_scope() as session:
        session.execute(update(VirtualKey).values(monthly_budget_usd=Decimal("10")))
    after = await client.post("/v1/chat/completions", headers=auth(api_key), json=BODY)
    assert before.status_code == after.status_code == 200

    with session_scope() as session:
        (check,) = reconcile(session, utcnow().strftime("%Y-%m"))
        costs = [row.cost_usd for row in session.scalars(select(RequestRow))]
    assert all(cost > 0 for cost in costs) and len(costs) == 2
    assert check.spent_usd == Decimal(str(costs[1])) == check.requests_usd
    assert check.ok
