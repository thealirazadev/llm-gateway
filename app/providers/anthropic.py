"""Anthropic Messages API adapter.

Translation only: system messages are hoisted to the top-level `system` field, `max_tokens`
is mandatory upstream so it falls back to the configured default, and stop reasons map onto
the canonical OpenAI values. Tool calls become `tool_use` blocks and tool results become
`tool_result` blocks in a user turn; consecutive turns of one role are merged into one, which
is how Anthropic expects the results of parallel calls.
"""

import json
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

from app.config import ANTHROPIC_API_VERSION, ANTHROPIC_BASE_URL, get_settings
from app.providers.base import (
    OUTCOME_BAD_RESPONSE,
    OUTCOME_CONNECT_ERROR,
    OUTCOME_HTTP_ERROR,
    Provider,
    ProviderCall,
    ProviderFailure,
    ProviderResult,
    StreamEvent,
    sse_data,
)
from app.schemas import ChatCompletionRequest, ChatCompletionResponse, ChatMessage, Tool, Usage

FINISH_REASONS = {
    "tool_use": "tool_calls",
    "end_turn": "stop",
    "stop_sequence": "stop",
    "max_tokens": "length",
    # The prompt and the answer filled the model's context window before max_tokens was hit.
    "model_context_window_exceeded": "length",
    "refusal": "content_filter",
}


TOOL_CHOICES = {"auto": "auto", "required": "any", "none": "none"}


def _cache_control(message: ChatMessage | Tool) -> dict[str, Any]:
    """The breakpoint a client set, as Anthropic's field, or nothing."""
    if message.cache_control is None:
        return {}
    return {"cache_control": message.cache_control.model_dump(exclude_none=True)}


def _blocks(message: ChatMessage) -> list[dict[str, Any]]:
    """A message as content blocks; a cache breakpoint goes on its last block."""
    blocks = _content_blocks(message)
    if blocks:
        blocks[-1].update(_cache_control(message))
    return blocks


def _content_blocks(message: ChatMessage) -> list[dict[str, Any]]:
    if message.role == "tool":
        return [
            {
                "type": "tool_result",
                "tool_use_id": message.tool_call_id,
                "content": message.content,
            }
        ]
    blocks: list[dict[str, Any]] = (
        [{"type": "text", "text": message.content}] if message.content else []
    )
    for call in message.tool_calls or []:
        blocks.append(
            {
                "type": "tool_use",
                "id": call.id,
                "name": call.function.name,
                "input": json.loads(call.function.arguments or "{}"),
            }
        )
    return blocks


def _messages(body: ChatCompletionRequest) -> list[dict[str, Any]]:
    turns: list[dict[str, Any]] = []
    for message in body.messages:
        if message.role == "system":
            continue
        role = "assistant" if message.role == "assistant" else "user"
        plain = message.role != "tool" and not message.tool_calls and message.cache_control is None
        if plain and role == "assistant" and not message.content:
            # OpenAI accepts an empty answer in the history (one that was cut off, say), but
            # Anthropic refuses the whole request for it. It says nothing, so it is left out,
            # and the user turns on either side of it merge like any two of one role. An empty
            # user turn is still sent: leaving it out could end the request on an assistant
            # turn, which Anthropic would continue as a prefill instead of answering.
            continue
        if turns and turns[-1]["role"] == role:
            previous = turns[-1]
            if isinstance(previous["content"], str):
                text = previous["content"]
                previous["content"] = [{"type": "text", "text": text}] if text else []
            previous["content"].extend(_blocks(message))
        else:
            turns.append({"role": role, "content": message.content if plain else _blocks(message)})
    return turns


def _system(body: ChatCompletionRequest) -> str | list[dict[str, Any]]:
    """System messages joined into one string, or one text block each when any is marked.

    Blocks are only needed to place a cache breakpoint; unmarked requests keep the plain
    string they always sent.
    """
    messages = [message for message in body.messages if message.role == "system"]
    if not any(message.cache_control for message in messages):
        return "\n".join(str(message.content) for message in messages)
    return [
        {"type": "text", "text": str(message.content), **_cache_control(message)}
        for message in messages
        if message.content
    ]


