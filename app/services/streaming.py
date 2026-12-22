"""SSE relay with accounting.

The upstream head is validated by the attempt loop before a single byte reaches the client, so
a stream rejected upstream fails over exactly like a non-streaming attempt. By the time the
relay starts, the winning route is fixed: there is no mid-stream provider switch, and the cost
of tokens actually generated is recorded whether the stream completes or dies upstream.
"""

import json
import time
from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field
from decimal import Decimal

import httpx
from fastapi.responses import StreamingResponse
from sqlalchemy import update
from sqlalchemy.exc import SQLAlchemyError
from starlette.background import BackgroundTask

from app.db import run_db, session_scope
from app.errors import envelope, upstream_error
from app.logging import get_logger
from app.models import ModelRoute
from app.models import Request as RequestRow
from app.providers.base import (
    OUTCOME_BAD_RESPONSE,
    OUTCOME_CONNECT_ERROR,
    OUTCOME_OK,
    OUTCOME_TIMEOUT,
    UPSTREAM_EXCERPT_CHARS,
    Provider,
    ProviderFailure,
    StreamEvent,
)
from app.schemas import (
    ChatCompletionChunk,
    ChatCompletionRequest,
    ChunkChoice,
    ChunkDelta,
    Usage,
    chunk_json,
    prompt_parts,
)
from app.services.budget import finalizable_request, settle_request
from app.services.cache import CachedAnswer
from app.services.cost import (
    compute_cost,
    estimate_prompt_tokens,
    estimate_tokens,
    resolve_price,
)
from app.services.router import record_attempt

logger = get_logger(__name__)

SSE_DONE = b"data: [DONE]\n\n"

# Every placeholder is shorter than this, which bounds how much text the restoration
# buffer may ever hold back.
MAX_PLACEHOLDER_CHARS = 24

_STATUS_EVENTS = {
    "ok": "request.completed",
    "failed": "request.failed",
    "cut_off": "request.cut_off",
}


class RestorationBuffer:
    """Holds back trailing text that could still turn out to be a placeholder.

    A placeholder split across two upstream chunks would otherwise reach the client
    unrestored, so any suffix that is a proper prefix of a known placeholder is kept until the
    next chunk completes it or the stream ends. Requests with nothing redacted bypass the
    buffer entirely, so the common path adds no latency.
    """

    def __init__(self, placeholders: Mapping[str, str]) -> None:
        self._placeholders = dict(placeholders)
        self._hold_limit = min(
            MAX_PLACEHOLDER_CHARS,
            max((len(key) for key in self._placeholders), default=0),
        )
        self._held = ""

    def push(self, text: str) -> str:
        if not self._placeholders:
            return text
        combined = self._held + text
        keep = self._pending_length(combined)
        cut = len(combined) - keep
        self._held = combined[cut:]
        return self._restore(combined[:cut])

    def flush(self) -> str:
        held, self._held = self._held, ""
        return self._restore(held)

    def _pending_length(self, text: str) -> int:
        for size in range(min(len(text), self._hold_limit), 0, -1):
            suffix = text[-size:]
            if any(key.startswith(suffix) and len(key) > size for key in self._placeholders):
                return size
        return 0

    def _restore(self, text: str) -> str:
        for placeholder, value in self._placeholders.items():
            text = text.replace(placeholder, value)
        return text


@dataclass
class _StreamState:
    # A stream that neither completes nor fails upstream was cut off by the client.
    status: str = "cut_off"
    outcome: str = OUTCOME_OK
    error_code: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cached_prompt_tokens: int = 0
    cache_write_prompt_tokens: int = 0
    # Deltas are collected and joined on read: `text += delta` on an attribute copies the whole
    # string every time, which turns a long stream quadratic.
    parts: list[str] = field(default_factory=list)
    ttfb_ms: int | None = None
    finish_reason: str | None = None

    @property
    def text(self) -> str:
        """Everything the upstream has generated so far."""
        return "".join(self.parts)


def _resolve_usage(state: _StreamState, body: ChatCompletionRequest) -> tuple[int, int, bool]:
    """Provider-reported usage always wins; a stream that died before reporting is estimated."""
    estimated = state.prompt_tokens is None or state.completion_tokens is None
    prompt_tokens = (
        state.prompt_tokens
        if state.prompt_tokens is not None
        else estimate_prompt_tokens(prompt_parts(body))
    )
    completion_tokens = (
        state.completion_tokens
        if state.completion_tokens is not None
        else estimate_tokens(state.text)
    )
    return prompt_tokens, completion_tokens, estimated


