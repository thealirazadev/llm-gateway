"""The semantic scan must pick exactly the entry the straightforward per-candidate cosine did."""

import math
import random

import pytest

from app.models import CacheEntry
from app.services import cache


def reference_cosine(a: list[float], b: list[float]) -> float:
    """The original pure-Python definition, kept here as the oracle."""
    if len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    norm = math.sqrt(sum(x * x for x in a)) * math.sqrt(sum(y * y for y in b))
    return dot / norm if norm else 0.0


def reference_nearest(
    query: list[float], candidates: list[CacheEntry], threshold: float
) -> CacheEntry | None:
    best, best_score = None, threshold
    for candidate in candidates:
        score = reference_cosine(query, cache._unpack(candidate.embedding or b""))
        if score >= best_score:
            best, best_score = candidate, score
    return best


def entry(vector: list[float]) -> CacheEntry:
    return CacheEntry(embedding=cache._pack(vector))


def as_stored(vector: list[float]) -> list[float]:
    """Embeddings are stored as float32, so compare against what a round trip gives back."""
    return cache._unpack(cache._pack(vector))


@pytest.mark.parametrize("seed", range(20))
@pytest.mark.parametrize("threshold", [0.0, 0.5, 0.93])
def test_scan_matches_the_reference_on_random_paraphrases(seed: int, threshold: float) -> None:
    rng = random.Random(seed)
    dim = 64
    query = [rng.gauss(0, 1) for _ in range(dim)]
    vectors = [[rng.gauss(0, 1) for _ in range(dim)] for _ in range(30)]
    # Near-paraphrases of the query at varying distances, so several clear each threshold.
    for noise in (0.05, 0.2, 0.3, 0.5, 1.0):
        vectors.insert(rng.randrange(len(vectors)), [x + rng.gauss(0, noise) for x in query])
    candidates = [entry(v) for v in vectors]

    assert cache._nearest(query, candidates, threshold) is reference_nearest(
        query, candidates, threshold
    )


def test_scan_breaks_ties_like_the_reference() -> None:
    """Identical vectors score identically, so the later (older) candidate wins, as before."""
    query = [0.3, -1.2, 2.5]
    candidates = [entry(query), entry([1.0, 0.0, 0.0]), entry(query)]

    assert cache._nearest(query, candidates, 0.9) is candidates[2]
    assert reference_nearest(query, candidates, 0.9) is candidates[2]


def test_scan_skips_mismatched_dimensions_empty_and_zero_vectors() -> None:
    query = [1.0, 2.0, 3.0]
    candidates = [entry([1.0, 2.0]), CacheEntry(embedding=None), entry([0.0, 0.0, 0.0])]

    assert cache._nearest(query, candidates, 0.5) is None
    # A threshold at or below zero accepts zero scores, exactly as the original loop did.
    assert cache._nearest(query, candidates, 0.0) is candidates[2]
    assert reference_nearest(query, candidates, 0.0) is candidates[2]


def test_zero_query_never_matches_above_a_positive_threshold() -> None:
    assert cache._nearest([0.0, 0.0], [entry([1.0, 0.0])], 0.1) is None


def test_scores_agree_with_the_reference() -> None:
    rng = random.Random(42)
    for _ in range(50):
        a = [rng.gauss(0, 1) for _ in range(1536)]
        b = as_stored([rng.gauss(0, 1) for _ in range(1536)])
        assert cache.cosine(a, b) == pytest.approx(reference_cosine(a, b), rel=1e-12, abs=1e-15)
