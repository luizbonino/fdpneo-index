"""Persistent model: entries, events, settings, webhooks, harvested nodes, search rows.

Names and values follow the reference implementation's tables
(``index_entry``, ``index_event``, ``index_settings``, ``index_webhook``), so
the importer (TASKS 3.4) maps them one to one.
"""

from __future__ import annotations

import enum
from datetime import date, datetime
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    Date,
    Enum as SAEnum,
    Float,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import TSVECTOR
from sqlalchemy.orm import Mapped, mapped_column, relationship, validates

from fdpindex.db import AwareDateTime, Base, JsonType, utcnow
from fdpindex.urls import url_key


class EntryState(enum.StrEnum):
    """Stored state. The API derives ACTIVE / INACTIVE from ``Valid`` and the retrieval age."""

    UNKNOWN = "Unknown"
    VALID = "Valid"
    UNREACHABLE = "Unreachable"
    INVALID = "Invalid"


class EntryPermit(enum.StrEnum):
    PENDING = "PENDING"
    ACCEPTED = "ACCEPTED"
    REJECTED = "REJECTED"


class EventType(enum.StrEnum):
    ADMIN_TRIGGER = "AdminTrigger"
    METADATA_RETRIEVAL = "MetadataRetrieval"
    WEBHOOK_TRIGGER = "WebhookTrigger"
    INCOMING_PING = "IncomingPing"
    WEBHOOK_PING = "WebhookPing"
    HEALTH_CHECK = "HealthCheck"  # addition: scheduled liveness check (ADR-0004)
    HARVEST = "Harvest"  # addition: a harvest of an entry's metadata tree (TASKS 1.15)
    EXPIRY = "Expiry"  # addition: the expiry policy marked an entry (TASKS 4.6)
    REGISTRATION = "Registration"  # addition: self-service or admin registration (TASKS 4.9)


class WebhookEvent(enum.StrEnum):
    NEW_ENTRY = "NewEntry"
    INCOMING_PING = "IncomingPing"
    ENTRY_VALID = "EntryValid"
    ENTRY_INVALID = "EntryInvalid"
    ENTRY_UNREACHABLE = "EntryUnreachable"
    ADMIN_TRIGGER = "AdminTrigger"
    WEBHOOK_PING = "WebhookPing"
    # additions
    ENTRY_EXPIRED = "EntryExpired"


def _enum(cls: type[enum.StrEnum], name: str) -> SAEnum:
    # Stored as plain strings (no PostgreSQL enum type), so adding a value is not a migration.
    return SAEnum(cls, name=name, native_enum=False, length=32, values_callable=_values)


def _values(cls: type[enum.StrEnum]) -> list[str]:
    return [member.value for member in cls]


