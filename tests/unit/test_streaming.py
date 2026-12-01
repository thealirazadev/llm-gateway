"""Chunk framing, the streaming placeholder restoration buffer, and stream text accounting."""

import json

import pytest

from app.schemas import (
    ChatCompletionChunk,
    ChatCompletionRequest,
    ChunkChoice,
    ChunkDelta,
    Usage,
    chunk_json,
)
from app.services.cost import estimate_tokens
from app.services.streaming import (
    MAX_PLACEHOLDER_CHARS,
    RestorationBuffer,
    _resolve_usage,
    _StreamState,
)

MAP = {"<pii_email_1>": "jane@example.com", "<pii_email_10>": "bob@example.com"}


def test_chunk_framing_matches_the_documented_shape() -> None:
    chunk = ChatCompletionChunk(
        id="chatcmpl-01J2",
        created=1753600000,
        model="gpt-4.1-mini",
        choices=[ChunkChoice(index=0, delta=ChunkDelta(role="assistant"))],
    )
    payload = json.loads(chunk_json(chunk))

    assert payload["object"] == "chat.completion.chunk"
    assert payload["choices"][0]["delta"] == {"role": "assistant"}
    assert payload["choices"][0]["finish_reason"] is None
    assert "usage" not in payload


def test_finish_chunk_carries_an_empty_delta() -> None:
    chunk = ChatCompletionChunk(
        id="chatcmpl-01J2",
        created=1,
        model="m",
        choices=[ChunkChoice(delta=ChunkDelta(), finish_reason="stop")],
    )
    payload = json.loads(chunk_json(chunk))
    assert payload["choices"][0] == {"index": 0, "delta": {}, "finish_reason": "stop"}


def test_usage_chunk_has_no_choices() -> None:
    chunk = ChatCompletionChunk(
        id="chatcmpl-01J2",
        created=1,
        model="m",
        usage=Usage(prompt_tokens=184, completion_tokens=96, total_tokens=280),
    )
    payload = json.loads(chunk_json(chunk))
    assert payload["choices"] == []
    assert payload["usage"] == {
        "prompt_tokens": 184,
        "completion_tokens": 96,
        "total_tokens": 280,
    }


def test_zero_redaction_requests_bypass_the_buffer() -> None:
    buffer = RestorationBuffer({})
    pieces = ["a <pii_", "email_1> b"]
    assert [buffer.push(piece) for piece in pieces] == pieces
    assert buffer.flush() == ""


def test_a_whole_placeholder_in_one_chunk_is_restored() -> None:
    buffer = RestorationBuffer(MAP)
    assert buffer.push("Mail <pii_email_1> now.") == "Mail jane@example.com now."


@pytest.mark.parametrize("split", range(1, len("Mail <pii_email_1> now.")))
def test_a_placeholder_split_at_any_offset_is_restored(split: int) -> None:
    text = "Mail <pii_email_1> now."
    buffer = RestorationBuffer(MAP)
    out = buffer.push(text[:split]) + buffer.push(text[split:]) + buffer.flush()
    assert out == "Mail jane@example.com now."


def test_a_placeholder_split_across_three_chunks_is_restored() -> None:
    buffer = RestorationBuffer(MAP)
    out = buffer.push("<pii_") + buffer.push("email") + buffer.push("_1> ok") + buffer.flush()
    assert out == "jane@example.com ok"


def test_the_longer_placeholder_wins_when_one_is_a_prefix_of_another() -> None:
    buffer = RestorationBuffer(MAP)
    out = buffer.push("<pii_email_1") + buffer.push("0> hi") + buffer.flush()
    assert out == "bob@example.com hi"


def test_placeholders_absent_from_the_map_pass_through_untouched() -> None:
    buffer = RestorationBuffer(MAP)
    out = buffer.push("see <pii_card_9> and <pii_") + buffer.push("phone_2>") + buffer.flush()
    assert out == "see <pii_card_9> and <pii_phone_2>"


def test_a_stream_ending_on_a_partial_placeholder_flushes_it_verbatim() -> None:
    buffer = RestorationBuffer(MAP)
    assert buffer.push("half <pii_ema") == "half "
    assert buffer.flush() == "<pii_ema"
    assert buffer.flush() == ""


def test_text_that_cannot_begin_a_placeholder_is_released_immediately() -> None:
    buffer = RestorationBuffer(MAP)
    long_tail = "x" * 200
    assert buffer.push(long_tail) == long_tail


def test_the_hold_is_capped_by_the_bound_not_by_the_longest_placeholder() -> None:
    """A pathological map must not let the relay hold back unbounded generated text."""
    oversized = "<pii_email_" + "9" * 100 + ">"
    buffer = RestorationBuffer({oversized: "jane@example.com"})
    partial = oversized[:-1]

    released = buffer.push(partial)

    assert len(partial) - len(released) <= MAX_PLACEHOLDER_CHARS
    assert released + buffer.flush() == partial


def test_stream_state_joins_every_delta_in_order() -> None:
    state = _StreamState()
    assert state.text == ""
    for piece in ("The ", "ticket ", "", "is ", "closed."):
        state.parts.append(piece)
    assert state.text == "The ticket is closed."


def test_an_unreported_completion_is_estimated_from_the_whole_stream() -> None:
    body = ChatCompletionRequest(model="m", messages=[{"role": "user", "content": "hi"}])
    state = _StreamState(prompt_tokens=7)
    deltas = [f"word{i} " for i in range(5000)]
    state.parts.extend(deltas)

    prompt_tokens, completion_tokens, estimated = _resolve_usage(state, body)

    assert (prompt_tokens, estimated) == (7, True)
    assert completion_tokens == estimate_tokens("".join(deltas))
