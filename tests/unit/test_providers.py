"""Adapter translation against recorded upstream wire shapes."""

import pytest

from app.providers.anthropic import PROVIDER as ANTHROPIC
from app.providers.gemini import PROVIDER as GEMINI
from app.providers.openai import PROVIDER as OPENAI
from app.schemas import ChatCompletionRequest

REQUEST = ChatCompletionRequest.model_validate(
    {
        "model": "claude-sonnet",
        "messages": [
            {"role": "system", "content": "You are terse."},
            {"role": "user", "content": "Hello"},
            {"role": "assistant", "content": "Hi"},
            {"role": "user", "content": "Again"},
        ],
        "temperature": 0.2,
        "top_p": 0.9,
        "stop": "END",
    }
)

ANTHROPIC_RESPONSE = {
    "id": "msg_01ABC",
    "type": "message",
    "role": "assistant",
    "model": "claude-3-5-haiku-latest",
    "content": [{"type": "text", "text": "Hello there."}],
    "stop_reason": "end_turn",
    "usage": {"input_tokens": 184, "output_tokens": 96},
}


def test_openai_caps_output_at_the_default_when_the_client_sends_none() -> None:
    """The budget hold assumes this cap; an uncapped call could outspend its reservation."""
    call = OPENAI.build_call(REQUEST, "gpt-4.1-mini")

    assert call.payload["max_completion_tokens"] == 1024
    assert "max_tokens" not in call.payload
    assert call.payload["stop"] == "END"


def test_openai_client_max_tokens_wins_and_survives_the_stream_call() -> None:
    body = REQUEST.model_copy(update={"max_tokens": 300})

    assert OPENAI.build_call(body, "gpt-4.1-mini").payload["max_completion_tokens"] == 300
    stream = OPENAI.build_stream_call(body, "gpt-4.1-mini").payload
    assert stream["max_completion_tokens"] == 300
    assert stream["stream"] is True


def test_anthropic_hoists_system_and_requires_max_tokens() -> None:
    call = ANTHROPIC.build_call(REQUEST, "claude-3-5-haiku-latest")

    assert call.url.endswith("/messages")
    assert call.headers["x-api-key"] == "sk-ant-test"
    assert call.headers["anthropic-version"] == "2023-06-01"
    assert call.payload["system"] == "You are terse."
    assert call.payload["messages"] == [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hi"},
        {"role": "user", "content": "Again"},
    ]
    assert call.payload["max_tokens"] == 1024
    assert call.payload["temperature"] == 0.2
    assert call.payload["top_p"] == 0.9
    assert call.payload["stop_sequences"] == ["END"]
    assert "stream" not in call.payload


def test_anthropic_leaves_out_empty_answers_that_it_would_refuse() -> None:
    request = ChatCompletionRequest.model_validate(
        {
            "model": "claude-sonnet",
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": ""},
                {"role": "user", "content": "Again"},
                {"role": "assistant", "content": "Sure"},
                {"role": "user", "content": "Go on"},
            ],
        }
    )

    call = ANTHROPIC.build_call(request, "claude-3-5-haiku-latest")

    assert call.payload["messages"] == [
        {
            "role": "user",
            "content": [{"type": "text", "text": "Hello"}, {"type": "text", "text": "Again"}],
        },
        {"role": "assistant", "content": "Sure"},
        {"role": "user", "content": "Go on"},
    ]


def test_anthropic_stream_call_sets_stream() -> None:
    call = ANTHROPIC.build_stream_call(REQUEST, "claude-3-5-haiku-latest")
    assert call.payload["stream"] is True


def test_anthropic_client_max_tokens_wins() -> None:
    body = REQUEST.model_copy(update={"max_tokens": 300})
    assert ANTHROPIC.build_call(body, "claude-3-5-haiku-latest").payload["max_tokens"] == 300


