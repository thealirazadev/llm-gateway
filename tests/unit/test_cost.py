import math
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.db import session_scope
from app.models import Price
from app.services.cost import (
    MESSAGE_OVERHEAD_TOKENS,
    REPLY_PRIMING_TOKENS,
    compute_cost,
    estimate_prompt_tokens,
    estimate_tokens,
    resolve_price,
)

BASE = datetime(2026, 7, 1, 0, 0, 0)


def _price(input_usd: str, output_usd: str, effective_at: datetime) -> Price:
    return Price(
        provider="openai",
        provider_model="gpt-4.1-mini",
        input_usd_per_mtok=Decimal(input_usd),
        output_usd_per_mtok=Decimal(output_usd),
        effective_at=effective_at,
        created_at=BASE,
    )


def test_resolve_price_picks_the_newest_row_at_or_before_the_moment(db) -> None:
    with session_scope() as session:
        session.add(_price("0.15", "0.60", BASE))
        session.add(_price("0.40", "1.60", BASE + timedelta(days=10)))

    with session_scope() as session:
        assert resolve_price(session, "openai", "gpt-4.1-mini", BASE - timedelta(seconds=1)) is None
        on_boundary = resolve_price(session, "openai", "gpt-4.1-mini", BASE)
        between = resolve_price(session, "openai", "gpt-4.1-mini", BASE + timedelta(days=5))
        after = resolve_price(session, "openai", "gpt-4.1-mini", BASE + timedelta(days=20))

    assert Decimal(on_boundary.input_usd_per_mtok) == Decimal("0.15")
    assert Decimal(between.input_usd_per_mtok) == Decimal("0.15")
    assert Decimal(after.input_usd_per_mtok) == Decimal("0.40")


def test_resolve_price_is_scoped_to_provider_and_model(db) -> None:
    with session_scope() as session:
        session.add(_price("0.15", "0.60", BASE))

    with session_scope() as session:
        assert resolve_price(session, "anthropic", "gpt-4.1-mini", BASE) is None
        assert resolve_price(session, "openai", "other-model", BASE) is None


def test_compute_cost_uses_per_million_token_prices() -> None:
    price = _price("0.40", "1.60", BASE)
    assert compute_cost(price, 184, 96) == Decimal("0.000227")
    assert compute_cost(price, 1_000_000, 1_000_000) == Decimal("2.000000")
    assert compute_cost(price, 0, 0) == Decimal("0.000000")


def test_cached_prompt_tokens_cost_the_cached_rate_when_one_is_set() -> None:
    price = _price("2.00", "8.00", BASE)
    assert compute_cost(price, 1_000_000, 0, cached_prompt_tokens=750_000) == Decimal("2.000000")

    price.cached_input_usd_per_mtok = Decimal("0.50")
    assert compute_cost(price, 1_000_000, 0, cached_prompt_tokens=750_000) == Decimal("0.875000")
    # A provider that reports more cached tokens than prompt tokens is capped at the prompt.
    assert compute_cost(price, 100, 0, cached_prompt_tokens=500) == Decimal("0.000050")


def test_cache_writes_cost_the_write_rate_when_one_is_set() -> None:
    price = _price("2.00", "8.00", BASE)
    assert compute_cost(price, 1_000_000, 0, cache_write_prompt_tokens=500_000) == Decimal(
        "2.000000"
    )

    price.cached_input_usd_per_mtok = Decimal("0.50")
    price.cache_write_usd_per_mtok = Decimal("2.50")
    # 250k uncached at 2.00, 250k read at 0.50, 500k written at 2.50.
    assert compute_cost(
        price, 1_000_000, 0, cached_prompt_tokens=250_000, cache_write_prompt_tokens=500_000
    ) == Decimal("1.875000")
    # Reads and writes together never count more than the prompt; reads are taken first.
    assert compute_cost(
        price, 100, 0, cached_prompt_tokens=60, cache_write_prompt_tokens=80
    ) == Decimal("0.000130")


def test_estimate_tokens_is_zero_for_empty_text() -> None:
    assert estimate_tokens("") == 0
    assert estimate_prompt_tokens([]) == REPLY_PRIMING_TOKENS


def test_estimate_tokens_counts_plain_english_at_or_above_a_flat_ratio() -> None:
    text = "The quick brown fox jumps over the lazy dog."
    assert estimate_tokens(text) >= math.ceil(len(text) / 4)
    assert estimate_tokens("hello") == 2
    assert estimate_tokens("a" * 400) == 134


def test_estimate_tokens_does_not_undercount_code_and_symbols() -> None:
    """Punctuation, digits, and indentation are mostly one token each, not a quarter of one."""
    code = "def add(a, b):\n    return a + b\n"
    assert estimate_tokens(code) >= 2 * math.ceil(len(code) / 4)
    # Several tokenizers (Gemini's among them) split numbers into single digits.
    assert estimate_tokens("4111111111111111") == 16


@pytest.mark.parametrize(
    "text",
    [
        "こんにちは世界、今日はいい天気ですね。",  # Japanese
        "数据库连接超时，请稍后重试。",  # Chinese
        "नमस्ते, आप कैसे हैं?",  # Hindi
        "გამარჯობა, როგორ ხარ?",  # Georgian
        "Привет, как дела?",  # Russian
        "🙂🚀✨",  # emoji outside the BMP
    ],
)
def test_estimate_tokens_never_undercounts_non_latin_scripts(text: str) -> None:
    """Every non-ASCII byte may become its own token, so the estimate covers that worst case.

    A flat chars/4 ratio held 2 tokens for a Japanese sentence that costs well over 10.
    """
    non_ascii_bytes = sum(len(char.encode("utf-8")) for char in text if not char.isascii())
    assert estimate_tokens(text) >= non_ascii_bytes
    assert estimate_tokens(text) >= len(text)


@pytest.mark.parametrize(
    "text",
    ["a b c d", "1234567890", "!!!!", "   \n\n\t ", "x" * 999, "naïve café", "数据" * 50],
)
def test_estimate_tokens_never_exceeds_the_utf8_byte_length(text: str) -> None:
    """No supported tokenizer spends more than one token per byte, so bytes are the ceiling."""
    assert 0 < estimate_tokens(text) <= len(text.encode("utf-8"))


def test_estimate_prompt_tokens_adds_chat_framing_per_message() -> None:
    contents = ["You are terse.", "Hi"]
    expected = REPLY_PRIMING_TOKENS + sum(
        MESSAGE_OVERHEAD_TOKENS + estimate_tokens(content) for content in contents
    )
    assert estimate_prompt_tokens(contents) == expected
    assert estimate_prompt_tokens(["", ""]) == REPLY_PRIMING_TOKENS + 2 * MESSAGE_OVERHEAD_TOKENS
