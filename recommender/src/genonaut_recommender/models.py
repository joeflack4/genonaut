"""Plain data models used by the recommender engine.

These are deliberately framework-free (no SQLAlchemy, no pydantic) so the engine can be used and tested without a
database. Callers (such as the Genonaut API) are responsible for loading rows and converting them into these types.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Dict, Hashable, List, Mapping, Optional, Sequence, Tuple

TagId = Hashable
ContentId = Hashable


@dataclass(frozen=True)
class ContentFeatures:
    """Features of a single content item, used both for candidates and for the user's history.

    Attributes:
        content_id: Identifier of the content item.
        tag_ids: Tags attached to the item.
        content_type: Media type, e.g. "image", "text".
        quality_score: Quality score in [0, 1]. Values outside the range are clamped.
        created_at: When the item was created. Used for the freshness component.
        image_embedding: Optional CLIP embedding of the image (any length; compared by cosine).
        prompt_embedding: Optional CLIP embedding of the prompt text, same space as the image embedding.
    """

    content_id: ContentId
    tag_ids: Tuple[TagId, ...] = ()
    content_type: Optional[str] = None
    quality_score: Optional[float] = None
    created_at: Optional[datetime] = None
    image_embedding: Optional[Tuple[float, ...]] = None
    prompt_embedding: Optional[Tuple[float, ...]] = None


@dataclass(frozen=True)
class Interaction:
    """A single user interaction with a content item.

    Attributes:
        content_id: The item interacted with.
        interaction_type: e.g. "view", "like", "bookmark", "dislike".
        rating: Optional explicit 1-5 rating. When present it overrides the type-based signal.
        created_at: When the interaction happened. Used for time decay.
    """

    content_id: ContentId
    interaction_type: str
    rating: Optional[float] = None
    created_at: Optional[datetime] = None


@dataclass(frozen=True)
class UserProfile:
    """Everything the engine knows about a user's taste.

    Attributes:
        favorite_tag_ids: Tags the user explicitly marked as favorites.
        tag_ratings: Explicit tag ratings on a 1-5 scale, keyed by tag id.
        interactions: The user's interactions with content.
    """

    favorite_tag_ids: Tuple[TagId, ...] = ()
    tag_ratings: Mapping[TagId, float] = field(default_factory=dict)
    interactions: Tuple[Interaction, ...] = ()

    def has_signals(self) -> bool:
        """Return True if the profile holds any preference signal at all.

        Returns:
            True when there are favorites, tag ratings or interactions.
        """
        return bool(self.favorite_tag_ids or self.tag_ratings or self.interactions)


DEFAULT_INTERACTION_WEIGHTS: Dict[str, float] = {
    "view": 0.2,
    "click": 0.2,
    "download": 0.6,
    "share": 0.8,
    "like": 1.0,
    "favorite": 1.0,
    "bookmark": 1.0,
    "skip": -0.3,
    "dislike": -1.0,
    "hide": -1.0,
    "report": -1.0,
}


@dataclass(frozen=True)
class ScoringConfig:
    """Tunable knobs for the tag-affinity recommender.

    Affinity weights control how strongly each signal source moves a tag's affinity. Component weights control how
    the final score blends tag match, quality, content-type preference and freshness; they are normalized, so only
    their ratios matter.

    Attributes:
        favorite_weight: Affinity added for each favorite tag.
        tag_rating_weight: Max affinity (+/-) from an explicit tag rating of 5 or 1.
        interaction_weight: Max affinity (+/-) a tag can get from interactions.
        interaction_saturation: Raw interaction mass at which the interaction affinity reaches ~76% of its max.
        interaction_half_life_days: Half-life for interaction time decay. 0 or less disables decay.
        interaction_type_weights: Signal per interaction type. Unknown types use unknown_interaction_weight.
        unknown_interaction_weight: Signal for interaction types not in interaction_type_weights.
        parent_tag_weight: Share of a parent tag's affinity inherited by its child tags.
        weight_tag: Component weight for tag match.
        weight_quality: Component weight for quality score.
        weight_content_type: Component weight for content-type preference.
        weight_freshness: Component weight for freshness.
        weight_similarity: Component weight for CLIP similarity. Only applied to candidates (and users) that have
            embeddings; otherwise it is dropped and the other weights are renormalized (tag-affinity-v1 fallback).
        similarity_scale: Steepness of the cosine -> [0, 1] mapping ``(tanh(scale * cos) + 1) / 2``.
        freshness_half_life_days: Age at which the freshness component halves. 0 or less disables it (neutral 0.5).
        exclude_seen: Drop candidates the user has already interacted with.
        top_tags_in_explanation: How many contributing tags to report per scored item.
    """

    favorite_weight: float = 1.0
    tag_rating_weight: float = 1.0
    interaction_weight: float = 1.0
    interaction_saturation: float = 2.0
    interaction_half_life_days: float = 30.0
    interaction_type_weights: Mapping[str, float] = field(default_factory=lambda: dict(DEFAULT_INTERACTION_WEIGHTS))
    unknown_interaction_weight: float = 0.1
    parent_tag_weight: float = 0.5
    weight_tag: float = 0.6
    weight_quality: float = 0.15
    weight_content_type: float = 0.1
    weight_freshness: float = 0.15
    weight_similarity: float = 0.35
    similarity_scale: float = 2.0
    freshness_half_life_days: float = 14.0
    exclude_seen: bool = True
    top_tags_in_explanation: int = 3


@dataclass(frozen=True)
class ScoredContent:
    """A ranked candidate with its score and a breakdown of how it was computed.

    Attributes:
        content_id: The candidate's id.
        score: Final score in [0, 1].
        components: Per-component scores in [0, 1] (tag, quality, content_type, freshness, and similarity when embeddings exist).
        top_tags: Tags that contributed most to the tag component, as (tag_id, contribution) pairs.
        cold_start: True if the user had no preference signals, so tag/type components were neutral.
    """

    content_id: ContentId
    score: float
    components: Mapping[str, float]
    top_tags: Sequence[Tuple[TagId, float]] = ()
    cold_start: bool = False

    def explanation(self) -> Dict[str, object]:
        """Return a JSON-friendly explanation of the score.

        Returns:
            Dict with the components, the top tags (as strings) and the cold-start flag.
        """
        return {
            "components": {k: round(v, 4) for k, v in self.components.items()},
            "top_tags": [[str(tag), round(contrib, 4)] for tag, contrib in self.top_tags],
            "cold_start": self.cold_start,
        }


__all__: List[str] = [
    "TagId",
    "ContentId",
    "ContentFeatures",
    "Interaction",
    "UserProfile",
    "ScoringConfig",
    "ScoredContent",
    "DEFAULT_INTERACTION_WEIGHTS",
]