def test_anthropic_response_becomes_the_canonical_shape() -> None:
    result = ANTHROPIC.parse_response(ANTHROPIC_RESPONSE, "01J2ZK", "claude-sonnet")

    assert result.response.id == "chatcmpl-01J2ZK"
    assert result.response.model == "claude-sonnet"
    assert result.response.choices[0].message.role == "assistant"
    assert result.response.choices[0].message.content == "Hello there."
    assert result.response.choices[0].finish_reason == "stop"
    assert result.prompt_tokens == 184
    assert result.completion_tokens == 96
    assert result.response.usage.total_tokens == 280


@pytest.mark.parametrize(
    ("stop_reason", "expected"),
    [
        ("end_turn", "stop"),
        ("max_tokens", "length"),
        ("model_context_window_exceeded", "length"),
        ("stop_sequence", "stop"),
        ("refusal", "content_filter"),
        ("weird", None),
    ],
)
def test_anthropic_finish_reasons_map_to_openai_values(stop_reason: str, expected: str) -> None:
    payload = dict(ANTHROPIC_RESPONSE, stop_reason=stop_reason)
    result = ANTHROPIC.parse_response(payload, "01J2ZK", "claude-sonnet")
    assert result.response.choices[0].finish_reason == expected


def test_anthropic_empty_content_is_an_empty_answer() -> None:
    # Anthropic documents an empty end_turn reply as a real answer. It was billed, so it must be
    # costed rather than failed over to a second provider.
    result = ANTHROPIC.parse_response(
        dict(ANTHROPIC_RESPONSE, content=[]), "01J2ZK", "claude-sonnet"
    )
    assert result.response.choices[0].message.content == ""
    assert result.response.choices[0].finish_reason == "stop"
    assert result.completion_tokens == 96


@pytest.mark.parametrize("content", [None, "Hello", {"type": "text"}])
def test_anthropic_content_that_is_not_a_block_list_is_a_bad_response(content: object) -> None:
    with pytest.raises(TypeError):
        ANTHROPIC.parse_response(
            dict(ANTHROPIC_RESPONSE, content=content), "01J2ZK", "claude-sonnet"
        )


def test_anthropic_missing_content_is_a_bad_response() -> None:
    payload = {k: v for k, v in ANTHROPIC_RESPONSE.items() if k != "content"}
    with pytest.raises(KeyError):
        ANTHROPIC.parse_response(payload, "01J2ZK", "claude-sonnet")


def test_anthropic_error_message_is_extracted() -> None:
    payload = {"type": "error", "error": {"type": "invalid_request_error", "message": "bad model"}}
    assert ANTHROPIC.translate_error(400, payload) == "bad model"
    assert "503" in ANTHROPIC.translate_error(503, None)


GEMINI_RESPONSE = {
    "candidates": [
        {
            "content": {"parts": [{"text": "Hello "}, {"text": "there."}], "role": "model"},
            "finishReason": "STOP",
            "index": 0,
        }
    ],
    "usageMetadata": {
        "promptTokenCount": 184,
        "candidatesTokenCount": 96,
        "totalTokenCount": 280,
    },
}


def test_gemini_hoists_system_and_renames_the_assistant_role() -> None:
    call = GEMINI.build_call(REQUEST, "gemini-2.0-flash")

    assert call.url.endswith("/models/gemini-2.0-flash:generateContent")
    assert call.headers["x-goog-api-key"] == "gemini-test"
    assert call.payload["systemInstruction"] == {"parts": [{"text": "You are terse."}]}
    assert call.payload["contents"] == [
        {"role": "user", "parts": [{"text": "Hello"}]},
        {"role": "model", "parts": [{"text": "Hi"}]},
        {"role": "user", "parts": [{"text": "Again"}]},
    ]
    assert call.payload["generationConfig"] == {
        "maxOutputTokens": 1024,
        "temperature": 0.2,
        "topP": 0.9,
        "stopSequences": ["END"],
    }


def test_gemini_leaves_out_empty_answers_that_it_would_refuse() -> None:
    request = ChatCompletionRequest.model_validate(
        {
            "model": "gemini-flash",
            "messages": [
                {"role": "user", "content": "Hello"},
                {"role": "assistant", "content": ""},
                {"role": "user", "content": "Again"},
            ],
        }
    )

    call = GEMINI.build_call(request, "gemini-2.5-flash")

    assert call.payload["contents"] == [
        {"role": "user", "parts": [{"text": "Hello"}, {"text": "Again"}]},
    ]


