"""Reads and writes CLIP embeddings in the pgvector-backed ``content_embeddings`` table (raw SQL).

Every read degrades gracefully: if the table or the ``vector`` extension is missing (migration not applied), the
functions log and return empty results inside a savepoint, so recommendations fall back to tag-affinity-v1.
"""

from __future__ import annotations

import logging
from typing import Collection, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from genonaut.embeddings import CLIP_MODEL_ID

logger = logging.getLogger(__name__)

Vec = Tuple[float, ...]


def to_pg(vec: Sequence[float]) -> str:
    """Format a vector as a pgvector literal."""
    return "[" + ",".join(f"{float(x):.7g}" for x in vec) + "]"


def from_pg(value) -> Vec:
    """Parse a pgvector text value (``[0.1,0.2]``) into a tuple of floats."""
    if value is None:
        return ()
    if isinstance(value, str):
        value = value.strip().strip("[]")
        return tuple(float(x) for x in value.split(",")) if value else ()
    return tuple(float(x) for x in value)


def upsert_embedding(db: Session, content_id: int, kind: str, vec: Sequence[float], model: str = CLIP_MODEL_ID,
                     source: str = "regular") -> None:
    """Insert or replace one embedding (``kind`` is ``image`` or ``prompt``)."""
    db.execute(
        text(
            "INSERT INTO content_embeddings (content_id, content_source, kind, model, embedding) "
            "VALUES (:cid, :src, :kind, :model, CAST(:v AS vector)) "
            "ON CONFLICT (content_id, content_source, kind, model) DO UPDATE SET embedding = EXCLUDED.embedding, "
            "created_at = now()"
        ),
        {"cid": content_id, "src": source, "kind": kind, "model": model, "v": to_pg(vec)},
    )


def load_embeddings(db: Session, content_ids: Collection[int], model: str = CLIP_MODEL_ID
                    ) -> Dict[int, Dict[str, Vec]]:
    """Return ``{content_id: {"image": vec, "prompt": vec}}`` for the ids that have embeddings (regular content)."""
    if not content_ids:
        return {}
    out: Dict[int, Dict[str, Vec]] = {}
    try:
        with db.begin_nested():
            rows = db.execute(
                text(
                    "SELECT content_id, kind, embedding::text FROM content_embeddings "
                    "WHERE content_id = ANY(:ids) AND model = :model AND content_source = 'regular'"
                ),
                {"ids": list(content_ids), "model": model},
            ).all()
    except SQLAlchemyError as exc:
        logger.info("content_embeddings unavailable, falling back to tag scoring: %s", exc.__class__.__name__)
        return {}
    for cid, kind, emb in rows:
        out.setdefault(int(cid), {})[kind] = from_pg(emb)
    return out


def nearest_content_ids(db: Session, taste: Dict[str, Sequence[float]], limit: int, model: str = CLIP_MODEL_ID
                        ) -> List[int]:
    """Find public regular content nearest to the user's taste vectors (cosine), via the HNSW indexes.

    Runs one ANN query per modality in ``taste`` and interleaves the results, best first.
    """
    per_kind: List[List[int]] = []
    for kind, vec in taste.items():
        try:
            with db.begin_nested():
                rows = db.execute(
                    text(
                        "SELECT e.content_id FROM content_embeddings e "
                        "JOIN content_items c ON c.id = e.content_id "
                        "WHERE e.kind = :kind AND e.model = :model AND e.content_source = 'regular' "
                        "AND c.is_private IS FALSE "
                        "ORDER BY e.embedding <=> CAST(:v AS vector) LIMIT :n"
                    ),
                    {"kind": kind, "model": model, "v": to_pg(vec), "n": limit},
                ).all()
        except SQLAlchemyError as exc:
            logger.info("pgvector search unavailable: %s", exc.__class__.__name__)
            return []
        per_kind.append([int(r[0]) for r in rows])
    merged: List[int] = []
    seen = set()
    for i in range(max((len(p) for p in per_kind), default=0)):
        for ids in per_kind:
            if i < len(ids) and ids[i] not in seen:
                seen.add(ids[i])
                merged.append(ids[i])
    return merged[:limit]


def missing_content(db: Session, limit: int, after_id: int = 0, only_ids: Optional[Sequence[int]] = None, model: str = CLIP_MODEL_ID) -> List[Tuple[int, Optional[str], str, str, bool, bool]]:
    """Content items lacking an image and/or prompt embedding.

    ``after_id`` is a cursor so items whose image file is missing don't block later ones; ``only_ids`` restricts to
    specific ids.

    Returns:
        Rows of ``(id, content_type, content_data, prompt, needs_image, needs_prompt)``, oldest ids first.
    """
    only_clause = "c.id = ANY(:only)" if only_ids is not None else "TRUE"
    params = {"model": model, "n": limit, "after": after_id}
    if only_ids is not None:
        params["only"] = list(only_ids)
    sql = (
            "SELECT c.id, c.content_type, c.content_data, c.prompt, "
            "NOT EXISTS (SELECT 1 FROM content_embeddings e WHERE e.content_id = c.id AND e.kind = 'image' "
            "  AND e.model = :model AND e.content_source = 'regular') AS needs_image, "
            "NOT EXISTS (SELECT 1 FROM content_embeddings e WHERE e.content_id = c.id AND e.kind = 'prompt' "
            "  AND e.model = :model AND e.content_source = 'regular') AS needs_prompt "
            "FROM content_items c WHERE c.id > :after AND {only_clause} AND ("
            "NOT EXISTS (SELECT 1 FROM content_embeddings e WHERE e.content_id = c.id AND e.kind = 'prompt' "
            "  AND e.model = :model AND e.content_source = 'regular') "
            "OR (c.content_type = 'image' AND NOT EXISTS (SELECT 1 FROM content_embeddings e "
            "  WHERE e.content_id = c.id AND e.kind = 'image' AND e.model = :model AND e.content_source = 'regular'))) "
            "ORDER BY c.id LIMIT :n"
    ).replace("{only_clause}", only_clause)
    rows = db.execute(text(sql), params).all()
    return [(r[0], r[1], r[2], r[3], bool(r[4]) and r[1] == "image", bool(r[5])) for r in rows]
