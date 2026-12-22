"""Gemini generateContent adapter.

Translation only: system messages become `systemInstruction`, the assistant role becomes
`model`, sampling options move into `generationConfig`, and finish reasons map onto the
canonical OpenAI values. Tools become `functionDeclarations`, tool calls `functionCall` parts,
and tool results `functionResponse` parts; consecutive turns of one role are merged.
"""

import json
import secrets
import time
from collections.abc import AsyncIterator
from typing import Any

from app.config import GEMINI_BASE_URL, get_settings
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
from app.schemas import (
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatMessage,
    ToolCall,
    Usage,
)

FINISH_REASONS = {
    "STOP": "stop",
    "MAX_TOKENS": "length",
    "SAFETY": "content_filter",
    "RECITATION": "content_filter",
    "PROHIBITED_CONTENT": "content_filter",
    "BLOCKLIST": "content_filter",
    "SPII": "content_filter",
    "IMAGE_SAFETY": "content_filter",
}

TOOL_MODES = {"auto": "AUTO", "required": "ANY", "none": "NONE"}

# Google's documented stand-in for a function call Gemini did not make itself (a history
# from another provider after failover, or one a client built), so validation skips it.
SKIP_SIGNATURE = "skip_thought_signature_validator"

# ErrorInfo reasons Google attaches to a 400 when the API key itself is the problem.
_CREDENTIAL_REASONS = frozenset({"API_KEY_INVALID", "API_KEY_EXPIRED"})


def _text_of(candidate: dict[str, Any]) -> str:
    """The answer text. Thought-summary parts are reasoning, not answer, and are dropped."""
    parts = (candidate.get("content") or {}).get("parts") or []
    return "".join(str(part.get("text", "")) for part in parts if not part.get("thought"))


def _tool_calls(candidate: dict[str, Any]) -> list[dict[str, Any]]:
    """Gemini's function calls in OpenAI's shape. Gemini ids are optional, so one is minted.

    A thought signature rides on the call in `extra_content`, where Google's own OpenAI
    endpoint puts it, so a client that echoes the assistant message returns it unchanged.
    """
    parts = (candidate.get("content") or {}).get("parts") or []
    return [
        {
            "id": call.get("id") or f"call_{secrets.token_hex(8)}",
            "type": "function",
            "function": {"name": call["name"], "arguments": json.dumps(call.get("args") or {})},
            **(
                {"extra_content": {"google": {"thought_signature": part["thoughtSignature"]}}}
                if part.get("thoughtSignature")
                else {}
            ),
        }
        for part in parts
        if isinstance(call := part.get("functionCall"), dict)
    ]


def _signature(call: ToolCall) -> str | None:
    google = (call.extra_content or {}).get("google")
    signature = google.get("thought_signature") if isinstance(google, dict) else None
    return signature if isinstance(signature, str) and signature else None


def _finish(reason: str, called: bool, unknown: str | None) -> str | None:
    # Gemini ends a turn that calls functions with a plain STOP.
    return "tool_calls" if called and reason == "STOP" else FINISH_REASONS.get(reason, unknown)


def _parts(message: ChatMessage, names: dict[str, str]) -> list[dict[str, Any]]:
    if message.role == "tool":
        # Gemini matches a result to its call by function name, which only the call carries.
        name = names.get(message.tool_call_id or "", message.tool_call_id)
        return [{"functionResponse": {"name": name, "response": {"content": message.content}}}]
    parts: list[dict[str, Any]] = [{"text": message.content}] if message.content else []
    for index, call in enumerate(message.tool_calls or []):
        names[call.id] = call.function.name
        args = json.loads(call.function.arguments or "{}")
        part: dict[str, Any] = {"functionCall": {"name": call.function.name, "args": args}}
        # The signature goes back on the part it came on. Gemini signs only the first call
        # of a turn and requires that one, so an unsigned first call gets the stand-in.
        signature = _signature(call) or (SKIP_SIGNATURE if index == 0 else None)
        if signature:
            part["thoughtSignature"] = signature
        parts.append(part)
    return parts


