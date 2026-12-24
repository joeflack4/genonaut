"""Add content_embeddings table with pgvector (CLIP image/prompt embeddings)

Revision ID: c1a9e5f3d7b2
Revises: b4f6d6bbfb89
Create Date: 2026-12-24 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op

revision: str = 'c1a9e5f3d7b2'
down_revision: Union[str, Sequence[str], None] = 'b4f6d6bbfb89'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Create the pgvector extension, the embeddings table and an HNSW cosine index.

    The table is deliberately not in ``Base.metadata`` (needs the ``vector`` extension); the recommender accesses it
    with raw SQL and falls back to tag scoring when it is missing.
    """
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute(
        """
        CREATE TABLE content_embeddings (
            content_id INTEGER NOT NULL,
            content_source TEXT NOT NULL DEFAULT 'regular',
            kind TEXT NOT NULL,
            model TEXT NOT NULL,
            embedding vector(512) NOT NULL,
            created_at TIMESTAMP NOT NULL DEFAULT now(),
            PRIMARY KEY (content_id, content_source, kind, model),
            CONSTRAINT ck_content_embeddings_kind CHECK (kind IN ('image', 'prompt'))
        )
        """
    )
    op.execute(
        "CREATE INDEX ix_content_embeddings_image_hnsw ON content_embeddings "
        "USING hnsw (embedding vector_cosine_ops) WHERE kind = 'image'"
    )
    op.execute(
        "CREATE INDEX ix_content_embeddings_prompt_hnsw ON content_embeddings "
        "USING hnsw (embedding vector_cosine_ops) WHERE kind = 'prompt'"
    )


def downgrade() -> None:
    """Drop the embeddings table (the vector extension is left installed)."""
    op.execute("DROP TABLE IF EXISTS content_embeddings")
