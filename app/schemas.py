"""Canonical wire shapes. The OpenAI chat format is both the client contract and the
internal representation; providers translate to and from these models."""

import json
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_serializer,
    model_validator,
)

from app.errors import invalid_request, unsupported_parameter

Role = Literal["system", "user", "assistant", "tool"]


class FunctionCall(BaseModel):
    name: str
    # A JSON object serialized as a string, exactly as OpenAI sends and expects it.
    arguments: str


class ToolCall(BaseModel):
    id: str
    type: Literal["function"] = "function"
    function: FunctionCall
    # Provider state a client must echo back unchanged, in Google's OpenAI-compatible shape:
    # {"google": {"thought_signature": "..."}}. Gemini 3 rejects a tool-calling history
    # that drops the signature of a call it made.
    extra_content: dict[str, Any] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_extra_content(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if data.get("extra_content") is None:
            data.pop("extra_content", None)
        return data


class CacheControl(BaseModel):
    """Anthropic's prompt-cache breakpoint, accepted on a message or a tool and sent only there.

    It marks the end of a prompt prefix Anthropic should cache. OpenAI and Gemini cache on their
    own and never receive it.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["ephemeral"]
    ttl: Literal["5m", "1h"] | None = None


class FunctionDefinition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")
    description: str | None = None
    parameters: dict[str, Any] | None = None


class Tool(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["function"]
    function: FunctionDefinition
    cache_control: CacheControl | None = None


class NamedToolChoice(BaseModel):
    type: Literal["function"]
    function: dict[Literal["name"], str]


ToolChoice = Literal["none", "auto", "required"] | NamedToolChoice


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Role
    # Typed loosely so image content parts can be rejected as an unsupported parameter
    # rather than as a schema violation.
    content: Any = None
    name: str | None = None
    tool_calls: list[ToolCall] | None = None
    tool_call_id: str | None = None
    cache_control: CacheControl | None = None

    @field_validator("role", mode="before")
    @classmethod
    def _developer_is_system(cls, role: Any) -> Any:
        # OpenAI's newer name for system instructions. Every provider here has a system slot,
        # and OpenAI itself treats a system message as a developer one on models that use it.
        return "system" if role == "developer" else role


class StreamOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_usage: bool = False


class ChatCompletionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model: str
    messages: list[ChatMessage] = Field(min_length=1)
    stream: bool = False
    stream_options: StreamOptions | None = None
    temperature: float | None = Field(default=None, ge=0, le=2)
    top_p: float | None = Field(default=None, ge=0, le=1)
    max_tokens: int | None = Field(default=None, gt=0)
    # OpenAI's current name for the same cap, which its SDKs send for newer models. It is folded
    # into max_tokens, so the budget hold, the cache key and every provider read one field.
    max_completion_tokens: int | None = Field(default=None, gt=0)
    stop: str | list[str] | None = None
    tools: list[Tool] | None = None
    tool_choice: ToolChoice | None = None
    parallel_tool_calls: bool | None = None
    # Declared so it can be rejected with the documented code instead of extra_forbidden.
    n: int | None = None

    @model_validator(mode="after")
    def _fold_output_cap(self) -> "ChatCompletionRequest":
        if self.max_tokens is None:
            self.max_tokens = self.max_completion_tokens
        return self

    @property
    def uses_tools(self) -> bool:
        return bool(self.tools) or any(
            message.role == "tool" or message.tool_calls for message in self.messages
        )


class PromptTokensDetails(BaseModel):
    cached_tokens: int = 0
    # Prompt tokens written to the provider's cache, where it reports them (Anthropic). Not an
    # OpenAI field; the name is the one other OpenAI-compatible gateways use. Omitted when 0.
    cache_write_tokens: int | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_writes(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if not data.get("cache_write_tokens"):
            data.pop("cache_write_tokens", None)
        return data


class Usage(BaseModel):
    prompt_tokens: int = 0
    completion_tokens: int = 0
    total_tokens: int = 0
    # Present only when the provider reported cache hits or writes; both are part of
    # prompt_tokens, as cached_tokens is in OpenAI's.
    prompt_tokens_details: PromptTokensDetails | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_details(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if data.get("prompt_tokens_details") is None:
            data.pop("prompt_tokens_details", None)
        return data

    @classmethod
    def of(
        cls,
        prompt_tokens: int,
        completion_tokens: int,
        cached_tokens: int = 0,
        cache_write_tokens: int = 0,
    ) -> "Usage":
        return cls(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
            prompt_tokens_details=(
                PromptTokensDetails(
                    cached_tokens=cached_tokens, cache_write_tokens=cache_write_tokens or None
                )
                if cached_tokens or cache_write_tokens
                else None
            ),
        )


class ResponseMessage(BaseModel):
    role: str
    content: str | None = None
    tool_calls: list[ToolCall] | None = None

    @model_serializer(mode="wrap")
    def _omit_absent_tool_calls(self, handler: Any) -> dict[str, Any]:
        data: dict[str, Any] = handler(self)
        if data.get("tool_calls") is None:
            data.pop("tool_calls", None)
        return data


class Choice(BaseModel):
    index: int = 0
    message: ResponseMessage
    finish_reason: str | None = None


class ChatCompletionResponse(BaseModel):
    id: str
    object: Literal["chat.completion"] = "chat.completion"
    created: int
    model: str
    choices: list[Choice]
    usage: Usage


class ChunkDelta(BaseModel):
    role: str | None = None
    content: str | None = None
    # OpenAI's partial tool call shape: {"index", "id"?, "type"?, "function": {...}}.
    tool_calls: list[dict[str, Any]] | None = None


class ChunkChoice(BaseModel):
    index: int = 0
    delta: ChunkDelta
    finish_reason: str | None = None


class ChatCompletionChunk(BaseModel):
    id: str
    object: Literal["chat.completion.chunk"] = "chat.completion.chunk"
    created: int
    model: str
    choices: list[ChunkChoice] = Field(default_factory=list)
    usage: Usage | None = None


def chunk_json(chunk: ChatCompletionChunk) -> str:
    """Serialize a chunk the way OpenAI frames it.

    Absent delta fields are omitted while `finish_reason` stays present as null, and `usage`
    appears only on the final usage chunk. SDK stream parsers depend on exactly this shape,
    so the payload is built field by field instead of by a blanket model_dump.
    """
    payload: dict[str, Any] = {
        "id": chunk.id,
        "object": chunk.object,
        "created": chunk.created,
        "model": chunk.model,
        "choices": [
            {
                "index": choice.index,
                "delta": choice.delta.model_dump(exclude_none=True),
                "finish_reason": choice.finish_reason,
            }
            for choice in chunk.choices
        ],
    }
    if chunk.usage is not None:
        payload["usage"] = chunk.usage.model_dump()
    return json.dumps(payload, separators=(",", ":"))


def validate_supported(body: ChatCompletionRequest) -> None:
    """Reject the documented non-goals (n > 1, non-text content parts) and malformed tool use.

    Tool arguments are checked here, once, because two of the three providers take them as a
    parsed object: a call that only one route could translate would fail over unpredictably.
    """
    if body.n is not None and body.n != 1:
        raise unsupported_parameter("Unsupported parameter: 'n' must be 1.")
    if body.max_completion_tokens not in (None, body.max_tokens):
        raise invalid_request("'max_tokens' and 'max_completion_tokens' differ; send one of them.")
    if isinstance(body.tool_choice, NamedToolChoice):
        names = {tool.function.name for tool in body.tools or []}
        if body.tool_choice.function.get("name") not in names:
            raise invalid_request("'tool_choice' names a function that is not in 'tools'.")
    for index, message in enumerate(body.messages):
        field = f"messages.{index}"
        if message.tool_calls and message.role != "assistant":
            raise invalid_request(f"'{field}.tool_calls' is only valid on assistant messages.")
        if (message.role == "tool") != (message.tool_call_id is not None):
            raise invalid_request(
                f"'{field}.tool_call_id' is required on, and only on, tool messages."
            )
        content_optional = message.role == "assistant" and bool(message.tool_calls)
        if not isinstance(message.content, str) and not (
            content_optional and message.content is None
        ):
            raise unsupported_parameter(
                f"Unsupported parameter: '{field}.content' must be a string."
            )
        for call in message.tool_calls or []:
            try:
                arguments = json.loads(call.function.arguments or "{}")
            except ValueError:
                arguments = None
            if not isinstance(arguments, dict):
                raise invalid_request(
                    f"'{field}.tool_calls' arguments for '{call.id}' must be a JSON object."
                )


def prompt_parts(body: ChatCompletionRequest) -> list[str]:
    """Every piece of text the provider is billed for reading: messages, calls, and tools."""
    parts = [message.content for message in body.messages if message.content]
    for message in body.messages:
        for call in message.tool_calls or []:
            parts.append(f"{call.function.name}({call.function.arguments})")
    for tool in body.tools or []:
        parts.append(tool.function.model_dump_json(exclude_none=True))
    return parts


def prompt_text(body: ChatCompletionRequest) -> str:
    return "\n".join(prompt_parts(body))