def _contents(body: ChatCompletionRequest) -> list[dict[str, Any]]:
    names: dict[str, str] = {}
    contents: list[dict[str, Any]] = []
    for message in body.messages:
        if message.role == "system":
            continue
        role = "model" if message.role == "assistant" else "user"
        plain = message.role != "tool" and not message.tool_calls
        if plain and role == "model" and not message.content:
            # Gemini refuses a request with an empty text part, which OpenAI accepts as an
            # empty answer in the history; it says nothing, so it is left out.
            continue
        parts = [{"text": message.content}] if plain else _parts(message, names)
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": parts})
    return contents


def _tool_options(body: ChatCompletionRequest) -> dict[str, Any]:
    if not body.tools:
        return {}
    declarations = []
    for tool in body.tools:
        declaration: dict[str, Any] = {"name": tool.function.name}
        if tool.function.description:
            declaration["description"] = tool.function.description
        if tool.function.parameters:
            # Full JSON Schema; the older `parameters` field takes only an OpenAPI subset.
            declaration["parametersJsonSchema"] = tool.function.parameters
        declarations.append(declaration)
    options: dict[str, Any] = {"tools": [{"functionDeclarations": declarations}]}
    choice = body.tool_choice
    if isinstance(choice, str):
        options["toolConfig"] = {"functionCallingConfig": {"mode": TOOL_MODES[choice]}}
    elif choice is not None:
        options["toolConfig"] = {
            "functionCallingConfig": {
                "mode": "ANY",
                "allowedFunctionNames": [choice.function["name"]],
            }
        }
    return options


def _output_tokens(usage: dict[str, Any]) -> int | None:
    """Billed output: answer tokens plus thinking tokens, or None when neither is reported.

    Thinking models report their reasoning in `thoughtsTokenCount`, separately from
    `candidatesTokenCount`, but bill it at the output rate. Counting only the candidates would
    under-cost every request to such a model, often by most of its price.
    """
    counts = [
        int(usage[field])
        for field in ("candidatesTokenCount", "thoughtsTokenCount")
        if usage.get(field) is not None
    ]
    return sum(counts) if counts else None


def _decode_chunk(data: str) -> dict[str, Any]:
    try:
        payload = json.loads(data)
    except ValueError as exc:
        raise ProviderFailure(
            OUTCOME_BAD_RESPONSE, "gemini sent a malformed stream chunk."
        ) from exc
    if not isinstance(payload, dict):
        raise ProviderFailure(OUTCOME_BAD_RESPONSE, "gemini sent a malformed stream chunk.")
    return payload


