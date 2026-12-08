"""budget_periods: clear the remainder unrounded holds left in reserved_usd

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-08 14:00:00.000000

Holds finer than 6 decimal places were added to reserved_usd in full but taken off as their
stored, rounded amount, so each one left up to $0.0000005 reserved. reserved_usd always equals
the sum of the period's held reservations, so it is recomputed from them, with each held amount
rounded to the 6 places it is read back at.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        sa.text(
            "UPDATE reservations SET amount_usd = ROUND(amount_usd, 6) "
            "WHERE amount_usd != ROUND(amount_usd, 6)"
        )
    )
    op.execute(
        sa.text(
            "UPDATE budget_periods SET reserved_usd = ("
            "SELECT ROUND(COALESCE(SUM(amount_usd), 0), 6) FROM reservations "
            "WHERE reservations.period_id = budget_periods.id AND reservations.state = 'held')"
        )
    )


def downgrade() -> None:
    # Nothing to undo: the remainder was an accounting error, not data.
    pass
