"""prices and requests: prompt cache writes

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-08 12:00:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Both nullable: an existing price has no write rate and charges cache writes at the input
    # rate, and existing requests were logged before cache writes were read.
    with op.batch_alter_table("prices", schema=None) as batch_op:
        batch_op.add_column(sa.Column("cache_write_usd_per_mtok", sa.Numeric(12, 6), nullable=True))
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.add_column(sa.Column("cache_write_prompt_tokens", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.drop_column("cache_write_prompt_tokens")
    with op.batch_alter_table("prices", schema=None) as batch_op:
        batch_op.drop_column("cache_write_usd_per_mtok")