class IndexEntry(Base):
    __tablename__ = "index_entry"

    uuid: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    client_url: Mapped[str] = mapped_column(String(2048), unique=True, nullable=False)
    # Under which entries count as one FDP (fdpindex.urls): set with client_url.
    url_key: Mapped[str] = mapped_column(String(2048), nullable=False)
    state: Mapped[EntryState] = mapped_column(
        _enum(EntryState, "entry_state"), nullable=False, default=EntryState.UNKNOWN
    )
    permit: Mapped[EntryPermit] = mapped_column(
        _enum(EntryPermit, "entry_permit"), nullable=False, default=EntryPermit.PENDING
    )
    # The reference calls these registrationTime / modificationTime in its API.
    created_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    last_retrieval_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    metadata_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    repository_uri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    repository_metadata: Mapped[dict[str, str]] = mapped_column(
        "metadata", JsonType, nullable=False, default=dict
    )
    # --- liveness checks (ADR-0004) ---
    next_check_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    last_success_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    consecutive_failures: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # SHA-256 of the last root metadata parsed; a change triggers a new harvest.
    metadata_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Validators for conditional requests (If-None-Match / If-Modified-Since).
    http_etag: Mapped[str | None] = mapped_column(String(512), nullable=True)
    http_last_modified: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # --- per-FDP options and expiry (TASKS 4.6, 4.7) ---
    # False: directory only, checked but never harvested.
    harvest_enabled: Mapped[bool] = mapped_column(nullable=False, default=True)
    # Harvest again at least this often, even when the root metadata is unchanged.
    harvest_interval_seconds: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_harvest_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # An administrator's budget for this FDP (TASKS 15.7); null: the deployment's.
    harvest_run_pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    harvest_walk_pages: Mapped[int | None] = mapped_column(Integer, nullable=True)
    # Other sites (origins: scheme, host, port) the harvest may read for this FDP.
    harvest_origins: Mapped[list[str] | None] = mapped_column(JsonType, nullable=True)
    # Set when the expiry policy marked the entry; cleared by a successful retrieval.
    expired_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # --- location (TASKS 15.4) ---
    # An administrator's choice (ISO 3166-1 alpha-2), first among the sources (geo.py).
    country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    # The host that answered the last valid retrieval, after redirects, and its country.
    served_from: Mapped[str | None] = mapped_column(String(255), nullable=True)
    server_country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    # --- sources beyond FDPs (TASKS 12.2) ---
    # "fdp"; "dcat": a DCAT catalogue, dump or loose record, read by fdpindex.dcat;
    # "index": another index, read by fdpindex.hierarchy (TASKS 16.4).
    kind: Mapped[str] = mapped_column(
        String(8), nullable=False, default="fdp", server_default="fdp"
    )
    # A DCAT source's own rules of what to keep (TASKS 12.4); null: the network profile's.
    source_keep: Mapped[list[dict[str, Any]] | None] = mapped_column(JsonType, nullable=True)
    # --- indexes of indexes (TASKS 16.4; kind "index": a child index) ---
    # Registered with this index itself, by ping or by an administrator; False for an
    # FDP or source the index knows only because a child index lists it.
    direct: Mapped[bool] = mapped_column(
        Boolean, nullable=False, default=True, server_default=text("true")
    )
    # The child index whose catalogue the copies come from: the index does not contact
    # the FDP itself. Null for what the index reads itself.
    through_uuid: Mapped[UUID | None] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="SET NULL"), nullable=True
    )

    __table_args__ = (
        Index("ix_index_entry_state_permit", "state", "permit"),
        Index("ix_index_entry_url_key", "url_key"),
        Index("ix_index_entry_created_at", "created_at"),
        Index("ix_index_entry_next_check_at", "next_check_at"),
        Index("ix_index_entry_through_uuid", "through_uuid"),
    )

    @validates("client_url")
    def _keep_url_key(self, _key: str, value: str) -> str:
        self.url_key = url_key(value)
        return value


class Event(Base):
    __tablename__ = "index_event"

    uuid: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    type: Mapped[EventType] = mapped_column(_enum(EventType, "event_type"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    triggered_by: Mapped[UUID | None] = mapped_column(
        ForeignKey("index_event.uuid", ondelete="SET NULL"), nullable=True
    )
    related_to: Mapped[UUID | None] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=True
    )
    payload: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    # Copied out of the payload so the per-IP ping rate limit is an indexed query.
    remote_addr: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    executed_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)

    entry: Mapped[IndexEntry | None] = relationship(lazy="joined")

    __table_args__ = (
        Index("ix_index_event_rate_limit", "type", "remote_addr", "created_at"),
        Index("ix_index_event_related_to_created_at", "related_to", "created_at"),
        Index("ix_index_event_unfinished", "finished_at"),
    )


class IndexSettingsRow(Base):
    """The single settings row. ``value`` is the validated :class:`fdpindex.settings.IndexSettings`."""

    __tablename__ = "index_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False)
    created_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)


class Webhook(Base):
    __tablename__ = "index_webhook"

    uuid: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    payload_url: Mapped[str] = mapped_column(String(2048), nullable=False)
    secret: Mapped[str] = mapped_column(String(512), nullable=False)
    all_events: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    events: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    all_entries: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    entries: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    created_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)


