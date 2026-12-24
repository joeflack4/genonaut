"""Offline evaluation: precision@k of a scoring config on held-out positive interactions.

Typical use is to build, per user, a profile from their older interactions and hold out later positive ones, then
compare configs (e.g. ``weight_similarity=0`` is ``tag-affinity-v1``) on the same candidates.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Mapping, Sequence

from .models import ContentFeatures, ContentId, ScoringConfig, UserProfile
from .scoring import rank_content


@dataclass(frozen=True)
class EvalCase:
    """One user's evaluation case.

    Attributes:
        profile: Profile built from the training interactions only.
        history_items: Features of the training-interaction items.
        held_out: Content ids the user positively interacted with later (the "right answers").
    """

    profile: UserProfile
    history_items: Mapping[ContentId, ContentFeatures]
    held_out: frozenset


def precision_at_k(ranked_ids: Sequence[ContentId], relevant: frozenset, k: int) -> float:
    """Share of the top ``k`` ranked ids that are relevant."""
    if k <= 0:
        return 0.0
    return sum(1 for cid in ranked_ids[:k] if cid in relevant) / k


def evaluate(
    cases: Sequence[EvalCase],
    candidates: Sequence[ContentFeatures],
    config: ScoringConfig,
    k: int = 10,
    now=None,
) -> dict:
    """Mean precision@k and per-user ranking latency for a config.

    Returns:
        ``{"precision_at_k": float, "k": k, "users": n, "ms_per_user": float}``.
    """
    if not cases:
        return {"precision_at_k": 0.0, "k": k, "users": 0, "ms_per_user": 0.0}
    total = 0.0
    start = time.perf_counter()
    for case in cases:
        ranked = rank_content(case.profile, candidates, case.history_items, config=config, limit=k, now=now)
        total += precision_at_k([r.content_id for r in ranked], case.held_out, k)
    elapsed = time.perf_counter() - start
    return {
        "precision_at_k": total / len(cases),
        "k": k,
        "users": len(cases),
        "ms_per_user": 1000.0 * elapsed / len(cases),
    }