class GeminiProvider(Provider):
    name = "gemini"

    def _payload(self, body: ChatCompletionRequest) -> dict[str, Any]:
        settings = get_settings()
        system = "\n".join(
            str(message.content) for message in body.messages if message.role == "system"
        )
        generation: dict[str, Any] = {
            "maxOutputTokens": body.max_tokens or settings.lgw_default_max_output_tokens
        }
        if body.temperature is not None:
            generation["temperature"] = body.temperature
        if body.top_p is not None:
            generation["topP"] = body.top_p
        if body.stop is not None:
            generation["stopSequences"] = [body.stop] if isinstance(body.stop, str) else body.stop
        payload: dict[str, Any] = {
            "contents": _contents(body),
            "generationConfig": generation,
            **_tool_options(body),
        }
        if system:
            payload["systemInstruction"] = {"parts": [{"text": system}]}
        return payload

    def _headers(self) -> dict[str, str]:
        api_key = get_settings().gemini_api_key
        if not api_key:
            raise ProviderFailure(OUTCOME_CONNECT_ERROR, "GEMINI_API_KEY is not configured.")
        return {"x-goog-api-key": api_key, "Content-Type": "application/json"}

    def build_call(self, body: ChatCompletionRequest, provider_model: str) -> ProviderCall:
        return ProviderCall(
            url=f"{GEMINI_BASE_URL}/models/{provider_model}:generateContent",
            headers=self._headers(),
            payload=self._payload(body),
        )

    def build_stream_call(self, body: ChatCompletionRequest, provider_model: str) -> ProviderCall:
        return ProviderCall(
            url=f"{GEMINI_BASE_URL}/models/{provider_model}:streamGenerateContent?alt=sse",
            headers=self._headers(),
            payload=self._payload(body),
        )

    def parse_response(
        self, payload: dict[str, Any], request_id: str, model: str
    ) -> ProviderResult:
        candidates = payload.get("candidates") or []
        if not candidates:
            raise ValueError("response contained no candidates")
        usage = payload.get("usageMetadata") or {}
        prompt_tokens = int(usage.get("promptTokenCount", 0))
        completion_tokens = _output_tokens(usage) or 0
        # Implicit and explicit cache hits; already counted in promptTokenCount.
        cached_tokens = int(usage.get("cachedContentTokenCount") or 0)
        text = _text_of(candidates[0])
        tool_calls = _tool_calls(candidates[0])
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
                        "finish_reason": (
                            _finish(candidates[0]["finishReason"], bool(tool_calls), None)
                            if candidates[0].get("finishReason")
                            else None
                        ),
                    }
                ],
                "usage": Usage.of(prompt_tokens, completion_tokens, cached_tokens),
            }
        )
        return ProviderResult(
            response=response,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cached_prompt_tokens=cached_tokens,
        )

    async def translate_stream(self, lines: AsyncIterator[str]) -> AsyncIterator[StreamEvent]:
        """Map `streamGenerateContent` chunks onto canonical chunks.

        Gemini repeats `usageMetadata` on chunks with cumulative counts, so the last one seen
        is the authoritative usage. The opening role delta has no Gemini equivalent and is
        synthesised once, before any content.
        """
        role_sent = False
        calls = 0
        async for data in sse_data(lines):
            payload = _decode_chunk(data)
            error = payload.get("error")
            if isinstance(error, dict):
                raise ProviderFailure(
                    OUTCOME_HTTP_ERROR,
                    str(error.get("message") or "gemini failed mid-stream."),
                )
            usage = payload.get("usageMetadata") or {}
            candidates = payload.get("candidates") or []
            if candidates and not role_sent:
                # Only once there is an answer: a prompt Gemini blocks comes back as a chunk
                # with promptFeedback and no candidates, and an opening role sent for it would
                # commit the stream to a route that has nothing to say.
                role_sent = True
                yield StreamEvent(role="assistant")
            for candidate in candidates:
                text = _text_of(candidate)
                finish = candidate.get("finishReason")
                if text:
                    yield StreamEvent(content=text)
                # Gemini sends each function call whole, in a single chunk.
                tool_calls = _tool_calls(candidate)
                if tool_calls:
                    yield StreamEvent(
                        tool_calls=[
                            {"index": calls + offset, **call}
                            for offset, call in enumerate(tool_calls)
                        ]
                    )
                    calls += len(tool_calls)
                if finish:
                    yield StreamEvent(finish_reason=_finish(finish, calls > 0, "stop"))
            if usage:
                # Gemini omits the output counts on chunks that produced no output yet.
                # Reading an absent count as zero would report free output as provider-reported
                # usage; leaving it unset keeps the flagged estimate fallback.
                yield StreamEvent(
                    prompt_tokens=(
                        int(usage["promptTokenCount"]) if "promptTokenCount" in usage else None
                    ),
                    completion_tokens=_output_tokens(usage),
                    cached_prompt_tokens=(
                        int(usage["cachedContentTokenCount"])
                        if "cachedContentTokenCount" in usage
                        else None
                    ),
                )

    def rejects_credentials(self, status_code: int, payload: dict[str, Any] | None) -> bool:
        """Gemini reports an invalid or expired API key as 400 INVALID_ARGUMENT.

        The ErrorInfo detail names the reason; without this the gateway would treat its own
        bad key as a bad request, skip failover, and relay the message to the caller.
        """
        if super().rejects_credentials(status_code, payload):
            return True
        error = (payload or {}).get("error")
        if status_code != 400 or not isinstance(error, dict):
            return False
        details = error.get("details")
        reasons = {
            detail.get("reason")
            for detail in (details if isinstance(details, list) else [])
            if isinstance(detail, dict)
        }
        return bool(reasons & _CREDENTIAL_REASONS)

    def translate_error(self, status_code: int, payload: dict[str, Any] | None) -> str:
        error = (payload or {}).get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str):
            return str(error["message"])
        return f"The upstream provider returned status {status_code}."


PROVIDER = GeminiProvider()