class HarvestedNode(Base):
    """One harvested metadata node of an entry (ADR-0002)."""

    __tablename__ = "harvested_node"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=False
    )
    node_iri: Mapped[str] = mapped_column(String(2048), nullable=False)
    ntriples: Mapped[str] = mapped_column(Text, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    harvested_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    # Validators for conditional requests of this node (TASKS 1.16).
    http_etag: Mapped[str | None] = mapped_column(String(512), nullable=True)
    http_last_modified: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # Set when the last harvest could not fetch or reach this node: the stored
    # version is kept (TASKS 1.14); cleared when a harvest fetches it again.
    stale_since: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    fetch_error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # A copy taken through a child index (TASKS 16.4): the child's catalogue record of it.
    derived_from: Mapped[str | None] = mapped_column(String(2048), nullable=True)

    __table_args__ = (
        UniqueConstraint("entry_uuid", "node_iri", name="uq_harvested_node_entry_iri"),
    )


class SourceDocument(Base):
    """A document of a DCAT source as the last read left it (TASKS 12.3): validators
    and hash for conditional requests, and what it gave, so an unchanged document
    reuses its resources without being parsed again."""

    __tablename__ = "source_document"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=False
    )
    url: Mapped[str] = mapped_column(String(2048), nullable=False)
    etag: Mapped[str | None] = mapped_column(String(512), nullable=True)
    last_modified: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    resources: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    links: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    next_pages: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    # The key of the selection it was read with (TASKS 12.4): other rules read it again.
    selection: Mapped[str | None] = mapped_column(String(32), nullable=True)
    fetched_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)

    __table_args__ = (UniqueConstraint("entry_uuid", "url", name="uq_source_document_entry_url"),)


class ChildIndex(Base):
    """A child index as its last reading left it (TASKS 16.3, 16.4; design note hierarchy).

    One row per entry of kind ``index``, made by its first harvest. ``indexes`` is
    the tree of indexes below it, as its directory says: ``{iri, title, parent}``
    with ``parent`` null for its own children.
    """

    __tablename__ = "child_index"

    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), primary_key=True
    )
    iri: Mapped[str] = mapped_column(String(2048), nullable=False)
    directory: Mapped[str] = mapped_column(String(2048), nullable=False)
    feed: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Option a of the design: the index reads the child's FDPs itself.
    harvest_directly: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    indexes: Mapped[list[dict[str, Any]]] = mapped_column(JsonType, nullable=False, default=list)
    members: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Records left out: their chain names this index (a cycle) or is too long.
    dropped: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Reads of the feed: from ``read_since`` on, and a full one every so often.
    read_since: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    last_full_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    reads_since_full: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    full_needed: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    # The read in progress: whether it is a full one.
    reading_full: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class IndexMembership(Base):
    """Which index lists an entry, and how deep (TASKS 16.4, 16.5).

    One row per entry, child index it came through, and index along the way: an
    FDP that a grandchild lists has a row for the child (depth 1) and one for the
    grandchild (depth 2), both with the child as ``child_uuid``.
    """

    __tablename__ = "index_membership"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    member_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=False
    )
    child_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=False
    )
    index_iri: Mapped[str] = mapped_column(String(2048), nullable=False)
    depth: Mapped[int] = mapped_column(Integer, nullable=False)
    # What the child says (depth 1 only): the state, its record, when it read the root.
    state: Mapped[str | None] = mapped_column(String(16), nullable=True)
    record_iri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    fetched_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    seen_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    # Readings in a row of the child that no longer listed it (TASKS 16.5).
    missed: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")

    __table_args__ = (
        UniqueConstraint(
            "member_uuid", "child_uuid", "index_iri", name="uq_index_membership_member_path"
        ),
        Index("ix_index_membership_index_iri", "index_iri"),
        Index("ix_index_membership_child_uuid", "child_uuid"),
    )


class HarvestWalk(Base):
    """A walk over an FDP's metadata that has runs still to go (TASKS 15.7).

    A row exists while the walk is in progress; the last run deletes it. Pages
    read by this walk are the entry's ``harvested_node`` rows with
    ``harvested_at`` at or after ``started_at``.
    """

    __tablename__ = "harvest_walk"

    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), primary_key=True
    )
    started_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    runs: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # Pages asked for so far, read or failed.
    pages: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    queue: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    # Pages that failed in this walk, with the reason.
    failed: Mapped[dict[str, str]] = mapped_column(JsonType, nullable=False, default=dict)
    # Some failed page had no stored version, so what lies below it was not reached.
    unreached: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    skipped_off_origin: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    # When the next run may start; claimed runs push it ahead as a lease.
    continue_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # The harvest record this walk writes (TASKS 15.3); null for walks begun before it.
    harvest_id: Mapped[UUID | None] = mapped_column(nullable=True)

    __table_args__ = (Index("ix_harvest_walk_continue_at", "continue_at"),)


