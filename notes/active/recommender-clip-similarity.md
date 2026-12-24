# CLIP image + prompt similarity recommender (issue #5)

## Design
- **Model / where it runs**: OpenAI CLIP ViT-B/32 (`openai/clip-vit-base-patch32`, 512-d) via Hugging Face
  `transformers`, run locally by the Celery worker. Free, no paid API; CPU works (~50-100 ms/item), CUDA/MPS used
  if present. `pip install torch transformers pillow` on the worker (not added to `requirements.txt`, so the API image
  stays light; the API never loads torch). `GENONAUT_EMBEDDER=hash` swaps in a fake embedder for tests/demos.
  Code: `genonaut/embeddings/`.
- **Storage**: `content_embeddings` (pgvector, `vector(512)`), one row per (content, source, kind=image|prompt,
  model), with HNSW cosine indexes per kind; the `model` column records which model made each vector. Migration
  `c1a9e5f3d7b2` (needs the `vector` extension available on the Postgres server). The table is deliberately outside
  `Base.metadata`; access is raw SQL in `genonaut/api/services/embedding_store.py`.
- **Embedding job**: Celery task `genonaut.worker.tasks.backfill_content_embeddings` embeds content lacking vectors
  (new + backlog), batch by batch. Image vectors come from the file at `content_data` when it exists on the worker;
  otherwise only the prompt is embedded. Queued per item right after generation (`embed_content_item`) and swept every 10 min by beat (`embed-backfill` in config/base.json); both skip quietly without torch or the pgvector table.
- **Taste profile**: built per request in the engine from likes / ratings / bookmarks / interactions
  (see `recommender/README.md`).
- **Blended score + candidates**: `similarity` joins the blend (weight 0.35); `load_candidates` also pulls the
  nearest public items to the taste vectors (HNSW query) next to recency and top-tag candidates.
- **Fallback**: no table/extension, no embeddings for the user or the item -> `tag-affinity-v1` scoring (queries run in
  savepoints, failures are logged and ignored).

## Comparison with `tag-affinity-v1` (synthetic)
Setup: 600 candidates in 20 visual clusters, 512-d noisy "CLIP" vectors, tags informative for only 35% of items,
60 users, 6 liked items as history, remaining cluster items held out, k=10, pure Python on a Mac.

| | precision@10 | ms / user (600 candidates) |
|---|---|---|
| `tag-affinity-v1` | 0.455 | ~54 |
| with CLIP similarity | 0.963 | ~64 |

**Caveat:** synthetic data built so embeddings carry the signal; it shows the mechanism and cost, not real-world lift.
Re-run on real interactions once content is embedded (`evaluate` in `genonaut_recommender.evaluation`). Latency
adds ~10 ms per 600 candidates; the ANN query is index-backed.

## Weight sweep (synthetic, issue #8)
`python recommender/scripts/eval_clip_similarity.py` sweeps `weight_similarity` (precision@10, 600 candidates, 60 users)
while varying how informative the tags are and how noisy the embeddings are:

| tag signal | emb noise | w=0 (v1) | 0.1 | 0.2 | 0.35 | 0.5 | 0.7 |
|---|---|---|---|---|---|---|---|
| 0% | low | 0.042 | 0.153 | 0.338 | 0.577 | 0.768 | 0.897 |
| 35% | low | 0.197 | 0.395 | 0.603 | 0.830 | 0.938 | 0.978 |
| 70% | low | 0.737 | 0.875 | 0.947 | 0.987 | 1.000 | 1.000 |
| 100% | any | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 | 1.000 |

Reading: CLIP blending never hurts here and helps most when tags are weak; the best weight rises with weaker tags.
The synthetic items have a clean visual-cluster ground truth and random (uninformative) quality/freshness, so this
favours high weights more than real data will. **Decision: keep the default at 0.35** (a middle value that already
captures most of the gain, and leaves room for tag/quality/freshness signals that matter in real data). Retune with
`python -m genonaut.embeddings.eval_real` once content is embedded and real interactions exist (written, not yet run:
needs the live DB, issue 7).

## Not done / follow-ups
- Real-data run of `eval_real` and final tuning of `weight_similarity`.
- Verified against a real CLIP model download and a live pgvector database (needs the local DB; not run here).
- Text-to-image search by free-text query.
- Embedding `content_items_auto` (blocked by the same FK limitation as recommendations).
