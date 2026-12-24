"""Score and rank candidate content for a user (tag-affinity recommender, v1).

The final score blends four components, each in [0, 1]:

- tag: how well the candidate's tags match the user's tag affinity (0.5 = neutral)
- quality: the candidate's quality score
- content_type: the share of the user's positive interactions on this content type (0.5 when unknown)
- freshness: exponential decay on the candidate's age
- similarity (optional): CLIP similarity of the candidate's image / prompt embeddings to the user's taste vectors.
  Dropped (weights renormalized) for candidates or users without embeddings, giving plain tag-affinity-v1 scores.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .affinity import (
    age_in_days,
    build_content_type_preference,
    build_tag_affinity,
    effective_tag_affinity,
    half_life_decay,
)
from .similarity import Vector, build_taste_vectors, similarity_component
from .models import ContentFeatures, ContentId, ScoredContent, ScoringConfig, TagId, UserProfile

ALGORITHM_VERSION = "tag-affinity-v1"
NEUTRAL = 0.5


@dataclass(frozen=True)
class UserContext:
    """Precomputed per-user state, so ranking many candidates does not redo the affinity work.

    Attributes:
        tag_affinity: Direct affinity per tag.
        content_type_preference: Share of positive signal per content type.
        tag_parents: Direct parents per tag, for hierarchy propagation.
        seen_content_ids: Items the user already interacted with.
        cold_start: True if the user has no preference signals.
        now: Reference time.
        taste_vectors: CLIP taste vectors per modality ("image", "prompt"); empty when there are no embeddings.
    """

    tag_affinity: Mapping[TagId, float]
    content_type_preference: Mapping[str, float]
    tag_parents: Mapping[TagId, Sequence[TagId]]
    seen_content_ids: frozenset
    cold_start: bool
    now: datetime
    taste_vectors: Mapping[str, Vector] = field(default_factory=dict)


def build_user_context(
    profile: UserProfile,
    history_items: Mapping[ContentId, ContentFeatures],
    config: ScoringConfig,
    now: Optional[datetime] = None,
    tag_parents: Optional[Mapping[TagId, Sequence[TagId]]] = None,
) -> UserContext:
    """Precompute everything about the user needed to score candidates.

    Args:
        profile: The user's profile.
        history_items: Features of items the user interacted with, keyed by content id.
        config: Scoring config.
        now: Reference time. Defaults to the current UTC time (naive, to match the DB).
        tag_parents: Optional direct parents per tag.

    Returns:
        A UserContext.
    """
    reference = now or datetime.now(timezone.utc).replace(tzinfo=None)
    return UserContext(
        tag_affinity=build_tag_affinity(profile, history_items, config, reference),
        content_type_preference=build_content_type_preference(
            profile.interactions, history_items, config, reference
        ),
        tag_parents=tag_parents or {},
        seen_content_ids=frozenset(i.content_id for i in profile.interactions),
        cold_start=not profile.has_signals(),
        now=reference,
        taste_vectors=build_taste_vectors(profile, history_items, config, reference),
    )


def tag_component(
    tag_ids: Sequence[TagId], context: UserContext, config: ScoringConfig
) -> Tuple[float, List[Tuple[TagId, float]]]:
    """Score how well a set of tags matches the user's affinity.

    raw = sum(effective_affinity(t)) / sqrt(n_tags); score = (tanh(raw) + 1) / 2

    Args:
        tag_ids: The candidate's tags.
        context: User context.
        config: Scoring config.

    Returns:
        (score in [0, 1], list of (tag, contribution) sorted by absolute contribution, largest first).
    """
    unique_tags = list(dict.fromkeys(tag_ids))
    if not unique_tags or not context.tag_affinity:
        return NEUTRAL, []
    norm = math.sqrt(len(unique_tags))
    contributions = [
        (tag, effective_tag_affinity(tag, context.tag_affinity, context.tag_parents, config.parent_tag_weight) / norm)
        for tag in unique_tags
    ]
    raw = sum(value for _, value in contributions)
    nonzero = [pair for pair in contributions if pair[1] != 0.0]
    nonzero.sort(key=lambda pair: (-abs(pair[1]), str(pair[0])))
    return (math.tanh(raw) + 1.0) / 2.0, nonzero


def content_type_component(content_type: Optional[str], context: UserContext) -> float:
    """Score the candidate's content type against the user's type preference.

    The most preferred type maps to 1.0 and others scale relative to it; unknown preference is neutral.

    Args:
        content_type: The candidate's content type.
        context: User context.

    Returns:
        Score in [0, 1].
    """
    prefs = context.content_type_preference
    if not prefs or not content_type:
        return NEUTRAL
    top = max(prefs.values())
    return prefs.get(content_type, 0.0) / top if top > 0 else NEUTRAL


def quality_component(quality_score: Optional[float]) -> float:
    """Clamp a quality score into [0, 1], treating missing as neutral.

    Args:
        quality_score: The raw quality score.

    Returns:
        Score in [0, 1].
    """
    if quality_score is None:
        return NEUTRAL
    return min(1.0, max(0.0, float(quality_score)))


def freshness_component(created_at: Optional[datetime], context: UserContext, config: ScoringConfig) -> float:
    """Exponential decay on the candidate's age.

    Args:
        created_at: When the candidate was created.
        context: User context (for the reference time).
        config: Scoring config.

    Returns:
        Score in [0, 1]; neutral when disabled or unknown.
    """
    if created_at is None or config.freshness_half_life_days <= 0:
        return NEUTRAL
    return half_life_decay(age_in_days(created_at, context.now), config.freshness_half_life_days)


def score_content(item: ContentFeatures, context: UserContext, config: ScoringConfig) -> ScoredContent:
    """Score one candidate for a user.

    Args:
        item: The candidate.
        context: User context from build_user_context.
        config: Scoring config.

    Returns:
        A ScoredContent with the final score and its breakdown.
    """
    tag_score, contributions = tag_component(item.tag_ids, context, config)
    components: Dict[str, float] = {
        "tag": tag_score,
        "quality": quality_component(item.quality_score),
        "content_type": content_type_component(item.content_type, context),
        "freshness": freshness_component(item.created_at, context, config),
    }
    weights = {
        "tag": config.weight_tag,
        "quality": config.weight_quality,
        "content_type": config.weight_content_type,
        "freshness": config.weight_freshness,
    }

    # CLIP similarity only joins the blend when both sides have embeddings; otherwise this is tag-affinity-v1
    similarity = similarity_component(item, context.taste_vectors, config)
    if similarity is not None and config.weight_similarity > 0:
        components["similarity"] = similarity
        weights["similarity"] = config.weight_similarity

    # Weighted mean of the components; weights are normalized so only ratios matter
    total_weight = sum(max(0.0, w) for w in weights.values())
    if total_weight <= 0:
        score = NEUTRAL
    else:
        score = sum(components[name] * max(0.0, w) for name, w in weights.items()) / total_weight

    return ScoredContent(
        content_id=item.content_id,
        score=round(min(1.0, max(0.0, score)), 4),
        components=components,
        top_tags=tuple(contributions[: config.top_tags_in_explanation]),
        cold_start=context.cold_start,
    )


def rank_content(
    profile: UserProfile,
    candidates: Iterable[ContentFeatures],
    history_items: Optional[Mapping[ContentId, ContentFeatures]] = None,
    *,
    config: Optional[ScoringConfig] = None,
    limit: Optional[int] = None,
    exclude_content_ids: Collection[ContentId] = (),
    tag_parents: Optional[Mapping[TagId, Sequence[TagId]]] = None,
    now: Optional[datetime] = None,
) -> List[ScoredContent]:
    """Rank candidates for a user, best first.

    Args:
        profile: The user's profile.
        candidates: Candidate items to rank.
        history_items: Features of items the user interacted with (needed for interaction-based affinity).
        config: Scoring config; defaults to ScoringConfig().
        limit: Max results to return; None returns all.
        exclude_content_ids: Content ids to drop (e.g. already recommended).
        tag_parents: Optional direct parents per tag.
        now: Reference time; defaults to now (UTC, naive).

    Returns:
        Scored candidates sorted by score desc, ties broken by content id for determinism.
    """
    cfg = config or ScoringConfig()
    context = build_user_context(profile, history_items or {}, cfg, now=now, tag_parents=tag_parents)
    excluded = set(exclude_content_ids)
    if cfg.exclude_seen:
        excluded |= context.seen_content_ids

    # Score each candidate once, skipping excluded and duplicate ids
    scored: List[ScoredContent] = []
    seen_candidates: set = set()
    for item in candidates:
        if item.content_id in excluded or item.content_id in seen_candidates:
            continue
        seen_candidates.add(item.content_id)
        scored.append(score_content(item, context, cfg))

    scored.sort(key=lambda s: (-s.score, str(s.content_id)))
    return scored if limit is None else scored[: max(0, limit)]
