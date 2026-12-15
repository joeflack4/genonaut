"""Database tests for the tag-affinity recommender wiring (PostgreSQL).

These exercise ``genonaut.api.services.recommendation_engine`` (DB -> engine adapter) and the
``RecommendationService`` generation methods against the real test database.
"""

from datetime import datetime, timedelta

import pytest

from genonaut.api.exceptions import ValidationError
from genonaut.api.services.recommendation_engine import load_engine_inputs, rank_for_user
from genonaut.api.services.recommendation_service import RecommendationService
from uuid import UUID, uuid5

from genonaut.api.utils.tag_identifiers import TAG_UUID_NAMESPACE
from genonaut.db.schema import (
    Bookmark,
    ContentItem,
    Recommendation,
    Tag,
    TagParent,
    TagRating,
    User,
    UserInteraction,
)
from test.conftest import sync_content_tags_for_tests
from test.db.postgres_fixtures import postgres_session  # noqa: F401

FAV = "rec-engine-test-fav"
LOVED = "rec-engine-test-loved"
HATED = "rec-engine-test-hated"
LIKED = "rec-engine-test-liked"
PARENT = "rec-engine-test-parent"
CHILD = "rec-engine-test-child"


def tag_uuid(slug: str) -> UUID:
    """UUID that sync_content_tags_for_tests assigns to a test tag slug not in the hierarchy."""
    return uuid5(TAG_UUID_NAMESPACE, slug)


@pytest.fixture
def db(postgres_session):  # noqa: F811
    """Alias for the rolled-back PostgreSQL test session."""
    return postgres_session


def make_user(db, name: str, **kwargs) -> User:
    """Create and return a user."""
    user = User(username=name, email=f"{name}@example.com", **kwargs)
    db.add(user)
    db.commit()
    db.refresh(user)
    return user


def make_content(db, creator: User, title: str, tags, *, private: bool = False, quality: float = 0.5) -> ContentItem:
    """Create a public content item with the given tag slugs."""
    item = ContentItem(
        title=title,
        content_type="image",
        content_data="data",
        creator_id=creator.id,
        prompt="prompt",
        quality_score=quality,
        is_private=private,
    )
    db.add(item)
    db.commit()
    db.refresh(item)
    sync_content_tags_for_tests(db, item.id, "regular", list(tags))
    db.commit()
    return item


@pytest.fixture
def world(db):
    """A creator, a target user with preference signals, and a handful of tagged items."""
    creator = make_user(db, "rec_engine_creator")
    items = {
        "fav": make_content(db, creator, "fav item", [FAV]),
        "loved": make_content(db, creator, "loved item", [LOVED]),
        "hated": make_content(db, creator, "hated item", [HATED]),
        "liked_similar": make_content(db, creator, "similar to liked", [LIKED]),
        "liked_seen": make_content(db, creator, "already liked", [LIKED]),
        "child": make_content(db, creator, "child-tag item", [CHILD]),
        "private_fav": make_content(db, creator, "private fav", [FAV], private=True),
    }
    db.add(Tag(id=tag_uuid(PARENT), name=PARENT, tag_metadata={}))
    db.flush()
    db.execute(TagParent.__table__.insert().values(tag_id=tag_uuid(CHILD), parent_id=tag_uuid(PARENT)))

    user = make_user(
        db,
        "rec_engine_user",
        favorite_tag_ids=[str(tag_uuid(FAV)), str(tag_uuid(PARENT))],
    )
    db.add_all([
        TagRating(user_id=user.id, tag_id=tag_uuid(LOVED), rating=5.0),
        TagRating(user_id=user.id, tag_id=tag_uuid(HATED), rating=1.0),
        UserInteraction(
            user_id=user.id,
            content_item_id=items["liked_seen"].id,
            interaction_type="like",
            created_at=datetime.utcnow() - timedelta(days=1),
        ),
    ])
    db.commit()
    return {"user": user, "creator": creator, "items": items}