class HarvestRecord(Base):
    """One harvest of an FDP, kept after it ends: a walk and its runs (TASKS 15.3).

    Public provenance (design note provenance): times, outcome, counts and
    failure reasons in words, never callers' addresses or response bodies.
    ``outcome``: ``in progress``, ``complete``, ``partial`` (some pages failed
    or a limit was reached) or ``failed`` (nothing could be read). ``runs``
    lists each run: ``{run, startedAt, endedAt, pagesRead, added, changed,
    removed, notModified, failed}``.
    """

    __tablename__ = "harvest"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=False
    )
    started_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False)
    ended_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False, default="in progress")
    pages_read: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    added: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    changed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    removed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    not_modified: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    failed: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    at_ceiling: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    failure_reason: Mapped[str | None] = mapped_column(String(512), nullable=True)
    runs: Mapped[list[dict[str, Any]]] = mapped_column(JsonType, nullable=False, default=list)

    __table_args__ = (Index("ix_harvest_entry_started", "entry_uuid", "started_at"),)


class DeclaredProfile(Base):
    """A profile records declare with ``dct:conformsTo``, as the index resolved it (TASKS 15.12).

    ``status``: ``shapes`` (``shapes`` holds the SHACL its validation resources
    name, as N-Triples), ``no-shapes`` (a profile without them, or not a profile),
    ``failed`` (could not be fetched), ``refused`` (on a site the FDP's harvest may
    not read). Fetched again after a day.
    """

    __tablename__ = "declared_profile"

    iri: Mapped[str] = mapped_column(String(2048), primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    shapes: Mapped[str | None] = mapped_column(Text, nullable=True)
    digest: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # The SHACL documents read, and the profiles followed (prof:isProfileOf).
    sources: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)


class BenchmarkDefinition(Base):
    """A benchmark a network profile names, as the index read it (TASKS 15.10).

    ``status``: ``resolved`` (``runner`` and ``algorithm`` known, and the index can
    call the runner) or ``unresolved`` (``error`` says why). Read again after a day.
    """

    __tablename__ = "benchmark_definition"

    iri: Mapped[str] = mapped_column(String(2048), primary_key=True)
    fetched_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    title: Mapped[str | None] = mapped_column(String(512), nullable=True)
    landing_page: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    runner: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    algorithm: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Classes the benchmark says it applies to (dpv:isApplicableFor); empty: every record.
    applies_to: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)


class BenchmarkResult(Base):
    """The latest result of one benchmark on one record of an FDP (TASKS 15.10).

    ``state``: ``due`` (waiting for a call; the fields below still hold the last
    result, if any), ``done``, or ``failed`` (the call failed ``attempts`` times:
    the runner did not answer; never the FDP's failure). ``content_hash`` is the
    record's when it was assessed: a record is due again only when it changes.
    """

    __tablename__ = "benchmark_result"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=False
    )
    benchmark_iri: Mapped[str] = mapped_column(String(2048), nullable=False)
    record_iri: Mapped[str] = mapped_column(String(2048), nullable=False)
    # sha256 of benchmark and record IRI: the IRIs are too long for a unique index.
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    content_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="due")
    # Asked for by an administrator: called before scheduled work.
    priority: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    next_try_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    attempted_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    assessed_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    runner: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    algorithm: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    # Some test errored (the test service, not the record): the result is incomplete.
    incomplete: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    # [{id, description, met, message, guidance: [{url, text}]}]
    conditions: Mapped[list[dict[str, Any]] | None] = mapped_column(JsonType, nullable=True)
    # [{reference, title, test, metric, result, weight}]
    tests: Mapped[list[dict[str, Any]] | None] = mapped_column(JsonType, nullable=True)
    # The FAIR Testing Resources result set as the runner gave it (JSON-LD), gzipped:
    # some 28 KB each, 4 KB compressed, with every test's log.
    result_set: Mapped[bytes | None] = mapped_column(LargeBinary, nullable=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)

    __table_args__ = (
        UniqueConstraint("entry_uuid", "key", name="uq_benchmark_result_entry_key"),
        Index("ix_benchmark_result_state", "state", "next_try_at"),
    )


