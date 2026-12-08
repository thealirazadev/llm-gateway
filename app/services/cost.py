"""Cost from the versioned price table.

Prices are append-only: the row for a request is the newest one whose `effective_at` is at
or before the request time, so a later price change never re-costs history.
"""

import math
import re
from collections.abc import Iterable
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models import Price, utcnow

MILLION = Decimal("1000000")
# Every stored amount of money has 6 decimal places.
MICRO_USD = Decimal("0.000001")


def resolve_price(
    session: Session,
    provider: str,
    provider_model: str,
    at: datetime | None = None,
) -> Price | None:
    moment = at or utcnow()
    return session.scalar(
        select(Price)
        .where(
            Price.provider == provider,
            Price.provider_model == provider_model,
            Price.effective_at <= moment,
        )
        .order_by(Price.effective_at.desc(), Price.id.desc())
        .limit(1)
    )


def compute_cost(
    price: Price,
    prompt_tokens: int,
    completion_tokens: int,
    cached_prompt_tokens: int = 0,
    cache_write_prompt_tokens: int = 0,
) -> Decimal:
    """Cache reads and writes are both part of prompt_tokens, the way the gateway reports them.

    A price without a cached or write rate charges those tokens at the input rate. A provider
    that reports more cached tokens than prompt tokens is capped at the prompt, reads first.
    """
    cached = min(cached_prompt_tokens, prompt_tokens)
    written = min(cache_write_prompt_tokens, prompt_tokens - cached)
    cached_rate = price.cached_input_usd_per_mtok
    if cached_rate is None:
        cached_rate = price.input_usd_per_mtok
    write_rate = price.cache_write_usd_per_mtok
    if write_rate is None:
        write_rate = price.input_usd_per_mtok
    total = (
        Decimal(prompt_tokens - cached - written) * Decimal(price.input_usd_per_mtok)
        + Decimal(cached) * Decimal(cached_rate)
        + Decimal(written) * Decimal(write_rate)
        + Decimal(completion_tokens) * Decimal(price.output_usd_per_mtok)
    ) / MILLION
    return total.quantize(MICRO_USD, rounding=ROUND_HALF_UP)


# Chat formats wrap every message in role and delimiter tokens (OpenAI documents 3 per
# message plus 3 to prime the reply); a little headroom covers the other providers.
MESSAGE_OVERHEAD_TOKENS = 4
REPLY_PRIMING_TOKENS = 3

# ASCII is split the way BPE pre-tokenizers split it. Anything else is one non-ASCII character.
_PIECES = re.compile(r"[A-Za-z]+|[0-9]|\s+|[\x21-\x7e]|[^\x00-\x7f]")


def _piece_tokens(piece: str) -> int:
    first = piece[0]
    if not first.isascii():
        # Byte-level BPE (OpenAI, Anthropic) and SentencePiece with byte fallback (Gemini)
        # never spend more than one token on a byte, so the UTF-8 length is a hard ceiling.
        # CJK, Indic, and other scripts can cost well over one token per character.
        return len(piece.encode("utf-8"))
    if first.isalpha():
        # Common words are one token, but identifiers, rare words, and random strings
        # (hashes, base64) split into short fragments.
        return math.ceil(len(piece) / 3)
    if first.isspace():
        # A single space merges into the next word; newlines and indentation do not.
        if piece == " ":
            return 0
        newlines = piece.count("\n")
        return newlines + math.ceil((len(piece) - newlines) / 4)
    # A digit (several tokenizers split numbers digit by digit) or a punctuation mark.
    return 1


def estimate_tokens(text: str) -> int:
    """Conservative token count, used only where the provider has not reported one.

    It deliberately errs high: it sizes budget holds, where an underestimate lets a key
    overspend its limit, and bills a stream that died before reporting usage. A flat
    characters-per-token ratio undercounts code and symbols by about 2x and non-Latin scripts
    by 4x or more. This never exceeds the UTF-8 byte length, which is a ceiling for every
    supported provider's tokenizer.
    """
    if not text:
        return 0
    estimate = sum(_piece_tokens(piece) for piece in _PIECES.findall(text))
    return min(estimate, len(text.encode("utf-8")))


def estimate_prompt_tokens(contents: Iterable[str]) -> int:
    """Conservative prompt size for a list of message contents, chat framing included."""
    total = REPLY_PRIMING_TOKENS
    for content in contents:
        total += MESSAGE_OVERHEAD_TOKENS + estimate_tokens(content)
    return total
