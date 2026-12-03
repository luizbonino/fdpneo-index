"""What DCAT sources keep (TASKS 12.4).

``index_entry.source_keep`` holds a source's own rules; ``source_document.
selection`` the key of the rules a document was read with, so a change of
rules reads it again.

Revision ID: 0024
Revises: 0023
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0024"
down_revision: str | None = "0023"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = postgresql.JSONB().with_variant(sa.JSON(), "sqlite")


def upgrade() -> None:
    op.add_column("index_entry", sa.Column("source_keep", _JSON, nullable=True))
    op.add_column("source_document", sa.Column("selection", sa.String(32), nullable=True))


def downgrade() -> None:
    op.drop_column("source_document", "selection")
    op.drop_column("index_entry", "source_keep")