class BenchmarkPlan(Base):
    """When an FDP's records were last compared with their results (TASKS 15.10)."""

    __tablename__ = "benchmark_plan"

    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), primary_key=True
    )
    planned_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)
    # The walk whose pages were compared.
    walk_finished_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)


class MetadataHealth(Base):
    """An FDP's metadata health (TASKS 15.8): what its last walk found (``fdpindex.findings``).

    The run that ends a walk stores ``walk`` and ``walk_finished_at``; the
    health sweep computes ``report`` from the stored pages when ``computed_at``
    is older.
    """

    __tablename__ = "metadata_health"

    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), primary_key=True
    )
    walk_finished_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # failed (IRI -> reason), unread, offSite, atCeiling, complete
    walk: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    computed_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    reach: Mapped[str | None] = mapped_column(String(16), nullable=True)
    status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    report: Mapped[dict[str, Any] | None] = mapped_column(JsonType, nullable=True)


# --- search projection (search design §3.1, ADR-0005) ------------------------------

# Full-text vectors exist in PostgreSQL only; unit tests on SQLite match on search_text.
TsVector = TSVECTOR().with_variant(Text(), "sqlite")
BigId = BigInteger().with_variant(Integer(), "sqlite")


class SearchResource(Base):
    """One DCAT resource of an accepted entry, projected from ``harvested_node``."""

    __tablename__ = "search_resource"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=False
    )
    iri: Mapped[str] = mapped_column(String(2048), nullable=False)
    node_iri: Mapped[str] = mapped_column(String(2048), nullable=False)
    public_id: Mapped[str] = mapped_column(String(22), nullable=False, unique=True)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    type_iris: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    parent_iri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    catalog_iri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    dataset_iri: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    title: Mapped[str] = mapped_column(Text, nullable=False)
    titles: Mapped[dict[str, str]] = mapped_column(JsonType, nullable=False, default=dict)
    description: Mapped[str | None] = mapped_column(Text, nullable=True)
    descriptions: Mapped[dict[str, str]] = mapped_column(JsonType, nullable=False, default=dict)
    landing_page: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    issued: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    modified: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    # Temporal coverage (TASKS 8.3): first and last day; either may be open.
    temporal_start: Mapped[date | None] = mapped_column(Date, nullable=True)
    temporal_end: Mapped[date | None] = mapped_column(Date, nullable=True)
    # The box around its spatial extent, longitudes and latitudes (TASKS 9.8).
    bbox_min_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_min_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_max_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    bbox_max_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    # The strongest identifier it states: copies in other FDPs share it (TASKS 8.8).
    dedup_key: Mapped[str | None] = mapped_column(String(512), nullable=True)
    completeness: Mapped[float] = mapped_column(Float, nullable=False, default=0.0)
    # Counts and flags computed over the entry: datasetCount, distributionCount, titleFallback.
    facts: Mapped[dict[str, Any]] = mapped_column(JsonType, nullable=False, default=dict)
    # [[text search configuration, weight, text], ...]; the vectors are built from it.
    text_segments: Mapped[list[list[str]]] = mapped_column(JsonType, nullable=False, default=list)
    search_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    tsv_lang: Mapped[str | None] = mapped_column(TsVector, nullable=True)
    tsv_simple: Mapped[str | None] = mapped_column(TsVector, nullable=True)
    row_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    harvested_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("entry_uuid", "iri", name="uq_search_resource_entry_iri"),
        Index("ix_search_resource_kind_modified", "kind", "modified"),
        Index("ix_search_resource_entry_kind", "entry_uuid", "kind"),
        Index("ix_search_resource_temporal", "temporal_start", "temporal_end"),
        Index(
            "ix_search_resource_bbox",
            "bbox_min_lon",
            "bbox_min_lat",
            "bbox_max_lon",
            "bbox_max_lat",
            postgresql_where=text("bbox_min_lon IS NOT NULL"),
        ),
        Index(
            "ix_search_resource_dedup_key",
            "dedup_key",
            "entry_uuid",
            postgresql_where=text("dedup_key IS NOT NULL"),
        ),
        Index("ix_search_resource_parent", "entry_uuid", "parent_iri"),
        Index("ix_search_resource_tsv_lang", "tsv_lang", postgresql_using="gin"),
        Index("ix_search_resource_tsv_simple", "tsv_simple", postgresql_using="gin"),
        Index(
            "ix_search_resource_title_trgm",
            "title",
            postgresql_using="gin",
            postgresql_ops={"title": "gin_trgm_ops"},
        ),
    )


