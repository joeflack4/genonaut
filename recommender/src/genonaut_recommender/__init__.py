"""genonaut-recommender: a dependency-free, tag-based content recommender.

Typical use::

    from genonaut_recommender import rank_content, UserProfile, ContentFeatures, Interaction

    ranked = rank_content(profile, candidates, history_items, limit=10)

See README.md in the package root for the algorithm and tuning knobs.
"""

from .models import (
    DEFAULT_INTERACTION_WEIGHTS,
    ContentFeatures,
    Interaction,
    ScoredContent,
    ScoringConfig,
    UserProfile,
)
from .similarity import build_taste_vectors, cosine, similarity_component
from .scoring import ALGORITHM_VERSION, UserContext, build_user_context, rank_content, score_content

__version__ = "0.1.0"

__all__ = [
    "ALGORITHM_VERSION",
    "DEFAULT_INTERACTION_WEIGHTS",
    "ContentFeatures",
    "Interaction",
    "ScoredContent",
    "ScoringConfig",
    "UserContext",
    "UserProfile",
    "build_taste_vectors",
    "build_user_context",
    "cosine",
    "rank_content",
    "score_content",
    "similarity_component",
]
