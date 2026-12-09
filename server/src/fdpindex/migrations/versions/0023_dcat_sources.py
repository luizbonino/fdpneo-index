"""Plain DCAT sources (TASKS 12.2, 12.3).

``index_entry.kind`` tells an FDP (``fdp``, every entry so far) from a DCAT
source (``dcat``); ``source_document`` keeps each document of a DCAT source
as the last read left it, for conditional requests and reuse.

Revision ID: 0023
Revises: 0022
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0023"
down_revision: str | None = "0022"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = postgresql.JSONB().with_variant(sa.JSON(), "sqlite")


def upgrade() -> None:
    op.add_column(
        "index_entry",
        sa.Column("kind", sa.String(8), nullable=False, server_default="fdp"),
    )
    op.create_table(
        "source_document",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "entry_uuid",
            sa.Uuid(),
            sa.ForeignKey("index_entry.uuid", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("url", sa.String(2048), nullable=False),
        sa.Column("etag", sa.String(512), nullable=True),
        sa.Column("last_modified", sa.String(64), nullable=True),
        sa.Column("content_hash", sa.String(64), nullable=False),
        sa.Column("resources", _JSON, nullable=False),
        sa.Column("links", _JSON, nullable=False),
        sa.Column("next_pages", _JSON, nullable=False),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("entry_uuid", "url", name="uq_source_document_entry_url"),
    )


def downgrade() -> None:
    # Before 0023 every entry is an FDP: a DCAT source would be checked and walked as
    # one. They go, with their events (what else hangs off an entry cascades).
    op.execute(
        "DELETE FROM index_event WHERE related_to IN"
        " (SELECT uuid FROM index_entry WHERE kind = 'dcat')"
    )
    op.execute("DELETE FROM index_entry WHERE kind = 'dcat'")
    op.drop_table("source_document")
    op.drop_column("index_entry", "kind")