def _tool_options(body: ChatCompletionRequest) -> dict[str, Any]:
    if not body.tools:
        return {}
    options: dict[str, Any] = {
        "tools": [
            {
                "name": tool.function.name,
                **({"description": tool.function.description} if tool.function.description else {}),
                "input_schema": tool.function.parameters or {"type": "object", "properties": {}},
                **_cache_control(tool),
            }
            for tool in body.tools
        ]
    }
    choice = body.tool_choice
    if isinstance(choice, str):
        options["tool_choice"] = {"type": TOOL_CHOICES[choice]}
    elif choice is not None:
        options["tool_choice"] = {"type": "tool", "name": choice.function["name"]}
    if body.parallel_tool_calls is False and choice != "none":
        options["tool_choice"] = {
            **options.get("tool_choice", {"type": "auto"}),
            "disable_parallel_tool_use": True,
        }
    return options


def _prompt_usage(usage: dict[str, Any]) -> tuple[int, int, int]:
    """Prompt tokens, cache reads and cache writes from an Anthropic usage object.

    Anthropic's `input_tokens` counts only the uncached part of the prompt; reads and writes
    are reported beside it. The gateway reports all three as prompt tokens, as OpenAI does.
    """
    uncached = int(usage.get("input_tokens") or 0)
    reads = int(usage.get("cache_read_input_tokens") or 0)
    writes = int(usage.get("cache_creation_input_tokens") or 0)
    return uncached + reads + writes, reads, writes


