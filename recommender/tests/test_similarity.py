"""Tests for CLIP-similarity scoring, fallback, and the evaluation harness."""

import random
from datetime import datetime, timedelta

import pytest

from genonaut_recommender import ContentFeatures, Interaction, ScoringConfig, UserProfile, rank_content
from genonaut_recommender.evaluation import EvalCase, evaluate, precision_at_k
from genonaut_recommender.similarity import build_taste_vectors, cosine, normalize

NOW = datetime(2026, 12, 1)


def feat(cid, img=None, prm=None, tags=()):
    return ContentFeatures(cid, tag_ids=tuple(tags), content_type="image", quality_score=0.5,
                           created_at=NOW - timedelta(days=1), image_embedding=img, prompt_embedding=prm)


def like(cid):
    return Interaction(cid, "like", created_at=NOW)


def test_cosine_and_normalize():
    assert cosine((1, 0), (1, 0)) == pytest.approx(1.0)
    assert cosine((1, 0), (0, 1)) == pytest.approx(0.0)
    assert cosine((1, 0), (1, 0, 0)) == 0.0
    assert normalize((0, 0)) is None


def test_similar_image_ranks_first_despite_no_shared_tags():
    history = {1: feat(1, img=(1.0, 0.0), tags=("a",))}
    profile = UserProfile(interactions=(like(1),))
    cands = [feat(2, img=(0.0, 1.0), tags=("z",)), feat(3, img=(0.95, 0.1), tags=("y",))]
    ranked = rank_content(profile, cands, history, now=NOW)
    assert ranked[0].content_id == 3
    assert "similarity" in ranked[0].components


def test_prompt_embedding_alone_drives_similarity():
    history = {1: feat(1, prm=(1.0, 0.0))}
    profile = UserProfile(interactions=(like(1),))
    ranked = rank_content(profile, [feat(2, prm=(0.0, 1.0)), feat(3, prm=(1.0, 0.0))], history, now=NOW)
    assert ranked[0].content_id == 3


def test_dislike_pushes_taste_away():
    history = {1: feat(1, img=(1.0, 0.0)), 2: feat(2, img=(0.0, 1.0))}
    profile = UserProfile(interactions=(like(1), Interaction(2, "dislike", created_at=NOW)))
    taste = build_taste_vectors(profile, history, ScoringConfig(), NOW)
    assert taste["image"][1] < 0 < taste["image"][0]


def test_fallback_without_embeddings_equals_tag_only_scores():
    history = {1: feat(1, tags=("a",))}
    profile = UserProfile(interactions=(like(1),))
    cands = [feat(2, tags=("a",)), feat(3, tags=("b",))]
    with_sim = rank_content(profile, cands, history, now=NOW)
    no_sim = rank_content(profile, cands, history, config=ScoringConfig(weight_similarity=0.0), now=NOW)
    assert [(r.content_id, r.score) for r in with_sim] == [(r.content_id, r.score) for r in no_sim]
    assert all("similarity" not in r.components for r in with_sim)


def test_candidate_without_embedding_has_no_similarity_component():
    history = {1: feat(1, img=(1.0, 0.0))}
    profile = UserProfile(interactions=(like(1),))
    ranked = {r.content_id: r for r in rank_content(profile, [feat(2), feat(3, img=(1.0, 0.0))], history, now=NOW)}
    assert "similarity" not in ranked[2].components
    assert "similarity" in ranked[3].components


def test_evaluate_similarity_beats_tags_when_tags_are_uninformative():
    rng = random.Random(0)
    centers = [(1, 0, 0, 0), (0, 1, 0, 0), (0, 0, 1, 0), (0, 0, 0, 1)]
    def noisy(c):
        return tuple(x + rng.gauss(0, 0.15) for x in c)
    items = []
    cluster_of = {}
    for cid in range(200):
        cl = cid % 4
        cluster_of[cid] = cl
        items.append(feat(cid, img=noisy(centers[cl]), tags=(f"t{rng.randrange(5)}",)))  # tags carry no signal
    by_id = {i.content_id: i for i in items}
    cases = []
    for u in range(8):
        cl = u % 4
        members = [c for c in cluster_of if cluster_of[c] == cl]
        train, held = members[:5], members[5:25]
        cases.append(EvalCase(UserProfile(interactions=tuple(like(c) for c in train)),
                              {c: by_id[c] for c in train}, frozenset(held)))
    pool = [i for i in items]
    base = evaluate(cases, pool, ScoringConfig(weight_similarity=0.0), k=10, now=NOW)
    clip = evaluate(cases, pool, ScoringConfig(), k=10, now=NOW)
    assert clip["precision_at_k"] > base["precision_at_k"] + 0.3
    assert precision_at_k([1, 2, 3], frozenset({1, 3}), 3) == pytest.approx(2 / 3)


def test_temporal_split_holds_out_latest_positives():
    from genonaut_recommender.evaluation import temporal_split_case

    inter = [Interaction(i, "like", created_at=NOW + timedelta(days=i)) for i in range(10)]
    items = {i: feat(i, img=(1.0, 0.0)) for i in range(10)}
    case = temporal_split_case(inter, items, holdout_fraction=0.3)
    assert case.held_out == frozenset({7, 8, 9})
    assert {i.content_id for i in case.profile.interactions} == set(range(7))
    assert set(case.history_items) == set(range(7))
    assert temporal_split_case(inter[:3], items) is None  # too little data
    views = [Interaction(i, "view", created_at=NOW + timedelta(days=i)) for i in range(10)]
    assert temporal_split_case(views, items) is None  # nothing positive to hold out
