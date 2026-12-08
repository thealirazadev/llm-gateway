"""OpenAI adapter. The canonical format is OpenAI's, so this adapter is a passthrough."""

import json
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

from app.config import OPENAI_BASE_URL, get_settings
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
from app.schemas import ChatCompletionRequest, ChatCompletionResponse


def _decode_chunk(data: str) -> dict[str, Any]:
    try:
        payload = json.loads(data)
    except ValueError as exc:
        raise ProviderFailure(
            OUTCOME_BAD_RESPONSE, "openai sent a malformed stream chunk."
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderFailure(OUTCOME_BAD_RESPONSE, "openai sent a malformed stream chunk.")
    return payload


class OpenAIProvider(Provider):
    name = "openai"

    def build_call(self, body: ChatCompletionRequest, provider_model: str) -> ProviderCall:
        settings = get_settings()
        api_key = settings.openai_api_key
        if not api_key:
            raise ProviderFailure(OUTCOME_CONNECT_ERROR, "OPENAI_API_KEY is not configured.")
        payload: dict[str, Any] = {
            "model": provider_model,
            "messages": [
                # extra_content is Gemini state and cache_control Anthropic's; OpenAI has no
                # field for either.
                message.model_dump(
                    exclude_none=True,
                    exclude={
                        "content": True,
                        "cache_control": True,
                        "tool_calls": {"__all__": {"extra_content"}},
                    },
                )
                | {"content": message.content}
                for message in body.messages
            ],
        }
        if body.tools:
            payload["tools"] = [
                tool.model_dump(exclude_none=True, exclude={"cache_control"}) for tool in body.tools
            ]
        for field_name in ("temperature", "top_p", "stop", "tool_choice", "parallel_tool_calls"):
            value = getattr(body, field_name)
            if value is not None:
                payload[field_name] = value.model_dump() if hasattr(value, "model_dump") else value
        # The budget hold assumes the completion is capped at max_tokens, or the configured
        # default when the client sent none, so the cap is always sent upstream: without it
        # the model may generate up to its own limit and blow far past the reservation.
        # `max_completion_tokens` is the field every current chat model accepts; reasoning
        # models reject the legacy `max_tokens`.
        payload["max_completion_tokens"] = body.max_tokens or settings.lgw_default_max_output_tokens
        return ProviderCall(
            url=f"{OPENAI_BASE_URL}/chat/completions",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            payload=payload,
        )

    def build_stream_call(self, body: ChatCompletionRequest, provider_model: str) -> ProviderCall:
        call = self.build_call(body, provider_model)
        payload = dict(call.payload)
        payload["stream"] = True
        # Usage is requested upstream unconditionally: the gateway must account for every
        # stream even when the client did not ask to see the usage chunk.
        payload["stream_options"] = {"include_usage": True}
        return replace(call, payload=payload)

    async def translate_stream(self, lines: AsyncIterator[str]) -> AsyncIterator[StreamEvent]:
        async for data in sse_data(lines):
            if data == "[DONE]":
                return
            payload = _decode_chunk(data)
            error = payload.get("error")
            if isinstance(error, dict):
                raise ProviderFailure(
                    OUTCOME_HTTP_ERROR,
                    str(error.get("message") or "openai failed mid-stream."),
                )
            usage = payload.get("usage")
            if isinstance(usage, dict):
                yield StreamEvent(
                    prompt_tokens=int(usage.get("prompt_tokens", 0)),
                    completion_tokens=int(usage.get("completion_tokens", 0)),
                    cached_prompt_tokens=_cached_tokens(usage),
                )
            for choice in payload.get("choices") or []:
                delta = choice.get("delta") or {}
                event = StreamEvent(
                    role=delta.get("role"),
                    content=delta.get("content"),
                    tool_calls=delta.get("tool_calls") or None,
                    finish_reason=choice.get("finish_reason"),
                )
                if (
                    event.role
                    or event.content is not None
                    or event.tool_calls
                    or event.finish_reason
                ):
                    yield event

    def parse_response(
        self, payload: dict[str, Any], request_id: str, model: str
    ) -> ProviderResult:
        usage = payload.get("usage") or {}
        prompt_tokens = int(usage.get("prompt_tokens", 0))
        completion_tokens = int(usage.get("completion_tokens", 0))
        cached_tokens = _cached_tokens(usage)
        response = ChatCompletionResponse.model_validate(
            {
                "id": f"chatcmpl-{request_id}",
                "object": "chat.completion",
                "created": payload.get("created", 0),
                "model": model,
                "choices": [
                    {
                        "index": choice.get("index", index),
                        "message": {
                            "role": choice.get("message", {}).get("role", "assistant"),
                            "content": choice.get("message", {}).get("content"),
                            "tool_calls": choice.get("message", {}).get("tool_calls"),
                        },
                        "finish_reason": choice.get("finish_reason"),
                    }
                    for index, choice in enumerate(payload.get("choices") or [])
                ],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": int(
                        usage.get("total_tokens", prompt_tokens + completion_tokens)
                    ),
                    "prompt_tokens_details": (
                        {"cached_tokens": cached_tokens} if cached_tokens else None
                    ),
                },
            }
        )
        if not response.choices:
            raise ValueError("response contained no choices")
        return ProviderResult(
            response=response,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_prompt_tokens=cached_tokens,
        )

    def translate_error(self, status_code: int, payload: dict[str, Any] | None) -> str:
        error = (payload or {}).get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return str(error["message"])
        return f"The upstream provider returned status {status_code}."


PROVIDER = OpenAIProvider()


def _cached_tokens(usage: dict[str, Any]) -> int:
    """Prompt tokens OpenAI served from its automatic prompt cache; part of prompt_tokens."""
    details = usage.get("prompt_tokens_details")
    return int(details.get("cached_tokens") or 0) if isinstance(details, dict) else 0
