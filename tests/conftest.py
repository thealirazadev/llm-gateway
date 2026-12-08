"""Shared fixtures. Every test runs against a fresh SQLite file built by the migrations,
and never touches the network: upstreams are httpx.MockTransport handlers."""

import asyncio
import json
import os
import shutil
from collections.abc import AsyncIterator, Callable, Iterator
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
import pytest_asyncio
from alembic import command
from alembic.config import Config

from app.auth import generate_key
from app.config import get_settings
from app.db import build_engine, session_scope, set_engine
from app.models import ModelRoute, Price, VirtualKey, utcnow
from app.providers import base

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session", autouse=True)
def _test_environment() -> Iterator[None]:
    os.environ["OPENAI_API_KEY"] = "sk-test-openai"
    os.environ["ANTHROPIC_API_KEY"] = "sk-ant-test"
    os.environ["GEMINI_API_KEY"] = "gemini-test"
    os.environ["DATABASE_URL"] = "sqlite:///:memory:"
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.fixture(scope="session")
def migrated_template(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """Run the migrations once per session; tests copy the result."""
    template = tmp_path_factory.mktemp("template") / "template.db"
    config = Config(str(ROOT / "alembic.ini"))
    config.set_main_option("script_location", str(ROOT / "migrations"))
    config.set_main_option("sqlalchemy.url", f"sqlite:///{template}")
    command.upgrade(config, "head")
    return template


@pytest.fixture
def db(migrated_template: Path, tmp_path: Path) -> Iterator[Path]:
    path = tmp_path / "gateway.db"
    shutil.copyfile(migrated_template, path)
    engine = build_engine(f"sqlite:///{path}")
    set_engine(engine)
    yield path
    engine.dispose()


@pytest.fixture
def api_key(db: Path) -> str:
    raw_key, key_hash, last4 = generate_key()
    with session_scope() as session:
        session.add(
            VirtualKey(
                name="test-key",
                key_hash=key_hash,
                key_last4=last4,
                cache_enabled=False,
                active=True,
                created_at=utcnow(),
            )
        )
    return raw_key


@pytest.fixture
def seed_route(db: Path) -> Callable[..., None]:
    def _seed(
        model: str = "gpt-4.1-mini",
        provider: str = "openai",
        provider_model: str = "gpt-4.1-mini",
        position: int = 1,
    ) -> None:
        with session_scope() as session:
            session.add(
                ModelRoute(
                    model=model,
                    position=position,
                    provider=provider,
                    provider_model=provider_model,
                    active=True,
                )
            )

    return _seed


@pytest.fixture
def seed_price(db: Path) -> Callable[..., int]:
    def _seed(
        provider: str = "openai",
        provider_model: str = "gpt-4.1-mini",
        input_usd: str = "0.40",
        output_usd: str = "1.60",
        effective_at: datetime | None = None,
        cached_usd: str | None = None,
        cache_write_usd: str | None = None,
    ) -> int:
        with session_scope() as session:
            price = Price(
                provider=provider,
                provider_model=provider_model,
                input_usd_per_mtok=Decimal(input_usd),
                output_usd_per_mtok=Decimal(output_usd),
                cached_input_usd_per_mtok=None if cached_usd is None else Decimal(cached_usd),
                cache_write_usd_per_mtok=(
                    None if cache_write_usd is None else Decimal(cache_write_usd)
                ),
                effective_at=effective_at or (utcnow() - timedelta(days=1)),
                created_at=utcnow(),
            )
            session.add(price)
            session.flush()
            return int(price.id)

    return _seed


@pytest.fixture
def upstream() -> Iterator[Callable[[Callable[[httpx.Request], httpx.Response]], None]]:
    """Install a mock upstream for the shared provider client."""

    def _install(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        base.set_client(httpx.AsyncClient(transport=httpx.MockTransport(handler)))

    yield _install
    base.set_client(None)


@pytest_asyncio.fixture
async def client(db: Path) -> httpx.AsyncClient:
    from app.main import create_app

    transport = httpx.ASGITransport(app=create_app())
    async with httpx.AsyncClient(
        transport=transport, base_url="http://gateway.test"
    ) as async_client:
        yield async_client


def sse_upstream(
    *payloads: str,
    status_code: int = 200,
    stall: float | None = None,
) -> Callable[[httpx.Request], httpx.Response]:
    """Mock upstream that emits the given SSE payloads one frame at a time.

    `stall` keeps the connection open after the last frame so a test can cut the client off
    mid-stream; without it the generator simply ends, which is a clean upstream close.
    """

    async def body() -> AsyncIterator[bytes]:
        for payload in payloads:
            yield f"data: {payload}\n\n".encode()
        if stall is not None:
            await asyncio.sleep(stall)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code, content=body(), headers={"content-type": "text/event-stream"}
        )

    return handler


def openai_chunk(delta: dict, finish_reason: str | None = None) -> str:
    return json.dumps(
        {
            "id": "chatcmpl-upstream",
            "object": "chat.completion.chunk",
            "created": 1753600000,
            "model": "gpt-4.1-mini",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish_reason}],
        }
    )


def openai_usage_chunk(prompt_tokens: int = 184, completion_tokens: int = 96) -> str:
    return json.dumps(
        {
            "id": "chatcmpl-upstream",
            "object": "chat.completion.chunk",
            "created": 1753600000,
            "model": "gpt-4.1-mini",
            "choices": [],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        }
    )


def sse_payloads(text: str) -> list[str]:
    """Split an SSE response body back into its `data:` payloads."""
    return [line[5:].strip() for line in text.splitlines() if line.startswith("data:")]


def openai_response(
    content: str = "Hello there.",
    prompt_tokens: int = 184,
    completion_tokens: int = 96,
) -> dict:
    return {
        "id": "chatcmpl-upstream",
        "object": "chat.completion",
        "created": 1753600000,
        "model": "gpt-4.1-mini",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }
