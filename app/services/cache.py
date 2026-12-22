"""Opt-in response cache: exact match by prompt hash, then semantic match by embedding.

Entries are scoped to (key, model), hold redacted content only, and expire after a TTL
(docs/architecture.md, "Semantic cache").
"""

import hashlib
import json
import math
import re
from array import array
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session, load_only

from app.config import GEMINI_BASE_URL, OPENAI_BASE_URL, get_settings
from app.logging import get_logger
from app.models import CacheEntry
from app.schemas import ChatCompletionRequest

logger = get_logger(__name__)

_PLACEHOLDER = re.compile(r"<pii_(?:email|phone|card)_\d+>")
_EMBED_TIMEOUT_SECONDS = 10.0


@dataclass(frozen=True)
class CachedAnswer:
    content: str
    finish_reason: str | None
    prompt_tokens: int
    completion_tokens: int


def _digest(canonical: dict[str, Any]) -> str:
    raw = json.dumps(canonical, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _sampling(body: ChatCompletionRequest) -> dict[str, Any]:
    return {
        "temperature": body.temperature,
        "top_p": body.top_p,
        "max_tokens": body.max_tokens,
        "stop": body.stop,
    }


def prompt_hash(body: ChatCompletionRequest) -> str:
    """SHA-256 over the redacted messages, model, and every sampling parameter."""
    return _digest(
        {
            "model": body.model,
            "messages": [{"role": m.role, "content": m.content} for m in body.messages],
            **_sampling(body),
        }
    )


def context_hash(body: ChatCompletionRequest) -> str:
    """SHA-256 over what a semantic hit must share exactly: sampling and system messages.

    Embedding similarity decides whether two questions are paraphrases, not whether their
    answers are interchangeable. An answer generated under another output cap, stop sequence,
    temperature, or system instruction (a different persona or answer language, say) would be
    served as if the current request had produced it, so these must match exactly.
    """
    return _digest(
        {
            "system": [m.content for m in body.messages if m.role == "system"],
            **_sampling(body),
        }
    )


def _pack(vector: list[float]) -> bytes:
    return array("f", vector).tobytes()


def _unpack(blob: bytes) -> list[float]:
    values = array("f")
    values.frombytes(blob)
    return values.tolist()


def _norm(vector: list[float]) -> float:
    return math.sqrt(math.sumprod(vector, vector))


def cosine(a: list[float], b: list[float]) -> float:
    if len(a) != len(b):
        return 0.0
    norm = _norm(a) * _norm(b)
    return math.sumprod(a, b) / norm if norm else 0.0


def _nearest(
    query: list[float], candidates: Iterable[CacheEntry], threshold: float
) -> CacheEntry | None:
    """The candidate most similar to `query`, if any scores at least `threshold`.

    Scores exactly what `cosine` would, but runs once per request over up to
    `lgw_cache_scan_limit` stored vectors, so the query's norm is computed once rather than per
    candidate and the products are summed in C by `math.sumprod` instead of a generator. On a
    tie the later candidate wins; the scan runs newest first, so that is the older entry.
    """
    query_norm = _norm(query)
    best, best_score = None, threshold
    for candidate in candidates:
        vector = _unpack(candidate.embedding or b"")
        norm = query_norm * _norm(vector) if len(vector) == len(query) else 0.0
        score = math.sumprod(query, vector) / norm if norm else 0.0
        if score >= best_score:
            best, best_score = candidate, score
    return best


def _answer(entry: CacheEntry) -> CachedAnswer:
    data = json.loads(entry.response_json)
    return CachedAnswer(
        data["content"], data.get("finish_reason"), entry.prompt_tokens, entry.completion_tokens
    )


def _usable(entry: CacheEntry, placeholders: dict[str, str]) -> bool:
    """A cached answer may only mention placeholders this request can restore."""
    content = json.loads(entry.response_json)["content"]
    return all(found in placeholders for found in _PLACEHOLDER.findall(content))


def exact_entry(
    session: Session, key_id: int, body: ChatCompletionRequest, digest: str, now: datetime
) -> CacheEntry | None:
    return session.scalar(
        select(CacheEntry).where(
            CacheEntry.key_id == key_id,
            CacheEntry.model == body.model,
            CacheEntry.prompt_hash == digest,
            CacheEntry.expires_at > now,
        )
    )


def semantic_candidates(
    session: Session, key_id: int, body: ChatCompletionRequest, context: str, now: datetime
) -> list[CacheEntry]:
    """The newest live entries a paraphrase may match, with only their id and vector loaded."""
    return list(
        session.scalars(
            select(CacheEntry)
            .options(load_only(CacheEntry.id, CacheEntry.embedding))
            .where(
                CacheEntry.key_id == key_id,
                CacheEntry.model == body.model,
                CacheEntry.context_hash == context,
                CacheEntry.embedding.is_not(None),
                CacheEntry.expires_at > now,
            )
            .order_by(CacheEntry.created_at.desc())
            .limit(get_settings().lgw_cache_scan_limit)
        )
    )


def nearest(embedding: list[float], candidates: Iterable[CacheEntry]) -> CacheEntry | None:
    """The best candidate at or above the configured threshold. Pure CPU, no database."""
    return _nearest(embedding, candidates, get_settings().lgw_cache_similarity_threshold)


def take(
    session: Session, entry_id: int, placeholders: dict[str, str], now: datetime
) -> CachedAnswer | None:
    """Serve one entry if it is still live and only names placeholders this request has."""
    entry = session.get(CacheEntry, entry_id)
    if entry is None or entry.expires_at <= now or not _usable(entry, placeholders):
        return None
    session.execute(
        update(CacheEntry)
        .where(CacheEntry.id == entry.id)
        .values(hit_count=CacheEntry.hit_count + 1, last_hit_at=now)
    )
    return _answer(entry)


def store(
    session: Session,
    key_id: int,
    body: ChatCompletionRequest,
    digest: str,
    context: str,
    embedding: list[float] | None,
    answer: CachedAnswer,
    now: datetime,
) -> None:
    """Insert an entry, or refresh the existing one for the same prompt."""
    session.execute(
        delete(CacheEntry).where(
            CacheEntry.key_id == key_id,
            CacheEntry.model == body.model,
            CacheEntry.prompt_hash == digest,
        )
    )
    session.add(
        CacheEntry(
            key_id=key_id,
            model=body.model,
            prompt_hash=digest,
            context_hash=context,
            embedding=_pack(embedding) if embedding is not None else None,
            response_json=json.dumps(
                {"content": answer.content, "finish_reason": answer.finish_reason}
            ),
            prompt_tokens=answer.prompt_tokens,
            completion_tokens=answer.completion_tokens,
            hit_count=0,
            created_at=now,
            expires_at=now + timedelta(hours=get_settings().lgw_cache_ttl_hours),
        )
    )


def evict(session: Session, now: datetime) -> int:
    """Drop expired entries, then the oldest beyond each key's cap. Returns rows removed."""
    removed = session.execute(delete(CacheEntry).where(CacheEntry.expires_at <= now)).rowcount
    cap = get_settings().lgw_cache_max_entries_per_key
    for key_id in session.scalars(select(CacheEntry.key_id).distinct()).all():
        keep = (
            select(CacheEntry.id)
            .where(CacheEntry.key_id == key_id)
            .order_by(CacheEntry.created_at.desc(), CacheEntry.id.desc())
            .limit(cap)
        )
        removed += session.execute(
            delete(CacheEntry).where(CacheEntry.key_id == key_id, CacheEntry.id.not_in(keep))
        ).rowcount
    return removed or 0


async def embed(client: httpx.AsyncClient, text: str) -> list[float] | None:
    """Embed redacted text with the configured provider. None turns the semantic layer off."""
    settings = get_settings()
    provider, model = settings.lgw_embedding_provider, settings.lgw_embedding_model
    if not provider or not model:
        return None
    try:
        if provider == "openai" and settings.openai_api_key:
            response = await client.post(
                f"{OPENAI_BASE_URL}/embeddings",
                headers={"Authorization": f"Bearer {settings.openai_api_key}"},
                json={"model": model, "input": text},
                timeout=_EMBED_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            return [float(x) for x in response.json()["data"][0]["embedding"]]
        if provider == "gemini" and settings.gemini_api_key:
            response = await client.post(
                f"{GEMINI_BASE_URL}/models/{model}:embedContent",
                headers={"x-goog-api-key": settings.gemini_api_key},
                json={"content": {"parts": [{"text": text}]}},
                timeout=_EMBED_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            return [float(x) for x in response.json()["embedding"]["values"]]
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError) as exc:
        logger.warning("cache.embedding_failed", extra={"provider": provider, "reason": str(exc)})
        return None
    logger.warning("cache.embedding_unconfigured", extra={"provider": provider})
    return None
