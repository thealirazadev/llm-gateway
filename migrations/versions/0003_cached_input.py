"""prices and requests: cached input tokens

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-06 21:10:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # Both nullable: an existing price has no cached rate and charges cached input in full, and
    # existing requests were logged before cached tokens were read.
    with op.batch_alter_table("prices", schema=None) as batch_op:
        batch_op.add_column(
            sa.Column("cached_input_usd_per_mtok", sa.Numeric(12, 6), nullable=True)
        )
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.add_column(sa.Column("cached_prompt_tokens", sa.Integer(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("requests", schema=None) as batch_op:
        batch_op.drop_column("cached_prompt_tokens")
    with op.batch_alter_table("prices", schema=None) as batch_op:
        batch_op.drop_column("cached_input_usd_per_mtok")