class SearchValue(Base):
    """A filterable value of a resource: facets, filters and facet counts run on these."""

    __tablename__ = "search_value"

    resource_id: Mapped[int] = mapped_column(
        BigId, ForeignKey("search_resource.id", ondelete="CASCADE"), primary_key=True
    )
    field: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[str] = mapped_column(String(512), primary_key=True)
    lang: Mapped[str | None] = mapped_column(String(32), nullable=True)
    # A number field's value as a number, for range filters (TASKS 8.5).
    value_num: Mapped[float | None] = mapped_column(Float, nullable=True)
    # Copies of the resource's, so facet counts over a type or an FDP need no join (0004).
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    entry_uuid: Mapped[UUID] = mapped_column(nullable=False)

    __table_args__ = (
        Index("ix_search_value_field_value", "field", "value", "resource_id"),
        Index(
            "ix_search_value_field_kind_value",
            "field",
            "kind",
            "value",
            postgresql_include=["entry_uuid", "resource_id"],
        ),
    )


class SearchLabel(Base):
    """A label an entry's metadata gives an IRI (``source='harvested'`` in the design)."""

    __tablename__ = "search_label"

    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), primary_key=True
    )
    iri: Mapped[str] = mapped_column(String(2048), primary_key=True)
    lang: Mapped[str] = mapped_column(String(32), primary_key=True, default="")
    label: Mapped[str] = mapped_column(Text, nullable=False)

    __table_args__ = (Index("ix_search_label_iri", "iri"),)


class SearchProperty(Base):
    """A captured property: the ``p:`` key of its ``search_value`` rows and its IRI."""

    __tablename__ = "search_property"

    field: Mapped[str] = mapped_column(String(64), primary_key=True)
    iri: Mapped[str] = mapped_column(String(2048), nullable=False)


class SearchEntryState(Base):
    """What the projection last saw of an entry: compared to find work after a restart."""

    __tablename__ = "search_entry_state"

    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), primary_key=True
    )
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    profile_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    resources: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    projected_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)


# --- concept labels (TASKS 8.6, ADR-0006) ------------------------------------------


class ConceptStatus(enum.StrEnum):
    PENDING = "pending"  # found in harvested metadata, not fetched yet
    RESOLVED = "resolved"  # labels found
    MISSING = "missing"  # fetched, but no label for it
    FAILED = "failed"  # the fetch failed; tried again later
    SKIPPED = "skipped"  # host not on the allow-list (rechecked when the list changes)


class Concept(Base):
    """An IRI used as a value in harvested metadata, and what its vocabulary says about it.

    Shared by every FDP that uses the IRI; harvested data that labels it is in
    ``search_label`` instead.
    """

    __tablename__ = "concept"

    iri: Mapped[str] = mapped_column(String(2048), primary_key=True)
    host: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[ConceptStatus] = mapped_column(
        _enum(ConceptStatus, "concept_status"), nullable=False, default=ConceptStatus.PENDING
    )
    source: Mapped[str | None] = mapped_column(String(32), nullable=True)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    # Levels above an IRI used in metadata (broader concepts are resolved too, up to a depth).
    depth: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    broader: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    # The same concept elsewhere (TASKS 8.11): skos:exactMatch, owl:sameAs, Wikidata P486.
    exact_matches: Mapped[list[str]] = mapped_column(JsonType, nullable=False, default=list)
    # An organisation's country (ROR), ISO 3166-1 alpha-2: where a publisher is (TASKS 15.4).
    country: Mapped[str | None] = mapped_column(String(2), nullable=True)
    fetched_at: Mapped[datetime | None] = mapped_column(AwareDateTime(), nullable=True)
    due_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)

    __table_args__ = (Index("ix_concept_status_due", "status", "due_at"),)


