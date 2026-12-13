"""Unit tests for the tag-affinity recommender engine."""

from datetime import datetime, timedelta, timezone

import pytest

from genonaut_recommender import (
    ALGORITHM_VERSION,
    ContentFeatures,
    Interaction,
    ScoringConfig,
    UserProfile,
    build_user_context,
    rank_content,
    score_content,
)
from genonaut_recommender.affinity import (
    age_in_days,
    build_content_type_preference,
    build_tag_affinity,
    half_life_decay,
    interaction_signal,
    rating_to_signal,
)

NOW = datetime(2026, 12, 1, 12, 0, 0)


def item(cid, tags=(), ctype="image", quality=0.5, age_days=1.0):
    """Build a ContentFeatures with a creation time relative to NOW."""
    return ContentFeatures(
        content_id=cid,
        tag_ids=tuple(tags),
        content_type=ctype,
        quality_score=quality,
        created_at=NOW - timedelta(days=age_days),
    )


# ---------- helpers ----------

class TestHelpers:
    def test_rating_to_signal_range(self):
        assert rating_to_signal(5) == 1.0
        assert rating_to_signal(3) == 0.0
        assert rating_to_signal(1) == -1.0
        assert rating_to_signal(4.5) == 0.75
        assert rating_to_signal(99) == 1.0  # clamped

    def test_half_life_decay(self):
        assert half_life_decay(0, 30) == 1.0
        assert half_life_decay(30, 30) == pytest.approx(0.5)
        assert half_life_decay(100, 0) == 1.0  # disabled

    def test_age_in_days_handles_mixed_tz_and_future(self):
        aware = (NOW - timedelta(days=2)).replace(tzinfo=timezone.utc)
        assert age_in_days(aware, NOW) == pytest.approx(2.0)
        assert age_in_days(NOW + timedelta(days=1), NOW) == 0.0
        assert age_in_days(None, NOW) == 0.0

    def test_interaction_signal_rating_overrides_type(self):
        cfg = ScoringConfig()
        assert interaction_signal(Interaction(1, "like"), cfg) == 1.0
        assert interaction_signal(Interaction(1, "LIKE"), cfg) == 1.0
        assert interaction_signal(Interaction(1, "like", rating=1), cfg) == -1.0
        assert interaction_signal(Interaction(1, "weird"), cfg) == cfg.unknown_interaction_weight


# ---------- affinity ----------

class TestAffinity:
    def test_favorites_and_ratings(self):
        profile = UserProfile(favorite_tag_ids=("cats",), tag_ratings={"dogs": 5, "spiders": 1, "meh": 3})
        aff = build_tag_affinity(profile, {}, ScoringConfig(), NOW)
        assert aff["cats"] == 1.0
        assert aff["dogs"] == 1.0
        assert aff["spiders"] == -1.0
        assert "meh" not in aff  # neutral rating adds nothing

    def test_interactions_flow_to_tags_and_are_bounded(self):
        history = {i: item(i, tags=("space",)) for i in range(50)}
        interactions = tuple(Interaction(i, "like", created_at=NOW) for i in range(50))
        aff = build_tag_affinity(UserProfile(interactions=interactions), history, ScoringConfig(), NOW)
        assert 0.99 < aff["space"] <= 1.0  # tanh saturates at interaction_weight

    def test_old_interactions_count_less(self):
        history = {1: item(1, tags=("a",)), 2: item(2, tags=("b",))}
        interactions = (
            Interaction(1, "like", created_at=NOW),
            Interaction(2, "like", created_at=NOW - timedelta(days=90)),
        )
        aff = build_tag_affinity(UserProfile(interactions=interactions), history, ScoringConfig(), NOW)
        assert aff["a"] > aff["b"] > 0

    def test_dislike_makes_negative_affinity(self):
        history = {1: item(1, tags=("gore",))}
        profile = UserProfile(interactions=(Interaction(1, "dislike", created_at=NOW),))
        aff = build_tag_affinity(profile, history, ScoringConfig(), NOW)
        assert aff["gore"] < 0

    def test_content_type_preference(self):
        history = {1: item(1, ctype="image"), 2: item(2, ctype="image"), 3: item(3, ctype="video"), 4: item(4, ctype="text")}
        interactions = (
            Interaction(1, "like", created_at=NOW),
            Interaction(2, "like", created_at=NOW),
            Interaction(3, "like", created_at=NOW),
            Interaction(4, "dislike", created_at=NOW),  # negative signal ignored
        )
        prefs = build_content_type_preference(interactions, history, ScoringConfig(), NOW)
        assert prefs == pytest.approx({"image": 2 / 3, "video": 1 / 3})


# ---------- scoring ----------