class TestEngineAdapter:
    def test_load_engine_inputs(self, db, world):
        inputs = load_engine_inputs(db, world["user"])
        profile = inputs.profile
        assert str(tag_uuid(FAV)) in profile.favorite_tag_ids
        assert profile.tag_ratings[str(tag_uuid(HATED))] == 1.0
        assert [i.interaction_type for i in profile.interactions] == ["like"]
        assert world["items"]["liked_seen"].id in inputs.history_items

        candidate_ids = {c.content_id for c in inputs.candidates}
        assert world["items"]["fav"].id in candidate_ids
        assert world["items"]["private_fav"].id not in candidate_ids
        assert inputs.tag_parents[str(tag_uuid(CHILD))] == [str(tag_uuid(PARENT))]

    def test_bookmarks_count_as_interactions(self, db, world):
        db.add(Bookmark(
            user_id=world["user"].id,
            content_id=world["items"]["loved"].id,
            content_source_type="items",
        ))
        db.commit()
        inputs = load_engine_inputs(db, world["user"])
        types = sorted(i.interaction_type for i in inputs.profile.interactions)
        assert types == ["bookmark", "like"]

    def test_ranking_reflects_preferences(self, db, world):
        items = world["items"]
        ranked = rank_for_user(db, world["user"], limit=1000)
        order = [r.content_id for r in ranked]

        # Seen and private content are excluded
        assert items["liked_seen"].id not in order
        assert items["private_fav"].id not in order

        position = {cid: idx for idx, cid in enumerate(order)}
        # Explicit favorites and 5-star tags outrank the 1-star tag
        assert position[items["fav"].id] < position[items["hated"].id]
        assert position[items["loved"].id] < position[items["hated"].id]
        # Liking an item lifts other items with the same tag above the hated one
        assert position[items["liked_similar"].id] < position[items["hated"].id]
        # Favorite parent tag lifts the child-tagged item
        child = next(r for r in ranked if r.content_id == items["child"].id)
        assert child.components["tag"] > 0.5
        # The disliked-tag item scores below neutral on tags
        hated = next(r for r in ranked if r.content_id == items["hated"].id)
        assert hated.components["tag"] < 0.5


class TestRecommendationServiceGeneration:
    def test_generate_for_user_persists_explained_recommendations(self, db, world):
        service = RecommendationService(db)
        recs = service.generate_recommendations_for_user(world["user"].id, algorithm_version="tag-affinity-v1", limit=3)
        assert len(recs) == 3
        assert all(r.user_id == world["user"].id for r in recs)
        assert all(0.0 <= r.recommendation_score <= 1.0 for r in recs)
        scores = [r.recommendation_score for r in recs]
        assert scores == sorted(scores, reverse=True)
        meta = recs[0].rec_metadata
        assert meta["engine"] == "tag-affinity-v1"
        assert set(meta["components"]) == {"tag", "quality", "content_type", "freshness"}
        assert world["items"]["liked_seen"].id not in {r.content_item_id for r in recs}

    def test_generate_tops_up_existing_unserved(self, db, world):
        service = RecommendationService(db)
        existing = Recommendation(
            user_id=world["user"].id,
            content_item_id=world["items"]["fav"].id,
            recommendation_score=0.9,
            algorithm_version="old",
        )
        db.add(existing)
        db.commit()

        recs = service.generate_recommendations(world["user"].id, algorithm_version="tag-affinity-v1", limit=4)
        assert len(recs) == 4
        content_ids = [r.content_item_id for r in recs]
        assert content_ids.count(world["items"]["fav"].id) == 1  # no duplicate of the existing one
        assert recs[0].id == existing.id

        # Asking again returns the stored unserved set instead of generating more
        again = service.generate_recommendations(world["user"].id, algorithm_version="tag-affinity-v1", limit=4)
        assert {r.id for r in again} == {r.id for r in recs}

    def test_cold_start_user_still_gets_recommendations(self, db, world):
        newbie = make_user(db, "rec_engine_newbie")
        recs = RecommendationService(db).generate_recommendations_for_user(newbie.id, "tag-affinity-v1", limit=2)
        assert len(recs) == 2
        assert all(r.rec_metadata["cold_start"] for r in recs)

    def test_inactive_user_rejected(self, db, world):
        inactive = make_user(db, "rec_engine_inactive", is_active=False)
        with pytest.raises(ValidationError):
            RecommendationService(db).generate_recommendations_for_user(inactive.id, "tag-affinity-v1", limit=2)
