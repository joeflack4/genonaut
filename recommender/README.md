# genonaut-recommender

A small, dependency-free recommender engine for Genonaut. It ranks content for a user from three kinds of preference
signal: **favorite tags**, **tag ratings**, and **content interactions** (views, likes, bookmarks, ratings, ...).

The engine works on plain dataclasses and knows nothing about the database. The Genonaut API loads rows, converts
them into these types, and stores the results as `recommendations` rows (see
`genonaut/api/services/recommendation_service.py`).

Algorithm id: `tag-affinity-v1`

## Install

```bash
# from the genonaut repo root, inside the main venv
pip install -e ./recommender

# or standalone, with test deps
cd recommender
pip install -e ".[dev]"
```

Runtime dependencies: none (Python >= 3.11). Dev dependencies: `pytest`.

## Usage

```python
from datetime import datetime
from genonaut_recommender import ContentFeatures, Interaction, UserProfile, rank_content

profile = UserProfile(
    favorite_tag_ids=("cats",),
    tag_ratings={"spiders": 1.0, "landscapes": 4.5},
    interactions=(Interaction(content_id=10, interaction_type="like", created_at=datetime(2026, 12, 1)),),
)
history = {10: ContentFeatures(10, tag_ids=("anime", "neon"), content_type="image")}
candidates = [
    ContentFeatures(1, tag_ids=("cats", "neon"), content_type="image", quality_score=0.8),
    ContentFeatures(2, tag_ids=("spiders",), content_type="image", quality_score=0.9),
]

ranked = rank_content(profile, candidates, history, limit=10, tag_parents={"cats": ["animals"]})
for r in ranked:
    print(r.content_id, r.score, r.explanation())
```

## How scoring works

### 1. Tag affinity (per user)

For every tag, the engine sums:

| Signal | Contribution |
|---|---|
| Favorite tag | `+favorite_weight` (default 1.0) |
| Tag rating (1-5) | `tag_rating_weight * (rating - 3) / 2`, so 5 -> +1, 3 -> 0, 1 -> -1 |
| Interactions | `interaction_weight * tanh(mass / interaction_saturation)` |

Interaction `mass` per tag: each interaction's signal (an explicit 1-5 rating if present, else a per-type weight such
as like=1.0, view=0.2, dislike=-1.0) is multiplied by a time decay (`interaction_half_life_days`, default 30) and split
across the interacted item's tags by `1/sqrt(n_tags)`. The `tanh` squash keeps lots of passive views from drowning out
explicit signals.

### 2. Candidate score

Four components, each in [0, 1], blended by a weighted mean:

| Component | Default weight | Meaning |
|---|---|---|
| `tag` | 0.60 | `(tanh(sum(affinity(t)) / sqrt(n_tags)) + 1) / 2`. 0.5 means neutral. A tag also inherits `parent_tag_weight` (0.5) of its direct parents' mean affinity. |
| `quality` | 0.15 | The item's `quality_score`, clamped. |
| `content_type` | 0.10 | Share of the user's positive interaction signal on this content type, relative to their top type. |
| `freshness` | 0.15 | `0.5 ** (age_days / freshness_half_life_days)`, default half-life 14 days. |

Cold-start users (no favorites, ratings or interactions) get a neutral tag/type component, so ranking falls back to
quality and freshness.

By default, items the user already interacted with are excluded (`exclude_seen=True`). Ties are broken by content id,
so ranking is deterministic.

### Tuning

All knobs live on `ScoringConfig` (see `src/genonaut_recommender/models.py`). It is a frozen dataclass, so create a
variant with `dataclasses.replace(ScoringConfig(), weight_freshness=0.0)`.

## Tests

```bash
cd recommender && pytest
# or from repo root
make test-recommender
```

## Ideas for later

- [ ] Diversity re-ranking (e.g. MMR) so one tag doesn't fill the whole list
- [ ] Collaborative signal (users with similar tag affinity)
- [ ] Offline evaluation harness (precision@k on held-out interactions)
- [ ] Support `content_items_auto` once recommendations can reference it

## CLIP similarity (optional fifth component)

Candidates and history items can carry `image_embedding` / `prompt_embedding` (CLIP vectors; any length, compared by
cosine). When present:

- **Taste vectors**: the user's image and prompt taste are each the normalized sum of `signal * time_decay *
  unit(embedding)` over their interactions (likes/bookmarks pull toward content, dislikes push away).
- **`similarity` component**: mean cosine of the candidate to the taste vector of each modality both have, mapped by
  `(tanh(similarity_scale * cos) + 1) / 2`; blended with `weight_similarity` (default 0.35).
- **Fallback**: a candidate (or a user) without embeddings simply has no `similarity` component, and the remaining
  weights are renormalized, so the result is exactly `tag-affinity-v1` (`weight_similarity=0` forces that).

`genonaut_recommender.evaluation` has `evaluate(cases, candidates, config, k)` for precision@k on held-out positive
interactions and per-user latency. See `notes/active/recommender-clip-similarity.md` for the results.
