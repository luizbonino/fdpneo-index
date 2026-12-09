"""A child's FDP leaves only after several readings without it (TASKS 16.5).

``index_membership.missed`` counts the child's readings in a row that no longer
listed the entry; one short or empty answer from a child removes nothing.

Revision ID: 0026
Revises: 0025
Create Date: 2026-12-09
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0026"
down_revision: str | None = "0025"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "index_membership",
        sa.Column("missed", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade() -> None:
    op.drop_column("index_membership", "missed")