def _persist(
    route: ModelRoute,
    request_id: str,
    body: ChatCompletionRequest,
    state: _StreamState,
    started: float,
) -> None:
    """Write the attempt row and finalize the request row, cost included, exactly once."""
    prompt_tokens, completion_tokens, estimated = _resolve_usage(state, body)
    latency_ms = int((time.perf_counter() - started) * 1000)
    try:
        with session_scope() as session:
            price = resolve_price(session, route.provider, route.provider_model)
            if price is None:
                logger.error(
                    "prices.missing",
                    extra={
                        "request_id": request_id,
                        "provider": route.provider,
                        "provider_model": route.provider_model,
                    },
                )
                cost = Decimal("0")
                price_id = None
            else:
                cost = compute_cost(
                    price,
                    prompt_tokens,
                    completion_tokens,
                    state.cached_prompt_tokens,
                    state.cache_write_prompt_tokens,
                )
                price_id = price.id
            record_attempt(session, request_id, route, state.outcome, 200, latency_ms)
            session.execute(
                update(RequestRow)
                .where(RequestRow.id == request_id, finalizable_request())
                .values(
                    status=state.status,
                    provider=route.provider,
                    provider_model=route.provider_model,
                    prompt_tokens=prompt_tokens,
                    completion_tokens=completion_tokens,
                    cached_prompt_tokens=state.cached_prompt_tokens,
                    cache_write_prompt_tokens=state.cache_write_prompt_tokens,
                    tokens_estimated=estimated,
                    cost_usd=cost,
                    price_id=price_id,
                    latency_ms=latency_ms,
                    ttfb_ms=state.ttfb_ms,
                    error_code=state.error_code,
                )
            )
            settle_request(session, request_id, cost)
    except SQLAlchemyError as exc:
        logger.error("audit.finalize_failed", extra={"request_id": request_id, "reason": str(exc)})
        return
    logger.info(
        _STATUS_EVENTS[state.status],
        extra={
            "request_id": request_id,
            "provider": route.provider,
            "provider_model": route.provider_model,
            "streamed": True,
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "tokens_estimated": estimated,
            "cost_usd": str(cost),
            "ttfb_ms": state.ttfb_ms,
            "latency_ms": latency_ms,
        },
    )


@dataclass
class OpenedStream:
    """An upstream stream whose first event has already arrived, so its route is committed."""

    upstream: httpx.Response
    # Usage-only events that came first, then the first event the client will see.
    head: list[StreamEvent]
    rest: AsyncIterator[StreamEvent]
    ttfb_ms: int

    async def events(self) -> AsyncIterator[StreamEvent]:
        for event in self.head:
            yield event
        async for event in self.rest:
            yield event


def _visible(event: StreamEvent) -> bool:
    """Whether the relay writes anything to the client for this event."""
    return bool(event.role or event.content or event.tool_calls or event.finish_reason is not None)


async def await_first_event(
    provider: Provider, upstream: httpx.Response, started: float, attempt_started: float
) -> OpenedStream:
    """Wait for the first visible event of an open stream before any byte reaches the client.

    A provider can accept a stream with 200 and then fail it at once (Anthropic sends an
    overloaded error event, OpenAI an error payload), or stall before sending anything. Until
    the first event arrives nothing has been relayed, so such a failure is raised as a
    ProviderFailure and fails over to the next route, like a rejected stream head, instead of
    ending the client's stream with an error and billing an estimated prompt.
    """
    events = provider.translate_stream(upstream.aiter_lines())
    head: list[StreamEvent] = []
    try:
        # Usage can arrive ahead of any output (Gemini reports it on a blocked prompt, which
        # has no answer), so the route is committed by the first event the client would see.
        while not head or not _visible(head[-1]):
            head.append(await anext(events))
    except BaseException as exc:
        await _discard(events, upstream)
        latency_ms = int((time.perf_counter() - attempt_started) * 1000)
        if isinstance(exc, ProviderFailure):
            exc.latency_ms = latency_ms
            raise
        if isinstance(exc, StopAsyncIteration):
            raise ProviderFailure(
                OUTCOME_BAD_RESPONSE,
                f"{provider.name} ended the stream before answering.",
                latency_ms=latency_ms,
            ) from None
        if isinstance(exc, httpx.TimeoutException):
            raise ProviderFailure(
                OUTCOME_TIMEOUT, f"{provider.name} timed out.", latency_ms=latency_ms
            ) from exc
        if isinstance(exc, httpx.HTTPError):
            raise ProviderFailure(
                OUTCOME_CONNECT_ERROR, f"Could not reach {provider.name}.", latency_ms=latency_ms
            ) from exc
        if isinstance(exc, Exception):
            logger.warning(
                "upstream.bad_response",
                extra={"provider": provider.name, "reason": str(exc)[:UPSTREAM_EXCERPT_CHARS]},
            )
            raise ProviderFailure(
                OUTCOME_BAD_RESPONSE,
                f"{provider.name} returned a malformed response.",
                latency_ms=latency_ms,
            ) from exc
        raise  # cancelled: the client left, and the upstream is already closed
    return OpenedStream(upstream, head, events, int((time.perf_counter() - started) * 1000))