def _decode_event(data: str) -> dict[str, Any]:
    try:
        payload = json.loads(data)
    except ValueError as exc:
        raise ProviderFailure(
            OUTCOME_BAD_RESPONSE, "anthropic sent a malformed stream event."
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderFailure(OUTCOME_BAD_RESPONSE, "anthropic sent a malformed stream event.")
    return payload


class AnthropicProvider(Provider):
    name = "anthropic"

    def build_call(self, body: ChatCompletionRequest, provider_model: str) -> ProviderCall:
        settings = get_settings()
        api_key = settings.anthropic_api_key
        if not api_key:
            raise ProviderFailure(OUTCOME_CONNECT_ERROR, "ANTHROPIC_API_KEY is not configured.")
        system = _system(body)
        payload: dict[str, Any] = {
            "model": provider_model,
            "messages": _messages(body),
            "max_tokens": body.max_tokens or settings.lgw_default_max_output_tokens,
            **_tool_options(body),
        }
        if system:
            payload["system"] = system
        if body.temperature is not None:
            payload["temperature"] = body.temperature
        if body.top_p is not None:
            payload["top_p"] = body.top_p
        if body.stop is not None:
            payload["stop_sequences"] = [body.stop] if isinstance(body.stop, str) else body.stop
        return ProviderCall(
            url=f"{ANTHROPIC_BASE_URL}/messages",
            headers={
                "x-api-key": api_key,
                "anthropic-version": ANTHROPIC_API_VERSION,
                "Content-Type": "application/json",
            },
            payload=payload,
        )

    def build_stream_call(self, body: ChatCompletionRequest, provider_model: str) -> ProviderCall:
        call = self.build_call(body, provider_model)
        return replace(call, payload={**call.payload, "stream": True})

    def parse_response(
        self, payload: dict[str, Any], request_id: str, model: str
    ) -> ProviderResult:
        usage = payload.get("usage") or {}
        prompt_tokens, cached_tokens, written_tokens = _prompt_usage(usage)
        completion_tokens = int(usage.get("output_tokens", 0))
        blocks = payload["content"]
        if not isinstance(blocks, list):
            raise TypeError("response content is not a list of blocks")
        text = "".join(
            str(block.get("text", "")) for block in blocks if block.get("type") == "text"
        )
        tool_calls = [
            {
                "id": block["id"],
                "type": "function",
                "function": {
                    "name": block["name"],
                    "arguments": json.dumps(block.get("input", {})),
                },
            }
            for block in blocks
            if block.get("type") == "tool_use"
        ]
        response = ChatCompletionResponse.model_validate(
            {
                "id": f"chatcmpl-{request_id}",
                "object": "chat.completion",
                "created": int(time.time()),
                "model": model,
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": text or (None if tool_calls else ""),
                            "tool_calls": tool_calls or None,
                        },
                        "finish_reason": FINISH_REASONS.get(payload.get("stop_reason") or ""),
                    }
                ],
                "usage": Usage.of(prompt_tokens, completion_tokens, cached_tokens, written_tokens),
            }
        )
        return ProviderResult(
            response=response,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_prompt_tokens=cached_tokens,
            cache_write_prompt_tokens=written_tokens,
        )

    async def translate_stream(self, lines: AsyncIterator[str]) -> AsyncIterator[StreamEvent]:
        """Map Anthropic's typed events onto canonical chunks.

        Input tokens, cache reads and cache writes included, arrive once on `message_start`;
        the running output count arrives on `message_delta`, whose last value is the final one.
        """
        tool_index: dict[int, int] = {}  # content block index -> OpenAI tool call index
        async for data in sse_data(lines):
            payload = _decode_event(data)
            kind = payload.get("type")
            if kind == "message_start":
                usage = (payload.get("message") or {}).get("usage") or {}
                if "input_tokens" in usage:
                    prompt_tokens, cached_tokens, written_tokens = _prompt_usage(usage)
                    # `message_start` reports the final input count but only the output count
                    # so far (typically 1). Recording that as reported usage would bill a
                    # stream that dies before `message_delta` for one output token and mark it
                    # as provider-reported; leaving it unset keeps the estimate fallback.
                    yield StreamEvent(
                        role="assistant",
                        prompt_tokens=prompt_tokens,
                        cached_prompt_tokens=cached_tokens,
                        cache_write_prompt_tokens=written_tokens,
                    )
                else:
                    yield StreamEvent(role="assistant")
            elif kind == "content_block_start":
                block = payload.get("content_block") or {}
                if block.get("type") == "tool_use":
                    index = tool_index.setdefault(payload["index"], len(tool_index))
                    call = {"name": block["name"], "arguments": ""}
                    yield StreamEvent(
                        tool_calls=[
                            {
                                "index": index,
                                "id": block["id"],
                                "type": "function",
                                "function": call,
                            }
                        ]
                    )
            elif kind == "content_block_delta":
                delta = payload.get("delta") or {}
                if delta.get("type") == "text_delta":
                    yield StreamEvent(content=str(delta.get("text", "")))
                elif delta.get("type") == "input_json_delta" and payload.get("index") in tool_index:
                    arguments = str(delta.get("partial_json", ""))
                    yield StreamEvent(
                        tool_calls=[
                            {
                                "index": tool_index[payload["index"]],
                                "function": {"arguments": arguments},
                            }
                        ]
                    )
            elif kind == "message_delta":
                usage = payload.get("usage") or {}
                stop_reason = (payload.get("delta") or {}).get("stop_reason")
                yield StreamEvent(
                    # An unrecognised stop reason still terminates the stream for the client.
                    finish_reason=FINISH_REASONS.get(stop_reason, "stop") if stop_reason else None,
                    completion_tokens=(
                        int(usage["output_tokens"]) if "output_tokens" in usage else None
                    ),
                )
            elif kind == "error":
                error = payload.get("error") or {}
                raise ProviderFailure(
                    OUTCOME_HTTP_ERROR,
                    str(error.get("message") or "anthropic failed mid-stream."),
                )

    def translate_error(self, status_code: int, payload: dict[str, Any] | None) -> str:
        error = (payload or {}).get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return str(error["message"])
        return f"The upstream provider returned status {status_code}."


PROVIDER = AnthropicProvider()
