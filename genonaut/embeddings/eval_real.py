"""Evaluate CLIP blending vs tag-affinity-v1 on real interactions (needs a database with embedded content).

Usage (DB credentials come from the normal app config, as for the API)::

    python -m genonaut.embeddings.eval_real --k 10 --max-users 200

For each user with enough history, the earliest 70% of their interactions form the profile and the positive ones in
the last 30% are held out. Candidates are the public content pool (recent items plus all items interacted with by
the evaluated users). Prints precision@k and ms/user for ``weight_similarity`` in a small sweep. Not yet run against
live data (see issue 7).
"""

from __future__ import annotations

import argparse
from collections import defaultdict

from sqlalchemy import desc

from genonaut.api.dependencies import get_database_session
from genonaut.api.services.recommendation_engine import (
    RECENT_CANDIDATE_POOL,
    _attach_embeddings,
    _load_content_tags,
    _to_features,
)
from genonaut.db.schema import ContentItem, UserInteraction
from genonaut_recommender import Interaction, ScoringConfig
from genonaut_recommender.evaluation import evaluate, temporal_split_case

WEIGHTS = (0.0, 0.2, 0.35, 0.5)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--k", type=int, default=10)
    parser.add_argument("--max-users", type=int, default=200)
    args = parser.parse_args()

    db = next(get_database_session())
    try:
        rows = (
            db.query(UserInteraction)
            .filter(UserInteraction.content_item_id.isnot(None))
            .order_by(UserInteraction.user_id, UserInteraction.created_at)
            .all()
        )
        per_user = defaultdict(list)
        for r in rows:
            per_user[r.user_id].append(
                Interaction(r.content_item_id, r.interaction_type, r.rating, r.created_at)
            )
        ids = {i.content_id for lst in per_user.values() for i in lst}
        recent = db.query(ContentItem.id).filter(ContentItem.is_private.is_(False)).order_by(
            desc(ContentItem.created_at)).limit(RECENT_CANDIDATE_POOL)
        ids |= {cid for (cid,) in recent}
        content = db.query(ContentItem).filter(ContentItem.id.in_(list(ids))).all()
        items = _attach_embeddings(db, list(_to_features(content, _load_content_tags(db, ids)).values()))
        by_id = {i.content_id: i for i in items}
        cases = [c for c in (temporal_split_case(v, by_id) for v in per_user.values()) if c][: args.max_users]
        embedded = sum(1 for i in items if i.image_embedding or i.prompt_embedding)
        print(f"{len(cases)} evaluable users, {len(items)} candidates ({embedded} with embeddings), k={args.k}")
        for w in WEIGHTS:
            res = evaluate(cases, items, ScoringConfig(weight_similarity=w), k=args.k)
            print(f"weight_similarity={w}: precision@{args.k}={res['precision_at_k']:.3f}  {res['ms_per_user']:.1f} ms/user")
    finally:
        db.close()


if __name__ == "__main__":
    main()
