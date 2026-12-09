"""Indexes of indexes (TASKS 16.4, 16.5).

``index_entry.direct`` (registered with this index itself) and
``through_uuid`` (the child index its copies come from);
``harvested_node.derived_from`` (the child's record of a copy);
``child_index`` (a child index as its last reading left it) and
``index_membership`` (which index lists an entry, and how deep).

Revision ID: 0025
Revises: 0024
Create Date: 2026-12-08
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0025"
down_revision: str | None = "0024"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = postgresql.JSONB().with_variant(sa.JSON(), "sqlite")


def upgrade() -> None:
    op.add_column(
        "index_entry",
        sa.Column("direct", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.add_column(
        "index_entry",
        sa.Column(
            "through_uuid",
            sa.Uuid(),
            sa.ForeignKey("index_entry.uuid", ondelete="SET NULL"),
            nullable=True,
        ),
    )
    op.create_index("ix_index_entry_through_uuid", "index_entry", ["through_uuid"])
    op.add_column("harvested_node", sa.Column("derived_from", sa.String(2048), nullable=True))
    op.create_table(
        "child_index",
        sa.Column(
            "entry_uuid",
            sa.Uuid(),
            sa.ForeignKey("index_entry.uuid", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("iri", sa.String(2048), nullable=False),
        sa.Column("directory", sa.String(2048), nullable=False),
        sa.Column("feed", sa.String(2048), nullable=True),
        sa.Column("harvest_directly", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("indexes", _JSON, nullable=False),
        sa.Column("members", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("dropped", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("read_since", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_full_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reads_since_full", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("full_needed", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("reading_full", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_table(
        "index_membership",
        sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
        sa.Column(
            "member_uuid",
            sa.Uuid(),
            sa.ForeignKey("index_entry.uuid", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "child_uuid",
            sa.Uuid(),
            sa.ForeignKey("index_entry.uuid", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("index_iri", sa.String(2048), nullable=False),
        sa.Column("depth", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=True),
        sa.Column("record_iri", sa.String(2048), nullable=True),
        sa.Column("fetched_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "member_uuid", "child_uuid", "index_iri", name="uq_index_membership_member_path"
        ),
    )
    op.create_index("ix_index_membership_index_iri", "index_membership", ["index_iri"])
    op.create_index("ix_index_membership_child_uuid", "index_membership", ["child_uuid"])


def downgrade() -> None:
    # Before 0025 there are no child indexes and no copies: older code would check an
    # index as an FDP and walk its copies' entries as FDPs it reads itself. They go,
    # with what hangs off them. An FDP a child listed but the index read itself
    # (through_uuid empty) stays, as an ordinary entry.
    op.execute(
        "DELETE FROM index_event WHERE related_to IN"
        " (SELECT uuid FROM index_entry WHERE kind = 'index' OR through_uuid IS NOT NULL)"
    )
    op.execute("DELETE FROM index_entry WHERE kind = 'index' OR through_uuid IS NOT NULL")
    op.drop_index("ix_index_membership_child_uuid", "index_membership")
    op.drop_index("ix_index_membership_index_iri", "index_membership")
    op.drop_table("index_membership")
    op.drop_table("child_index")
    op.drop_column("harvested_node", "derived_from")
    op.drop_index("ix_index_entry_through_uuid", "index_entry")
    op.drop_column("index_entry", "through_uuid")
    op.drop_column("index_entry", "direct")
