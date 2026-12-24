"""Unit tests (no database) for the CLIP-embedding wiring in the recommendation adapter."""

from datetime import datetime

from genonaut.api.services import recommendation_engine as eng
from genonaut.api.services.embedding_store import from_pg, to_pg
from genonaut.embeddings import HashEmbedder
from genonaut_recommender import ContentFeatures, Interaction, UserProfile


def test_pg_vector_roundtrip():
    vec = (0.1, -0.25, 0.0)
    assert from_pg(to_pg(vec)) == vec
    assert from_pg("[]") == ()


def test_hash_embedder_is_deterministic_unit_length():
    emb = HashEmbedder()
    a, b = emb.embed_texts(["a cat"])[0], emb.embed_texts(["a cat"])[0]
    assert a == b and len(a) == 512
    assert abs(sum(x * x for x in a) - 1.0) < 1e-6


def test_candidates_without_embeddings_are_unchanged(monkeypatch):
    monkeypatch.setattr(eng, "load_embeddings", lambda db, ids: {})
    items = [ContentFeatures(1), ContentFeatures(2)]
    assert eng._attach_embeddings(None, items) == items


def test_embeddings_attached_and_taste_search_runs(monkeypatch):
    monkeypatch.setattr(eng, "load_embeddings", lambda db, ids: {1: {"image": (1.0, 0.0), "prompt": (0.0, 1.0)}})
    seen = {}
    monkeypatch.setattr(eng, "nearest_content_ids", lambda db, taste, n: seen.setdefault("taste", taste) and [9])
    history = {1: ContentFeatures(1)}
    profile = UserProfile(interactions=(Interaction(1, "like", created_at=datetime.utcnow()),))
    with_emb, similar = eng._attach_history_embeddings(None, profile, history)
    assert with_emb[1].image_embedding == (1.0, 0.0) and with_emb[1].prompt_embedding == (0.0, 1.0)
    assert similar == [9] and set(seen["taste"]) == {"image", "prompt"}


def test_no_embedded_history_skips_similarity_search(monkeypatch):
    monkeypatch.setattr(eng, "load_embeddings", lambda db, ids: {})
    called = []
    monkeypatch.setattr(eng, "nearest_content_ids", lambda *a: called.append(1) or [])
    _, similar = eng._attach_history_embeddings(None, UserProfile(), {1: ContentFeatures(1)})
    assert similar == [] and not called
