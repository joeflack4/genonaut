# Tag-affinity recommender (v1)

Replaces the placeholder scoring (baseline + content-type boost + random) in
`genonaut/api/services/recommendation_service.py` with a real content/tag-based recommender.

## Design
- Engine lives in its own subproject: `recommender/` (package `genonaut_recommender`, zero runtime deps).
  See `recommender/README.md` for the algorithm and tuning knobs.
- DB -> engine adapter: `genonaut/api/services/recommendation_engine.py`. Loads favorites, tag ratings,
  interactions, bookmarks (as "bookmark" interactions), candidate pool, content tags and tag parents.
- Candidate pool: 300 most recent public `content_items` + up to 300 public items carrying the user's top
  affinity tags. Only regular content (the `recommendations.content_item_id` FK points at `content_items`).
- `POST /api/v1/recommendations/generate` now returns existing unserved recs first and tops up with newly
  generated ones (skipping content already in the unserved set). Previously it never generated anything.
- Each stored recommendation's `rec_metadata` holds `engine`, `components`, `top_tags`, `cold_start`.

## Tasks
- [x] Subproject scaffold (pyproject, README, src layout)
- [x] Tag affinity from favorites, tag ratings, interactions (time decayed, tanh squashed)
- [x] Candidate scoring: tag match (+ parent-tag propagation), quality, content-type preference, freshness
- [x] Cold-start fallback (quality + freshness)
- [x] Engine unit tests (`make test-recommender`)
- [x] Adapter + service wiring, DB tests (`test/api/db/test_recommendation_engine_db.py`)
- [x] Install wiring: `make install`, Dockerfile, README
- [ ] Diversity re-ranking (MMR) so one tag doesn't dominate a list
- [ ] Recommend `content_items_auto` (needs FK/schema change on `recommendations`)
- [x] Offline evaluation harness (precision@k on held-out interactions): `genonaut_recommender.evaluation`; real-data run still open (see `recommender-clip-similarity.md`)
- [ ] Collaborative signal (similar users)
- [ ] Periodic generation via Celery Beat instead of on-request only

## Known pre-existing test failures (not caused by this work)
Seen in a fresh cloud env; also fail on main without these changes:
- `test/api/unit/test_config.py::TestConfigLoadOrderPrecedence` (4 tests)
- `test/api/db/test_repositories.py::TestUserRepository::test_get_admin_user_by_username`
- `test/db/integration/test_content_cascade_deletion.py::test_content_deletion_nulls_generation_jobs`
