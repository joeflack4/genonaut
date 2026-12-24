"""Offline evaluation: precision@k of a scoring config on held-out positive interactions.

Typical use is to build, per user, a profile from their older interactions and hold out later positive ones, then
compare configs (e.g. ``weight_similarity=0`` is ``tag-affinity-v1``) on the same candidates.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Mapping, Sequence

from .models import ContentFeatures, ContentId, Interaction, ScoringConfig, UserProfile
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


POSITIVE_TYPES = frozenset({"like", "favorite", "bookmark", "share", "download"})


def temporal_split_case(
    interactions: Sequence[Interaction],
    items: Mapping[ContentId, ContentFeatures],
    holdout_fraction: float = 0.3,
    min_train: int = 3,
    min_holdout: int = 1,
):
    """Build an EvalCase from one user's real interactions by holding out their latest positives.

    The earliest ``1 - holdout_fraction`` of the user's interactions become the profile; positive interactions
    (likes, bookmarks, ...) in the remainder are the held-out right answers.

    Returns:
        An EvalCase, or None when the user has too little data to evaluate.
    """
    ordered = sorted(interactions, key=lambda i: (i.created_at is None, i.created_at))
    cut = int(len(ordered) * (1.0 - holdout_fraction))
    train, test = ordered[:cut], ordered[cut:]
    held = frozenset(
        i.content_id for i in test if i.interaction_type.lower() in POSITIVE_TYPES or (i.rating or 0) >= 4
    ) - {i.content_id for i in train}
    if len(train) < min_train or len(held) < min_holdout:
        return None
    return EvalCase(
        profile=UserProfile(interactions=tuple(train)),
        history_items={i.content_id: items[i.content_id] for i in train if i.content_id in items},
        held_out=held,
    )