class TestScoring:
    def test_scores_are_bounded(self):
        profile = UserProfile(favorite_tag_ids=("a", "b", "c"), tag_ratings={"a": 5, "b": 5, "c": 5})
        ctx = build_user_context(profile, {}, ScoringConfig(), now=NOW)
        for candidate in (item(1, tags=("a", "b", "c"), quality=5.0), item(2, tags=(), quality=-3)):
            scored = score_content(candidate, ctx, ScoringConfig())
            assert 0.0 <= scored.score <= 1.0
            assert all(0.0 <= v <= 1.0 for v in scored.components.values())

    def test_favorite_tag_ranks_first(self):
        profile = UserProfile(favorite_tag_ids=("cats",))
        candidates = [item(1, tags=("dogs",)), item(2, tags=("cats",)), item(3, tags=("cars",))]
        ranked = rank_content(profile, candidates, now=NOW)
        assert ranked[0].content_id == 2
        assert ranked[0].top_tags[0][0] == "cats"
        assert not ranked[0].cold_start

    def test_low_rated_tag_ranks_last(self):
        profile = UserProfile(tag_ratings={"spiders": 1})
        candidates = [item(1, tags=("spiders",)), item(2, tags=("flowers",))]
        ranked = rank_content(profile, candidates, now=NOW)
        assert [r.content_id for r in ranked] == [2, 1]

    def test_interaction_history_drives_ranking_and_seen_excluded(self):
        history = {10: item(10, tags=("anime", "neon"))}
        profile = UserProfile(interactions=(Interaction(10, "like", created_at=NOW),))
        candidates = [item(10, tags=("anime",)), item(1, tags=("anime",)), item(2, tags=("landscape",))]
        ranked = rank_content(profile, candidates, history, now=NOW)
        ids = [r.content_id for r in ranked]
        assert 10 not in ids  # already seen
        assert ids == [1, 2]

    def test_exclude_seen_can_be_disabled(self):
        history = {10: item(10, tags=("anime",))}
        profile = UserProfile(interactions=(Interaction(10, "like", created_at=NOW),))
        ranked = rank_content(profile, [history[10]], history, config=ScoringConfig(exclude_seen=False), now=NOW)
        assert [r.content_id for r in ranked] == [10]

    def test_explicit_exclusions_and_duplicates(self):
        candidates = [item(1), item(1), item(2), item(3)]
        ranked = rank_content(UserProfile(), candidates, exclude_content_ids={3}, now=NOW)
        assert sorted(r.content_id for r in ranked) == [1, 2]

    def test_parent_tag_affinity_propagates(self):
        profile = UserProfile(favorite_tag_ids=("animals",))
        candidates = [item(1, tags=("cats",)), item(2, tags=("cars",))]
        parents = {"cats": ["animals"], "cars": ["vehicles"]}
        ranked = rank_content(profile, candidates, tag_parents=parents, now=NOW)
        assert ranked[0].content_id == 1
        assert ranked[0].components["tag"] > 0.5
        # without hierarchy both are neutral on tags
        flat = rank_content(profile, candidates, now=NOW)
        assert flat[0].components["tag"] == flat[1].components["tag"] == 0.5

    def test_cold_start_falls_back_to_quality_and_freshness(self):
        candidates = [
            item(1, quality=0.2, age_days=1),
            item(2, quality=0.9, age_days=1),
            item(3, quality=0.9, age_days=10),
        ]
        ranked = rank_content(UserProfile(), candidates, now=NOW)
        assert [r.content_id for r in ranked] == [2, 3, 1]
        assert all(r.cold_start for r in ranked)
        assert all(r.components["tag"] == 0.5 for r in ranked)

    def test_preferred_content_type_breaks_ties(self):
        history = {10: item(10, ctype="video")}
        profile = UserProfile(interactions=(Interaction(10, "like", created_at=NOW),))
        candidates = [item(1, ctype="image"), item(2, ctype="video")]
        ranked = rank_content(profile, candidates, history, now=NOW)
        assert ranked[0].content_id == 2

    def test_limit_and_determinism(self):
        candidates = [item(i) for i in range(20)]
        first = rank_content(UserProfile(), candidates, limit=5, now=NOW)
        second = rank_content(UserProfile(), list(reversed(candidates)), limit=5, now=NOW)
        assert len(first) == 5
        assert [r.content_id for r in first] == [r.content_id for r in second]
        assert rank_content(UserProfile(), candidates, limit=0, now=NOW) == []

    def test_explanation_is_json_friendly(self):
        import json

        profile = UserProfile(favorite_tag_ids=("cats",))
        ranked = rank_content(profile, [item(1, tags=("cats", "dogs"))], now=NOW)
        payload = ranked[0].explanation()
        json.dumps(payload)
        assert payload["top_tags"][0][0] == "cats"
        assert set(payload["components"]) == {"tag", "quality", "content_type", "freshness"}

    def test_algorithm_version_constant(self):
        assert ALGORITHM_VERSION == "tag-affinity-v1"
