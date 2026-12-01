"""cache entries: context hash for semantic matching

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-30 20:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Existing entries keep a null context hash: they still serve exact matches, whose prompt
    # hash already covers every sampling parameter, but never a semantic one.
    with op.batch_alter_table("cache_entries", schema=None) as batch_op:
        batch_op.add_column(sa.Column("context_hash", sa.String(length=64), nullable=True))
        batch_op.create_index(
            "ix_cache_entries_semantic_scan",
            ["key_id", "model", "context_hash", "created_at"],
            unique=False,
        )


def downgrade() -> None:
    with op.batch_alter_table("cache_entries", schema=None) as batch_op:
        batch_op.drop_index("ix_cache_entries_semantic_scan")
        batch_op.drop_column("context_hash")