async def _discard(events: AsyncIterator[StreamEvent], upstream: httpx.Response) -> None:
    aclose = getattr(events, "aclose", None)
    try:
        if aclose is not None:
            await aclose()
    except Exception as exc:  # a translator that fails while closing changes nothing here
        logger.warning("stream.close_failed", extra={"reason": str(exc)})
    try:
        await upstream.aclose()
    except (httpx.HTTPError, RuntimeError) as exc:
        logger.warning("stream.close_failed", extra={"reason": str(exc)})


def stream_completion(
    provider: Provider,
    upstream: httpx.Response,
    body: ChatCompletionRequest,
    route: ModelRoute,
    request_id: str,
    cache_state: str,
    started: float,
    placeholders: Mapping[str, str] | None = None,
    on_complete: Callable[[CachedAnswer], None] | None = None,
    opened: OpenedStream | None = None,
) -> StreamingResponse:
    """Relay an open upstream stream as OpenAI chunks and account for it exactly once.

    ``opened`` carries a stream whose first event was already read by await_first_event.
    """
    state = _StreamState()
    if opened is not None:
        state.ttfb_ms = opened.ttfb_ms
    buffer = RestorationBuffer(placeholders or {})
    # Each tool call's arguments stream separately, so each gets its own restoration buffer.
    tool_buffers: dict[int, RestorationBuffer] = {}
    created = int(time.time())
    include_usage = bool(body.stream_options and body.stream_options.include_usage)

    def frame(choices: list[ChunkChoice], usage: Usage | None = None) -> bytes:
        chunk = ChatCompletionChunk(
            id=f"chatcmpl-{request_id}",
            created=created,
            model=body.model,
            choices=choices,
            usage=usage,
        )
        return f"data: {chunk_json(chunk)}\n\n".encode()

    def delta_frame(delta: ChunkDelta, finish_reason: str | None = None) -> bytes:
        return frame([ChunkChoice(index=0, delta=delta, finish_reason=finish_reason)])

    def restore_call(call: dict) -> dict:
        function = call.get("function") or {}
        arguments = function.get("arguments")
        if not arguments:
            return call
        state.parts.append(arguments)
        pending = tool_buffers.setdefault(call["index"], RestorationBuffer(placeholders or {}))
        return {**call, "function": {**function, "arguments": pending.push(arguments)}}

    def flush() -> list[bytes]:
        frames = []
        tail = buffer.flush()
        if tail:
            frames.append(delta_frame(ChunkDelta(content=tail)))
        tails = [
            {"index": index, "function": {"arguments": tail}}
            for index, pending in sorted(tool_buffers.items())
            if (tail := pending.flush())
        ]
        if tails:
            frames.append(delta_frame(ChunkDelta(tool_calls=tails)))
        return frames

    def error_frame(message: str | None) -> bytes:
        error = upstream_error(message) if message else upstream_error()
        return f"data: {json.dumps(envelope(error), separators=(',', ':'))}\n\n".encode()

    async def relay() -> AsyncIterator[bytes]:
        try:
            events = (
                opened.events()
                if opened is not None
                else provider.translate_stream(upstream.aiter_lines())
            )
            async for event in events:
                if state.ttfb_ms is None:
                    state.ttfb_ms = int((time.perf_counter() - started) * 1000)
                if event.prompt_tokens is not None:
                    state.prompt_tokens = event.prompt_tokens
                if event.completion_tokens is not None:
                    state.completion_tokens = event.completion_tokens
                if event.cached_prompt_tokens is not None:
                    state.cached_prompt_tokens = event.cached_prompt_tokens
                if event.cache_write_prompt_tokens is not None:
                    state.cache_write_prompt_tokens = event.cache_write_prompt_tokens
                if event.role is not None:
                    yield delta_frame(ChunkDelta(role=event.role))
                if event.content:
                    state.parts.append(event.content)
                    released = buffer.push(event.content)
                    if released:
                        yield delta_frame(ChunkDelta(content=released))
                if event.tool_calls:
                    calls = [restore_call(call) for call in event.tool_calls]
                    yield delta_frame(ChunkDelta(tool_calls=calls))
                if event.finish_reason is not None:
                    state.finish_reason = event.finish_reason
                    for item in flush():
                        yield item
                    yield delta_frame(ChunkDelta(), finish_reason=event.finish_reason)
            for item in flush():
                yield item
            if state.finish_reason is None:
                # Every provider ends a complete answer with a finish reason. An upstream that
                # closed without one was cut off, so the client must not read [DONE] as a
                # complete answer, and the truncated text must not reach the cache.
                raise ProviderFailure(
                    OUTCOME_BAD_RESPONSE, f"{provider.name} ended the stream before finishing."
                )
            if include_usage:
                prompt_tokens, completion_tokens, _ = _resolve_usage(state, body)
                yield frame(
                    [],
                    Usage.of(
                        prompt_tokens,
                        completion_tokens,
                        state.cached_prompt_tokens,
                        state.cache_write_prompt_tokens,
                    ),
                )
            yield SSE_DONE
            state.status = "ok"
        except ProviderFailure as failure:
            state.status = "failed"
            state.outcome = failure.outcome
            state.error_code = "upstream_error"
            yield error_frame(failure.message)
        except httpx.HTTPError as exc:
            state.status = "failed"
            state.outcome = (
                OUTCOME_TIMEOUT
                if isinstance(exc, httpx.TimeoutException)
                else OUTCOME_CONNECT_ERROR
            )
            state.error_code = "upstream_error"
            yield error_frame(None)
        except Exception as exc:
            # An exception escaping this generator skips the response background task, which
            # would leave the row in_flight forever with the tokens already generated unbilled
            # and the upstream socket open. Anything a translator can raise on a malformed
            # payload is therefore caught here and recorded as a failed attempt. CancelledError
            # is a BaseException, so a disconnected client still reaches the cut_off path.
            state.status = "failed"
            state.outcome = OUTCOME_BAD_RESPONSE
            state.error_code = "upstream_error"
            logger.error(
                "stream.translation_failed",
                extra={
                    "request_id": request_id,
                    "provider": route.provider,
                    "error_class": type(exc).__name__,
                    "reason": str(exc)[:UPSTREAM_EXCERPT_CHARS],
                },
            )
            yield error_frame(None)

    async def finish() -> None:
        """Close upstream and account for the stream however it ended.

        A client that disappears mid-stream leaves the relay suspended forever, so this
        cannot live in the generator: Starlette cancels the send task and runs the response
        background task afterwards, which is the one point every ending passes through.
        Tokens already generated were billed by the provider and are never refunded, so the
        row is finalized `cut_off` with the cost observed so far.
        """
        await _close(upstream, request_id)
        await run_db(_persist, route, request_id, body, state, started)
        if on_complete is not None and state.status == "ok":
            prompt_tokens, completion_tokens, _ = _resolve_usage(state, body)
            await run_db(
                on_complete,
                CachedAnswer(state.text, state.finish_reason, prompt_tokens, completion_tokens),
            )

    return StreamingResponse(
        relay(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "X-LGW-Provider": route.provider,
            "X-LGW-Cache": cache_state,
        },
        background=BackgroundTask(finish),
    )


async def _close(upstream: httpx.Response, request_id: str) -> None:
    try:
        await upstream.aclose()
    except (httpx.HTTPError, RuntimeError) as exc:
        logger.warning("stream.close_failed", extra={"request_id": request_id, "reason": str(exc)})
