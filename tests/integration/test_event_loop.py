"""Database work never runs on the event loop.

Sessions are synchronous. A statement executed from a coroutine blocks the loop for as long as
SQLite takes, up to busy_timeout while another writer holds the lock, and every other request
and open stream on the process stalls with it.
"""

import asyncio
import json
import threading
import time
from collections.abc import Iterator
from decimal import Decimal

import httpx
import pytest
from sqlalchemy import event

from app import main as app_main
from app.auth import generate_key
from app.db import get_engine, run_db, session_scope
from app.models import VirtualKey, utcnow
from tests.conftest import openai_chunk, openai_response, openai_usage_chunk, sse_upstream


def auth(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


def make_key(cache_enabled: bool = False, budget: str | None = None) -> str:
    raw, key_hash, last4 = generate_key()
    with session_scope() as session:
        session.add(
            VirtualKey(
                name=f"k{last4}",
                key_hash=key_hash,
                key_last4=last4,
                cache_enabled=cache_enabled,
                active=True,
                monthly_budget_usd=Decimal(budget) if budget is not None else None,
                created_at=utcnow(),
            )
        )
    return raw


@pytest.fixture
def statements_on_loop(db) -> Iterator[list[str]]:
    """Every SQL statement that executes on a thread that is running an event loop."""
    seen: list[str] = []

    def check(conn, cursor, statement, parameters, context, executemany) -> None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        seen.append(" ".join(statement.split())[:80])

    engine = get_engine()
    event.listen(engine, "before_cursor_execute", check)
    yield seen
    event.remove(engine, "before_cursor_execute", check)


@pytest.fixture
def routes(seed_route, seed_price) -> None:
    seed_route()
    seed_price()
    seed_route(model="chat", provider_model="primary", position=1)
    seed_route(model="chat", provider_model="backup", position=2)
    seed_price(provider_model="primary")
    seed_price(provider_model="backup")


def handler(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("/embeddings"):
        return httpx.Response(200, json={"data": [{"embedding": [1.0, 0.0]}]})
    payload = json.loads(request.content)
    if payload["model"] == "primary":
        return httpx.Response(503, json={"error": {"message": "overloaded"}})
    if payload.get("stream"):
        return sse_upstream(
            openai_chunk({"role": "assistant", "content": "Hi"}),
            openai_chunk({}, "stop"),
            openai_usage_chunk(),
        )(request)
    return httpx.Response(200, json=openai_response())


@pytest.fixture
def keys(db) -> tuple[str, str]:
    return make_key(budget="100"), make_key(cache_enabled=True)


async def test_no_request_path_runs_sql_on_the_event_loop(
    client: httpx.AsyncClient, routes, keys, upstream, statements_on_loop
) -> None:
    upstream(handler)
    budget_key, cache_key = keys
    question = {"model": "gpt-4.1-mini", "messages": [{"role": "user", "content": "hi"}]}

    responses = [
        await client.get("/health"),
        await client.get("/v1/models", headers=auth(budget_key)),
        await client.get("/v1/models", headers=auth("lgw_unknown")),
        await client.post("/v1/chat/completions", headers=auth(budget_key), json=question),
        await client.post(
            "/v1/chat/completions", headers=auth(budget_key), json=dict(question, stream=True)
        ),
        await client.post(
            "/v1/chat/completions", headers=auth(budget_key), json=dict(question, model="chat")
        ),
        await client.post(
            "/v1/chat/completions", headers=auth(budget_key), json=dict(question, model="nope")
        ),
        await client.post("/v1/chat/completions", headers=auth(cache_key), json=question),
        await client.post("/v1/chat/completions", headers=auth(cache_key), json=question),
        await client.post(
            "/v1/chat/completions", headers=auth(cache_key), json=dict(question, stream=True)
        ),
    ]

    assert [r.status_code for r in responses] == [200, 200, 401, 200, 200, 200, 404, 200, 200, 200]
    assert responses[5].headers["X-LGW-Provider"] == "openai"  # failed over to the backup
    assert responses[8].headers["X-LGW-Cache"] == "hit"
    assert statements_on_loop == []


async def test_the_sweeper_runs_its_sql_off_the_event_loop(
    db, monkeypatch, statements_on_loop
) -> None:
    monkeypatch.setattr(app_main, "SWEEP_INTERVAL_SECONDS", 0)
    swept = asyncio.Event()
    real_evict = app_main.evict

    def evict_then_signal(session, now) -> int:
        count = real_evict(session, now)
        swept.set()
        return count

    monkeypatch.setattr(app_main, "evict", evict_then_signal)
    task = asyncio.create_task(app_main._sweep_forever())
    await asyncio.wait_for(swept.wait(), timeout=5)
    task.cancel()

    assert statements_on_loop == []


async def test_a_slow_database_does_not_stall_other_coroutines(db) -> None:
    """While one request's write waits on the database, the loop keeps serving everyone else."""
    ticks = 0
    done = False

    async def heartbeat() -> None:
        nonlocal ticks
        while not done:
            ticks += 1
            await asyncio.sleep(0.01)

    def slow_write() -> str:
        time.sleep(0.3)  # e.g. waiting out another writer's lock
        return threading.current_thread().name

    beat = asyncio.create_task(heartbeat())
    thread_name = await run_db(slow_write)
    done = True
    await beat

    assert thread_name != threading.main_thread().name
    assert ticks >= 10


async def test_database_work_finishes_even_when_the_caller_is_cancelled(db) -> None:
    """A disconnecting client cancels its handler; a write already handed off must still land.

    The write is queued behind other work when its caller is cancelled, which is exactly when
    an unshielded executor future would be dropped without ever running.
    """
    busy = threading.Event()
    written: list[str] = []

    def other_request() -> None:
        busy.set()
        time.sleep(0.1)

    def write() -> None:
        written.append("committed")

    ahead = asyncio.create_task(run_db(other_request))
    while not busy.is_set():
        await asyncio.sleep(0.005)
    queued = asyncio.create_task(run_db(write))
    await asyncio.sleep(0)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued
    await ahead

    await run_db(lambda: None)  # runs after everything queued before it
    assert written == ["committed"]