class ConceptLabel(Base):
    """A label (``pref``) or synonym (``alt``) of a concept, per language (``""`` untagged)."""

    __tablename__ = "concept_label"

    iri: Mapped[str] = mapped_column(
        ForeignKey("concept.iri", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[str] = mapped_column(String(8), primary_key=True)
    lang: Mapped[str] = mapped_column(String(32), primary_key=True)
    label: Mapped[str] = mapped_column(String(512), primary_key=True)


# --- conformance (TASKS 11.3, conformance design §4) --------------------------------


class ConformanceResult(Base):
    """A record's validation against one pack: status and complete counts."""

    __tablename__ = "conformance_result"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), nullable=False
    )
    record_iri: Mapped[str] = mapped_column(String(2048), nullable=False)
    # The search projection's id of the record's resource (search/project.py public_id).
    public_id: Mapped[str] = mapped_column(String(32), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    pack: Mapped[str] = mapped_column(String(64), nullable=False)
    pack_version: Mapped[str] = mapped_column(String(64), nullable=False)
    # The pack's files and the deployment's choice of them: a change validates again.
    pack_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    variant: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), nullable=False)  # conforms|violations|error
    violations: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    warnings: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    infos: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    error: Mapped[str | None] = mapped_column(String(512), nullable=True)
    validated_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)

    __table_args__ = (
        UniqueConstraint("entry_uuid", "record_iri", "pack", name="uq_conformance_result_record"),
        Index("ix_conformance_result_entry_pack", "entry_uuid", "pack", "status"),
        Index("ix_conformance_result_public_id", "public_id"),
    )


class ConformanceFinding(Base):
    """One SHACL result of a record against a pack; at most 50 per result."""

    __tablename__ = "conformance_finding"

    id: Mapped[int] = mapped_column(BigId, primary_key=True, autoincrement=True)
    result_id: Mapped[int] = mapped_column(
        BigId, ForeignKey("conformance_result.id", ondelete="CASCADE"), nullable=False
    )
    severity: Mapped[str] = mapped_column(String(16), nullable=False)
    focus_node: Mapped[str] = mapped_column(String(2048), nullable=False)
    path: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    component: Mapped[str] = mapped_column(String(128), nullable=False)
    shape: Mapped[str | None] = mapped_column(String(2048), nullable=True)
    message: Mapped[str | None] = mapped_column(String(512), nullable=True)
    value: Mapped[str | None] = mapped_column(String(256), nullable=True)

    __table_args__ = (Index("ix_conformance_finding_result", "result_id"),)


class ConformanceEntryState(Base):
    """What validation last saw of an entry: compared to find work after a restart."""

    __tablename__ = "conformance_entry_state"

    entry_uuid: Mapped[UUID] = mapped_column(
        ForeignKey("index_entry.uuid", ondelete="CASCADE"), primary_key=True
    )
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)  # of its nodes
    settings_hash: Mapped[str] = mapped_column(String(64), nullable=False)  # packs in use
    records: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    validated_at: Mapped[datetime] = mapped_column(AwareDateTime(), nullable=False, default=utcnow)


# --- statistics (TASKS 15.1) --------------------------------------------------------


class StatsDaily(Base):
    """One value of one statistic on one day: the last snapshot taken that day.

    Metrics are dotted names (``fdps.total``, ``records.kind.dataset``,
    ``conformance.dcat-ap.conforms`` …), counted as visitors saw the index then.
    """

    __tablename__ = "stats_daily"

    day: Mapped[date] = mapped_column(Date, primary_key=True)
    metric: Mapped[str] = mapped_column(String(128), primary_key=True)
    value: Mapped[int] = mapped_column(BigInteger, nullable=False)
