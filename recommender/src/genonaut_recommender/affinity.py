"""Build a user's tag and content-type affinities from their preference signals.

All functions here are pure: they take plain data and return new dicts.
"""

from __future__ import annotations

import math
from collections import defaultdict
from datetime import datetime
from typing import Dict, Iterable, Mapping, Optional, Sequence

from .models import ContentFeatures, ContentId, Interaction, ScoringConfig, TagId, UserProfile


def age_in_days(then: Optional[datetime], now: datetime) -> float:
    """Return how many days ago ``then`` was, never negative.

    Naive and timezone-aware datetimes are compared by dropping tzinfo from the aware one, which matches how the
    Genonaut DB stores naive UTC timestamps.

    Args:
        then: The earlier timestamp, or None.
        now: The reference "current" time.

    Returns:
        Age in days (0.0 when ``then`` is None or in the future).
    """
    if then is None:
        return 0.0
    if (then.tzinfo is None) != (now.tzinfo is None):
        then = then.replace(tzinfo=None)
        now = now.replace(tzinfo=None)
    return max(0.0, (now - then).total_seconds() / 86400.0)


def half_life_decay(age_days: float, half_life_days: float) -> float:
    """Exponential decay factor for an item of a given age.

    Args:
        age_days: Age in days.
        half_life_days: Half-life in days. 0 or less disables decay.

    Returns:
        Factor in (0, 1]; 1.0 when decay is disabled.
    """
    if half_life_days <= 0:
        return 1.0
    return 0.5 ** (age_days / half_life_days)


def rating_to_signal(rating: float) -> float:
    """Map a 1-5 rating to a signal in [-1, 1], with 3 as neutral.

    Args:
        rating: Rating on a 1-5 scale. Values outside are clamped.

    Returns:
        Signal in [-1, 1].
    """
    clamped = min(5.0, max(1.0, float(rating)))
    return (clamped - 3.0) / 2.0


def interaction_signal(interaction: Interaction, config: ScoringConfig) -> float:
    """Return the raw preference signal of one interaction, before time decay.

    An explicit rating wins over the interaction type.

    Args:
        interaction: The interaction.
        config: Scoring config with the per-type weights.

    Returns:
        Signal, typically in [-1, 1].
    """
    if interaction.rating is not None:
        return rating_to_signal(interaction.rating)
    return config.interaction_type_weights.get(
        interaction.interaction_type.lower(), config.unknown_interaction_weight
    )


def interaction_tag_mass(
    interactions: Iterable[Interaction],
    history_items: Mapping[ContentId, ContentFeatures],
    config: ScoringConfig,
    now: datetime,
) -> Dict[TagId, float]:
    """Accumulate decayed interaction signal onto the tags of interacted items.

    Each interaction's signal is split across the item's tags by 1/sqrt(n_tags), so heavily tagged items do not
    dominate but each tag still gets meaningful credit.

    Args:
        interactions: The user's interactions.
        history_items: Features of the interacted items, keyed by content id. Missing items are skipped.
        config: Scoring config.
        now: Reference time for decay.

    Returns:
        Raw (unbounded) signal mass per tag.
    """
    mass: Dict[TagId, float] = defaultdict(float)
    for interaction in interactions:
        item = history_items.get(interaction.content_id)
        if item is None or not item.tag_ids:
            continue
        decay = half_life_decay(age_in_days(interaction.created_at, now), config.interaction_half_life_days)
        share = interaction_signal(interaction, config) * decay / math.sqrt(len(item.tag_ids))
        for tag in item.tag_ids:
            mass[tag] += share
    return dict(mass)


def build_tag_affinity(
    profile: UserProfile,
    history_items: Mapping[ContentId, ContentFeatures],
    config: ScoringConfig,
    now: datetime,
) -> Dict[TagId, float]:
    """Combine favorites, tag ratings and interactions into one affinity per tag.

    affinity(tag) = favorite_weight * [tag is favorite]
                  + tag_rating_weight * rating_to_signal(rating)
                  + interaction_weight * tanh(interaction_mass / interaction_saturation)

    Args:
        profile: The user's profile.
        history_items: Features of the items the user interacted with.
        config: Scoring config.
        now: Reference time for decay.

    Returns:
        Affinity per tag. Tags with no signal are absent (treated as 0).
    """
    affinity: Dict[TagId, float] = defaultdict(float)

    # Explicit favorites
    for tag in set(profile.favorite_tag_ids):
        affinity[tag] += config.favorite_weight

    # Explicit tag ratings
    for tag, rating in profile.tag_ratings.items():
        affinity[tag] += config.tag_rating_weight * rating_to_signal(rating)

    # Implicit signal from interactions, squashed so it can't swamp explicit signals
    saturation = config.interaction_saturation if config.interaction_saturation > 0 else 1.0
    for tag, mass in interaction_tag_mass(profile.interactions, history_items, config, now).items():
        affinity[tag] += config.interaction_weight * math.tanh(mass / saturation)

    return {tag: value for tag, value in affinity.items() if value != 0.0}


def build_content_type_preference(
    interactions: Iterable[Interaction],
    history_items: Mapping[ContentId, ContentFeatures],
    config: ScoringConfig,
    now: datetime,
) -> Dict[str, float]:
    """Share of the user's positive (decayed) interaction signal per content type.

    Args:
        interactions: The user's interactions.
        history_items: Features of the interacted items.
        config: Scoring config.
        now: Reference time for decay.

    Returns:
        Mapping of content type to share in [0, 1], summing to 1. Empty if there is no positive signal.
    """
    mass: Dict[str, float] = defaultdict(float)
    for interaction in interactions:
        item = history_items.get(interaction.content_id)
        if item is None or not item.content_type:
            continue
        signal = interaction_signal(interaction, config)
        if signal <= 0:
            continue
        decay = half_life_decay(age_in_days(interaction.created_at, now), config.interaction_half_life_days)
        mass[item.content_type] += signal * decay
    total = sum(mass.values())
    if total <= 0:
        return {}
    return {content_type: value / total for content_type, value in mass.items()}


def effective_tag_affinity(
    tag: TagId,
    affinity: Mapping[TagId, float],
    tag_parents: Mapping[TagId, Sequence[TagId]],
    parent_tag_weight: float,
) -> float:
    """Affinity of a tag, plus a share of the mean affinity of its direct parents.

    This lets a favorite like "animals" lift content tagged only "cats".

    Args:
        tag: The tag to evaluate.
        affinity: Direct affinities.
        tag_parents: Direct parents per tag.
        parent_tag_weight: Share of parent affinity inherited.

    Returns:
        Effective affinity of the tag.
    """
    direct = affinity.get(tag, 0.0)
    parents = tag_parents.get(tag, ())
    if not parents or parent_tag_weight == 0:
        return direct
    inherited = sum(affinity.get(parent, 0.0) for parent in parents) / len(parents)
    return direct + parent_tag_weight * inherited
