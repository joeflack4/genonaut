"""Adapter between the Genonaut database and the ``genonaut_recommender`` engine.

The engine (in the ``recommender/`` subproject) is pure Python and works on plain dataclasses. This module loads the
rows it needs (favorite tags, tag ratings, interactions, bookmarks, candidate content, content tags, tag parents) and
converts them into engine types.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime
from dataclasses import dataclass, replace
from typing import Collection, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple
from uuid import UUID

from sqlalchemy import desc, func
from sqlalchemy.orm import Session

from genonaut.db.schema import (
    Bookmark,
    ContentItem,
    ContentItemAuto,
    ContentTag,
    TagParent,
    TagRating,
    User,
    UserInteraction,
)
from genonaut.api.services.embedding_store import load_embeddings, nearest_content_ids
from genonaut_recommender import (
    ContentFeatures,
    Interaction,
    ScoredContent,
    ScoringConfig,
    UserProfile,
    build_taste_vectors,
    rank_content,
)

# Pool-size limits keep generation fast on large tables
MAX_HISTORY_INTERACTIONS = 1000
MAX_HISTORY_BOOKMARKS = 500
SIMILARITY_CANDIDATE_POOL = 200
RECENT_CANDIDATE_POOL = 300
TAG_CANDIDATE_POOL = 300
TOP_AFFINITY_TAGS_FOR_POOL = 20


@dataclass(frozen=True)
class EngineInputs:
    """Everything the engine needs for one user, loaded from the DB.

    Attributes:
        profile: The user's profile (favorites, tag ratings, interactions incl. bookmarks).
        history_items: Features of items the user interacted with or bookmarked.
        candidates: Candidate content items (public, regular content only).
        tag_parents: Direct parents for every tag seen on candidates.
    """

    profile: UserProfile
    history_items: Mapping[int, ContentFeatures]
    candidates: Sequence[ContentFeatures]
    tag_parents: Mapping[str, Sequence[str]]


def _load_content_tags(db: Session, content_ids: Collection[int]) -> Dict[int, Tuple[str, ...]]:
    """Return tag ids (as strings) per content id.

    Content ids are globally unique across regular and auto content (shared sequence), so the source column is not
    needed to disambiguate.

    Args:
        db: Session.
        content_ids: Content ids to look up.

    Returns:
        Mapping of content id to tuple of tag id strings.
    """
    if not content_ids:
        return {}
    tags: Dict[int, List[str]] = defaultdict(list)
    rows = db.query(ContentTag.content_id, ContentTag.tag_id).filter(ContentTag.content_id.in_(list(content_ids)))
    for content_id, tag_id in rows:
        tags[int(content_id)].append(str(tag_id))
    return {cid: tuple(sorted(tag_list)) for cid, tag_list in tags.items()}


def _to_features(rows: Iterable, tags_by_id: Mapping[int, Tuple[str, ...]]) -> Dict[int, ContentFeatures]:
    """Convert content ORM rows to ContentFeatures.

    Args:
        rows: ContentItem / ContentItemAuto rows.
        tags_by_id: Tags per content id.

    Returns:
        Mapping of content id to ContentFeatures.
    """
    return {
        row.id: ContentFeatures(
            content_id=row.id,
            tag_ids=tags_by_id.get(row.id, ()),
            content_type=row.content_type,
            quality_score=row.quality_score,
            created_at=row.created_at,
        )
        for row in rows
    }


def load_user_profile(db: Session, user: User) -> Tuple[UserProfile, Set[int]]:
    """Load a user's favorites, tag ratings, interactions and bookmarks.

    Bookmarks are treated as "bookmark" interactions.

    Args:
        db: Session.
        user: The user.

    Returns:
        (profile, ids of content the user interacted with or bookmarked).
    """
    favorites = tuple(str(tag_id) for tag_id in (user.favorite_tag_ids or []))

    # Explicit tag ratings
    ratings = {
        str(tag_id): float(rating)
        for tag_id, rating in db.query(TagRating.tag_id, TagRating.rating).filter(TagRating.user_id == user.id)
    }

    # Most recent interactions with content that still exists
    interaction_rows = (
        db.query(UserInteraction)
        .filter(UserInteraction.user_id == user.id, UserInteraction.content_item_id.isnot(None))
        .order_by(desc(UserInteraction.created_at))
        .limit(MAX_HISTORY_INTERACTIONS)
        .all()
    )
    interactions: List[Interaction] = [
        Interaction(
            content_id=row.content_item_id,
            interaction_type=row.interaction_type,
            rating=row.rating,
            created_at=row.created_at,
        )
        for row in interaction_rows
    ]

    # Active bookmarks count as strong positive interactions
    bookmark_rows = (
        db.query(Bookmark.content_id, Bookmark.created_at)
        .filter(Bookmark.user_id == user.id, Bookmark.deleted_at.is_(None))
        .order_by(desc(Bookmark.created_at))
        .limit(MAX_HISTORY_BOOKMARKS)
        .all()
    )
    interactions.extend(
        Interaction(content_id=int(content_id), interaction_type="bookmark", created_at=created_at)
        for content_id, created_at in bookmark_rows
    )

    seen = {i.content_id for i in interactions}
    profile = UserProfile(favorite_tag_ids=favorites, tag_ratings=ratings, interactions=tuple(interactions))
    return profile, seen


def load_history_items(db: Session, content_ids: Collection[int]) -> Dict[int, ContentFeatures]:
    """Load features for content the user has interacted with (regular and auto).

    Args:
        db: Session.
        content_ids: Ids to load.

    Returns:
        Mapping of content id to ContentFeatures.
    """
    if not content_ids:
        return {}
    ids = list(content_ids)
    tags = _load_content_tags(db, ids)
    items = _to_features(db.query(ContentItem).filter(ContentItem.id.in_(ids)), tags)
    items.update(_to_features(db.query(ContentItemAuto).filter(ContentItemAuto.id.in_(ids)), tags))
    return items


def top_affinity_tags(profile: UserProfile, history_items: Mapping[int, ContentFeatures], limit: int) -> List[str]:
    """Pick the tags most likely to matter for candidate retrieval.

    Uses favorites, tags rated above neutral, and tags of positively-signalled history items, ordered by a rough
    count of how often they show up.

    Args:
        profile: The user's profile.
        history_items: Features of interacted items.
        limit: Max tags to return.

    Returns:
        Tag id strings, most relevant first.
    """
    weight: Dict[str, float] = defaultdict(float)
    for tag in profile.favorite_tag_ids:
        weight[str(tag)] += 3.0
    for tag, rating in profile.tag_ratings.items():
        if rating > 3:
            weight[str(tag)] += rating - 3
    for interaction in profile.interactions:
        if interaction.interaction_type.lower() in {"dislike", "hide", "report", "skip"}:
            continue
        if interaction.rating is not None and interaction.rating <= 3:
            continue
        item = history_items.get(interaction.content_id)
        for tag in item.tag_ids if item else ():
            weight[str(tag)] += 1.0
    ranked = sorted(weight.items(), key=lambda pair: (-pair[1], pair[0]))
    return [tag for tag, _ in ranked[:limit]]


def load_candidates(
    db: Session, preferred_tags: Sequence[str], similar_ids: Sequence[int] = ()
) -> List[ContentFeatures]:
    """Build the candidate pool: recent public content plus public content carrying the user's top tags.

    Only regular ``content_items`` are candidates, because ``recommendations.content_item_id`` references that table.

    Args:
        db: Session.
        preferred_tags: Tag ids to pull extra candidates for.
        similar_ids: Content ids found by CLIP nearest-neighbour search on the user's taste vectors.

    Returns:
        Candidate ContentFeatures (unique by id).
    """
    public = ContentItem.is_private.is_(False)
    rows = {
        row.id: row
        for row in db.query(ContentItem).filter(public).order_by(desc(ContentItem.created_at)).limit(RECENT_CANDIDATE_POOL)
    }

    # Tag-driven retrieval so relevant older content still gets a chance
    if preferred_tags:
        tag_uuids = [UUID(t) for t in preferred_tags if _is_uuid(t)]
        if tag_uuids:
            matching_ids = (
                db.query(ContentTag.content_id)
                .filter(ContentTag.tag_id.in_(tag_uuids), ContentTag.content_source == "regular")
                .group_by(ContentTag.content_id)
                .order_by(desc(func.count(ContentTag.tag_id)), desc(ContentTag.content_id))
                .limit(TAG_CANDIDATE_POOL)
            )
            ids = [int(cid) for (cid,) in matching_ids if int(cid) not in rows]
            if ids:
                for row in db.query(ContentItem).filter(ContentItem.id.in_(ids), public):
                    rows[row.id] = row

    # Similarity-driven retrieval: items that look / read like what the user liked, whatever their tags
    extra = [int(cid) for cid in similar_ids if int(cid) not in rows]
    if extra:
        for row in db.query(ContentItem).filter(ContentItem.id.in_(extra), public):
            rows[row.id] = row

    tags = _load_content_tags(db, list(rows))
    return list(_to_features(rows.values(), tags).values())


def load_tag_parents(db: Session, tag_ids: Collection[str]) -> Dict[str, List[str]]:
    """Return direct parents for the given tags.

    Args:
        db: Session.
        tag_ids: Tag id strings.

    Returns:
        Mapping of tag id string to list of parent tag id strings.
    """
    tag_uuids = [UUID(t) for t in tag_ids if _is_uuid(t)]
    if not tag_uuids:
        return {}
    parents: Dict[str, List[str]] = defaultdict(list)
    for tag_id, parent_id in db.query(TagParent.tag_id, TagParent.parent_id).filter(TagParent.tag_id.in_(tag_uuids)):
        parents[str(tag_id)].append(str(parent_id))
    return dict(parents)


def _is_uuid(value: str) -> bool:
    """Return True if ``value`` parses as a UUID.

    Args:
        value: String to check.

    Returns:
        Whether it is a valid UUID.
    """
    try:
        UUID(str(value))
        return True
    except (ValueError, TypeError):
        return False


def _with_embeddings(item: ContentFeatures, embs: Mapping[str, Sequence[float]]) -> ContentFeatures:
    """Return ``item`` with its image/prompt embeddings set (unchanged if it has none)."""
    if not embs:
        return item
    return replace(item, image_embedding=tuple(embs["image"]) if "image" in embs else None,
                   prompt_embedding=tuple(embs["prompt"]) if "prompt" in embs else None)


def _attach_embeddings(db: Session, items: Sequence[ContentFeatures]) -> List[ContentFeatures]:
    """Attach stored CLIP embeddings to candidates (those without any keep tag-only scoring)."""
    embeddings = load_embeddings(db, [i.content_id for i in items])
    return [_with_embeddings(i, embeddings.get(i.content_id, {})) for i in items]


def _attach_history_embeddings(
    db: Session, profile: UserProfile, history: Mapping[int, ContentFeatures]
) -> Tuple[Dict[int, ContentFeatures], List[int]]:
    """Attach embeddings to history items and find content nearest to the user's taste vectors.

    Returns:
        (history with embeddings, ids of similar public content; empty when the user has no embedded history).
    """
    embeddings = load_embeddings(db, list(history))
    with_emb = {cid: _with_embeddings(item, embeddings.get(cid, {})) for cid, item in history.items()}
    if not embeddings:
        return with_emb, []
    taste = build_taste_vectors(profile, with_emb, ScoringConfig(), datetime.utcnow())
    similar = nearest_content_ids(db, taste, SIMILARITY_CANDIDATE_POOL) if taste else []
    return with_emb, similar


def load_engine_inputs(db: Session, user: User) -> EngineInputs:
    """Load all engine inputs for a user.

    Args:
        db: Session.
        user: The user.

    Returns:
        EngineInputs.
    """
    profile, seen_ids = load_user_profile(db, user)
    history = load_history_items(db, seen_ids)
    history, similar_ids = _attach_history_embeddings(db, profile, history)
    candidates = load_candidates(db, top_affinity_tags(profile, history, TOP_AFFINITY_TAGS_FOR_POOL), similar_ids)
    candidates = _attach_embeddings(db, candidates)
    candidate_tags = {tag for c in candidates for tag in c.tag_ids}
    return EngineInputs(
        profile=profile,
        history_items=history,
        candidates=candidates,
        tag_parents=load_tag_parents(db, candidate_tags),
    )


def rank_for_user(
    db: Session,
    user: User,
    limit: int,
    exclude_content_ids: Collection[int] = (),
    config: Optional[ScoringConfig] = None,
) -> List[ScoredContent]:
    """Load inputs and rank candidate content for a user.

    Args:
        db: Session.
        user: The user.
        limit: Max results.
        exclude_content_ids: Content to skip (e.g. already recommended and unserved).
        config: Optional scoring config.

    Returns:
        Ranked ScoredContent, best first.
    """
    inputs = load_engine_inputs(db, user)
    return rank_content(
        inputs.profile,
        inputs.candidates,
        inputs.history_items,
        config=config,
        limit=limit,
        exclude_content_ids=exclude_content_ids,
        tag_parents=inputs.tag_parents,
    )
