"""CLIP-embedding similarity: taste vectors and the similarity score component.

Embeddings are plain float sequences. Image and prompt embeddings live in the same CLIP space, so a user's taste
is kept as two vectors (from the images and from the prompts they reacted to) and a candidate is compared with
each modality it has. Everything is pure Python; at the pool sizes used (hundreds of candidates, 512 dims) this is
a few milliseconds.
"""

from __future__ import annotations

import math
from datetime import datetime
from typing import Dict, Mapping, Optional, Sequence, Tuple

from .affinity import age_in_days, half_life_decay, interaction_signal
from .models import ContentFeatures, ContentId, ScoringConfig, UserProfile

Vector = Tuple[float, ...]


def normalize(vec: Sequence[float]) -> Optional[Vector]:
    """Return the unit-length version of a vector, or None for an empty / zero vector."""
    norm = math.sqrt(sum(x * x for x in vec))
    if norm <= 1e-12:
        return None
    return tuple(x / norm for x in vec)


def cosine(a: Sequence[float], b: Sequence[float]) -> float:
    """Cosine similarity of two vectors; 0.0 if lengths differ or either is zero."""
    if len(a) != len(b) or not a:
        return 0.0
    dot = na = nb = 0.0
    for x, y in zip(a, b):
        dot += x * y
        na += x * x
        nb += y * y
    if na <= 1e-12 or nb <= 1e-12:
        return 0.0
    return dot / math.sqrt(na * nb)


def build_taste_vectors(
    profile: UserProfile,
    history_items: Mapping[ContentId, ContentFeatures],
    config: ScoringConfig,
    now: datetime,
) -> Dict[str, Vector]:
    """Build the user's taste vectors from signed, time-decayed interaction signals.

    Each interacted item adds ``signal * decay * unit(embedding)`` to the vector for its modality, so likes and
    bookmarks pull the vector toward their content and dislikes push it away.

    Args:
        profile: The user's profile.
        history_items: Features of interacted items (with embeddings where known).
        config: Scoring config.
        now: Reference time.

    Returns:
        ``{"image": vec, "prompt": vec}`` containing only the modalities that have a usable, non-zero vector.
    """
    sums: Dict[str, list] = {}
    for interaction in profile.interactions:
        item = history_items.get(interaction.content_id)
        if item is None:
            continue
        weight = interaction_signal(interaction, config)
        if config.interaction_half_life_days > 0:
            weight *= half_life_decay(age_in_days(interaction.created_at, now), config.interaction_half_life_days)
        if weight == 0.0:
            continue
        for modality, emb in (("image", item.image_embedding), ("prompt", item.prompt_embedding)):
            unit = normalize(emb) if emb else None
            if unit is None:
                continue
            acc = sums.setdefault(modality, [0.0] * len(unit))
            if len(acc) != len(unit):
                continue
            for i, x in enumerate(unit):
                acc[i] += weight * x
    out: Dict[str, Vector] = {}
    for modality, acc in sums.items():
        unit = normalize(acc)
        if unit is not None:
            out[modality] = unit
    return out


def similarity_component(
    item: ContentFeatures, taste: Mapping[str, Vector], config: ScoringConfig
) -> Optional[float]:
    """Score a candidate's CLIP similarity to the user's taste, in [0, 1].

    Averages the cosine over the modalities both the candidate and the taste have, then maps it with
    ``(tanh(scale * cos) + 1) / 2`` (0.5 = unrelated).

    Returns:
        The score, or None when there is nothing to compare (no taste vector or no candidate embedding).
    """
    cosines = []
    for modality, emb in (("image", item.image_embedding), ("prompt", item.prompt_embedding)):
        if emb and modality in taste:
            cosines.append(cosine(emb, taste[modality]))
    if not cosines:
        return None
    mean = sum(cosines) / len(cosines)
    return (math.tanh(config.similarity_scale * mean) + 1.0) / 2.0
