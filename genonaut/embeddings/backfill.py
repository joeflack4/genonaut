"""Create CLIP embeddings for content that has none (new content and the existing backlog)."""

from __future__ import annotations

import logging
import os
from typing import Dict, Optional

from sqlalchemy.orm import Session

from genonaut.api.services.embedding_store import missing_content, upsert_embedding
from genonaut.embeddings.clip_embedder import Embedder, get_default_embedder

logger = logging.getLogger(__name__)


def backfill_embeddings(db: Session, batch_size: int = 32, after_id: int = 0,
                        embedder: Optional[Embedder] = None, only_ids=None) -> Dict[str, int]:
    """Embed up to ``batch_size`` content items missing embeddings and commit.

    Image embeddings use the item's ``content_data`` path when it points at an existing file; items whose file is
    missing keep only a prompt embedding (and are retried later). ``only_ids`` restricts it to specific content ids (used right after content is created). Call repeatedly with ``after_id=last_id`` until
    ``processed`` is 0 (the Celery task does this).

    Returns:
        ``{"last_id": cursor for the next call, "processed": n_items, "images": n, "prompts": n, "image_files_missing": n}``.
    """
    embedder = embedder or get_default_embedder()
    rows = missing_content(db, batch_size, after_id=after_id, only_ids=only_ids, model=embedder.model_id)
    stats = {"processed": len(rows), "images": 0, "prompts": 0, "image_files_missing": 0,
             "last_id": rows[-1][0] if rows else after_id}
    prompt_rows = [(r[0], r[3]) for r in rows if r[5] and r[3]]
    if prompt_rows:
        for (cid, _), vec in zip(prompt_rows, embedder.embed_texts([p for _, p in prompt_rows])):
            upsert_embedding(db, cid, "prompt", vec, model=embedder.model_id)
            stats["prompts"] += 1
    image_rows = []
    for cid, _ctype, data, _prompt, need_img, _ in rows:
        if not need_img:
            continue
        if data and os.path.isfile(data):
            image_rows.append((cid, data))
        else:
            stats["image_files_missing"] += 1
    if image_rows:
        for (cid, _), vec in zip(image_rows, embedder.embed_images([p for _, p in image_rows])):
            upsert_embedding(db, cid, "image", vec, model=embedder.model_id)
            stats["images"] += 1
    db.commit()
    logger.info("embedding backfill: %s", stats)
    return stats
