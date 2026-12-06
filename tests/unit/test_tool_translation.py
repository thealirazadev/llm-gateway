"""Tool calls translated to and from each provider's wire format."""

import json

from app.providers.anthropic import PROVIDER as ANTHROPIC
from app.providers.gemini import PROVIDER as GEMINI
from app.schemas import ChatCompletionRequest

CALL = {
    "id": "call_1",
    "type": "function",
    "function": {"name": "get_weather", "arguments": '{"city": "Lahore"}'},
}
REQUEST = ChatCompletionRequest.model_validate(
    {
        "model": "m",
        "messages": [
            {"role": "system", "content": "Be brief."},
            {"role": "user", "content": "Weather in Lahore and Karachi?"},
            {
                "role": "assistant",
                "content": "Checking.",
                "tool_calls": [
                    CALL,
                    dict(CALL, id="call_2", function={"name": "get_weather", "arguments": "{}"}),
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "content": "31C"},
            {"role": "tool", "tool_call_id": "call_2", "content": "29C"},
        ],
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "get_weather",
                    "description": "Current weather.",
                    "parameters": {"type": "object", "properties": {"city": {"type": "string"}}},
                },
            }
        ],
        "tool_choice": "required",
        "parallel_tool_calls": False,
    }
)


async def lines(*events: dict):
    for event in events:
        yield f"data: {json.dumps(event)}"


async def collect(provider, *events: dict) -> list:
    return [event async for event in provider.translate_stream(lines(*events))]


def test_anthropic_request_carries_tools_and_merges_parallel_results() -> None:
    payload = ANTHROPIC.build_call(REQUEST, "claude").payload

    assert payload["tools"] == [
        {
            "name": "get_weather",
            "description": "Current weather.",
            "input_schema": {"type": "object", "properties": {"city": {"type": "string"}}},
        }
    ]
    assert payload["tool_choice"] == {"type": "any", "disable_parallel_tool_use": True}
    assert payload["messages"][1] == {
        "role": "assistant",
        "content": [
            {"type": "text", "text": "Checking."},
            {
                "type": "tool_use",
                "id": "call_1",
                "name": "get_weather",
                "input": {"city": "Lahore"},
            },
            {"type": "tool_use", "id": "call_2", "name": "get_weather", "input": {}},
        ],
    }
    assert payload["messages"][2] == {
        "role": "user",
        "content": [
            {"type": "tool_result", "tool_use_id": "call_1", "content": "31C"},
            {"type": "tool_result", "tool_use_id": "call_2", "content": "29C"},
        ],
    }
    assert len(payload["messages"]) == 3


def test_anthropic_named_tool_choice() -> None:
    body = ChatCompletionRequest.model_validate(
        REQUEST.model_dump()
        | {
            "tool_choice": {"type": "function", "function": {"name": "get_weather"}},
            "parallel_tool_calls": None,
        }
    )

    assert ANTHROPIC.build_call(body, "claude").payload["tool_choice"] == {
        "type": "tool",
        "name": "get_weather",
    }


def test_anthropic_tool_use_response_becomes_tool_calls() -> None:
    result = ANTHROPIC.parse_response(
        {
            "content": [
                {"type": "tool_use", "id": "toolu_1", "name": "get_weather", "input": {"city": "X"}}
            ],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 10, "output_tokens": 5},
        },
        "req",
        "m",
    )

    choice = result.response.choices[0]
    assert choice.finish_reason == "tool_calls"
    assert choice.message.content is None
    assert choice.message.tool_calls[0].id == "toolu_1"
    assert json.loads(choice.message.tool_calls[0].function.arguments) == {"city": "X"}


async def test_anthropic_streamed_tool_use_becomes_indexed_deltas() -> None:
    events = await collect(
        ANTHROPIC,
        {"type": "message_start", "message": {"usage": {"input_tokens": 10}}},
        {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
        {"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "Hi"}},
        {
            "type": "content_block_start",
            "index": 1,
            "content_block": {"type": "tool_use", "id": "toolu_1", "name": "get_weather"},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '{"city": '},
        },
        {
            "type": "content_block_delta",
            "index": 1,
            "delta": {"type": "input_json_delta", "partial_json": '"X"}'},
        },
        {
            "type": "message_delta",
            "delta": {"stop_reason": "tool_use"},
            "usage": {"output_tokens": 7},
        },
    )

    calls = [call for event in events for call in event.tool_calls or []]
    assert calls[0] == {
        "index": 0,
        "id": "toolu_1",
        "type": "function",
        "function": {"name": "get_weather", "arguments": ""},
    }
    assert {call["index"] for call in calls} == {0}
    assert "".join(call["function"]["arguments"] for call in calls) == '{"city": "X"}'
    assert events[-1].finish_reason == "tool_calls"


def test_gemini_request_carries_declarations_calls_and_named_responses() -> None:
    payload = GEMINI.build_call(REQUEST, "gemini").payload

    assert payload["tools"] == [
        {
            "functionDeclarations": [
                {
                    "name": "get_weather",
                    "description": "Current weather.",
                    "parametersJsonSchema": {
                        "type": "object",
                        "properties": {"city": {"type": "string"}},
                    },
                }
            ]
        }
    ]
    assert payload["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}
    assert payload["contents"][1] == {
        "role": "model",
        "parts": [
            {"text": "Checking."},
            {"functionCall": {"name": "get_weather", "args": {"city": "Lahore"}}},
            {"functionCall": {"name": "get_weather", "args": {}}},
        ],
    }
    assert payload["contents"][2] == {
        "role": "user",
        "parts": [
            {"functionResponse": {"name": "get_weather", "response": {"content": "31C"}}},
            {"functionResponse": {"name": "get_weather", "response": {"content": "29C"}}},
        ],
    }


def test_gemini_function_call_response_becomes_tool_calls() -> None:
    result = GEMINI.parse_response(
        {
            "candidates": [
                {
                    "content": {"parts": [{"functionCall": {"name": "f", "args": {"a": 1}}}]},
                    "finishReason": "STOP",
                }
            ],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 3},
        },
        "req",
        "m",
    )

    choice = result.response.choices[0]
    assert choice.finish_reason == "tool_calls"
    assert choice.message.content is None
    assert choice.message.tool_calls[0].id.startswith("call_")
    assert json.loads(choice.message.tool_calls[0].function.arguments) == {"a": 1}


async def test_gemini_streamed_function_calls_are_indexed_across_chunks() -> None:
    def chunk(name: str, finish: str | None = None) -> dict:
        candidate = {"content": {"parts": [{"functionCall": {"name": name, "args": {}}}]}}
        return {"candidates": [candidate | ({"finishReason": finish} if finish else {})]}

    events = await collect(GEMINI, chunk("a"), chunk("b", "STOP"))

    calls = [call for event in events for call in event.tool_calls or []]
    assert [(call["index"], call["function"]["name"]) for call in calls] == [(0, "a"), (1, "b")]
    assert events[-1].finish_reason == "tool_calls"