def test_gemini_stream_call_uses_the_sse_endpoint() -> None:
    call = GEMINI.build_stream_call(REQUEST, "gemini-2.0-flash")
    assert call.url.endswith("/models/gemini-2.0-flash:streamGenerateContent?alt=sse")


def test_gemini_response_becomes_the_canonical_shape() -> None:
    result = GEMINI.parse_response(GEMINI_RESPONSE, "01J2ZK", "gemini-flash")

    assert result.response.id == "chatcmpl-01J2ZK"
    assert result.response.choices[0].message.content == "Hello there."
    assert result.response.choices[0].finish_reason == "stop"
    assert result.prompt_tokens == 184
    assert result.completion_tokens == 96


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("STOP", "stop"),
        ("MAX_TOKENS", "length"),
        ("SAFETY", "content_filter"),
        ("BLOCKLIST", "content_filter"),
        ("SPII", "content_filter"),
        ("OTHER", None),
    ],
)
def test_gemini_finish_reasons_map_to_openai_values(reason: str, expected: str) -> None:
    payload = {
        "candidates": [dict(GEMINI_RESPONSE["candidates"][0], finishReason=reason)],
        "usageMetadata": GEMINI_RESPONSE["usageMetadata"],
    }
    assert (
        GEMINI.parse_response(payload, "01J2ZK", "g").response.choices[0].finish_reason == expected
    )


def test_gemini_thoughts_count_as_output_and_never_reach_the_answer() -> None:
    candidate = {
        "content": {
            "parts": [{"text": "Reasoning...", "thought": True}, {"text": "Hello there."}],
            "role": "model",
        },
        "finishReason": "STOP",
    }
    payload = {
        "candidates": [candidate],
        "usageMetadata": {
            "promptTokenCount": 184,
            "candidatesTokenCount": 96,
            "thoughtsTokenCount": 400,
        },
    }

    result = GEMINI.parse_response(payload, "01J2ZK", "gemini-pro")

    assert result.response.choices[0].message.content == "Hello there."
    assert result.completion_tokens == 496
    assert result.response.usage.total_tokens == 680


def test_gemini_without_candidates_is_a_bad_response() -> None:
    with pytest.raises(ValueError):
        GEMINI.parse_response({"candidates": []}, "01J2ZK", "gemini-flash")


@pytest.mark.parametrize(
    ("status_code", "payload", "expected"),
    [
        (
            400,
            {"error": {"status": "INVALID_ARGUMENT", "details": [{"reason": "API_KEY_INVALID"}]}},
            True,
        ),
        (400, {"error": {"details": [{"reason": "API_KEY_EXPIRED"}]}}, True),
        (403, {"error": {"status": "PERMISSION_DENIED"}}, True),
        (400, {"error": {"status": "INVALID_ARGUMENT", "message": "bad request"}}, False),
        (400, {"error": {"details": "not-a-list"}}, False),
        (400, None, False),
        (500, {"error": {"details": [{"reason": "API_KEY_INVALID"}]}}, False),
    ],
)
def test_gemini_recognises_its_own_bad_key_errors(
    status_code: int, payload: dict | None, expected: bool
) -> None:
    assert GEMINI.rejects_credentials(status_code, payload) is expected


def test_anthropic_credential_errors_are_status_based() -> None:
    assert ANTHROPIC.rejects_credentials(401, None) is True
    assert ANTHROPIC.rejects_credentials(400, {"error": {"type": "invalid_request_error"}}) is False


def test_gemini_error_message_is_extracted() -> None:
    payload = {"error": {"code": 400, "message": "bad request", "status": "INVALID_ARGUMENT"}}
    assert GEMINI.translate_error(400, payload) == "bad request"
    assert "503" in GEMINI.translate_error(503, None)
