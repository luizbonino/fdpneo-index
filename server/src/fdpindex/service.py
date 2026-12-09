"""The index: ping intake, metadata retrieval, harvest, entries.

Behaviour follows the reference's ``EventService`` and ``IndexEntryService``.
Deliberate differences, all small:

* A retrieval skipped by the retrieval rate limit does not move the entry's
  last retrieval time (the reference sets it anyway, which keeps an entry
  ``ACTIVE`` without anything having been fetched).
* HTTP error responses are classified: ``5xx`` makes the entry
  ``Unreachable``, other non-``2xx`` statuses ``Invalid`` (the reference
  tries to parse any response and so reports every error page as
  ``Invalid``).
* An accepted entry is harvested after a retrieval found it valid, not in
  parallel with the retrieval; a harvest that reaches no node at all keeps
  the previously harvested data instead of wiping it.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import random
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import structlog
from rdflib import Graph
from sqlalchemy import ColumnElement, and_, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError

from fdpindex import exchange, geo
from fdpindex.db import utcnow
from fdpindex.dcat import (
    DUMP_ACCEPT,
    DocumentError,
    KnownDocument,
    document_text,
    genid_base,
    read_dcat,
    repair_iris,
    request_rdf,
    root_metadata,
)
from fdpindex.durations import format_duration
from fdpindex.errors import BadRequest, NotFound, PingDenied, RateLimited
from fdpindex.findings import (
    MAX_HEALTH_FAILURES,
    Page,
    WalkSummary,
    analyse,
    page_key,
    read_page,
)
from fdpindex.harvest import HarvestedGraph, HarvestResult, KnownNode, harvest, serialise
from fdpindex.hierarchy import (
    Copy,
    Description,
    FeedRead,
    Member,
    depths,
    describe,
    feed_url,
    index_tree,
    is_index,
    read_feed,
    same_site,
    via_condition,
)
from fdpindex.models import (
    BenchmarkPlan,
    BenchmarkResult,
    ChildIndex,
    Concept,
    EntryPermit,
    EntryState,
    Event,
    EventType,
    HarvestedNode,
    HarvestRecord,
    HarvestWalk,
    IndexEntry,
    IndexMembership,
    MetadataHealth,
    SourceDocument,
)
from fdpindex.network import NetworkProfile
from fdpindex.outbound import OutboundError
from fdpindex.provenance import index_iri
from fdpindex.rdf import (
    ACCEPT,
    RdfParseError,
    RepositoryMetadata,
    extract_repository_metadata,
    parse_rdf,
)
from fdpindex.selection import KeepRule, Selection, build
from fdpindex.urls import url_key

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from sqlalchemy.orm import InstrumentedAttribute

    from fdpindex.geo import GeoIp
    from fdpindex.jobs import JobRunner
    from fdpindex.network import Expectations
    from fdpindex.outbound import OutboundClient, OutboundResponse
    from fdpindex.settings import IndexSettings, SettingsService
    from fdpindex.webhooks import WebhookService

log = structlog.get_logger(__name__)

# Failed nodes listed in a Harvest event (the count covers all of them).
MAX_REPORTED_FAILURES = 20
# Pages read per database round when a health report is computed.
HEALTH_BATCH = 2000

EVENTS_IN_DETAIL = 10

API_STATES = ("UNKNOWN", "ACTIVE", "INACTIVE", "UNREACHABLE", "INVALID")
KIND_NAMES = {"fdp": "an FDP", "dcat": "a DCAT source", "index": "an index"}
# A child's feed is read whole after this many reads of what changed (hierarchy §4.2).
FULL_READ_EVERY = 7
# A walk whose runs read nothing for this long ends (the FDP keeps answering 429).
STALLED_WALK_ENDS_AFTER = timedelta(days=1)
# An FDP a child stops listing leaves after this many of its readings in a row.
MISSES_BEFORE_RELEASE = 3


def api_state(entry: IndexEntry, valid_threshold: datetime) -> str:
    """The reference's ``IndexEntryStateDTO``: ``Valid`` splits into ACTIVE / INACTIVE."""
    if entry.state is EntryState.VALID:
        retrieved = entry.last_retrieval_at
        return "ACTIVE" if retrieved is not None and retrieved > valid_threshold else "INACTIVE"
    return entry.state.value.upper()


@dataclass(frozen=True)
class HarvestChanges:
    """What a harvest changed in ``harvested_node``, by node IRI (search design §6.5)."""

    added: frozenset[str] = frozenset()
    changed: frozenset[str] = frozenset()
    removed: frozenset[str] = frozenset()

    @property
    def empty(self) -> bool:
        return not (self.added or self.changed or self.removed)


@dataclass(frozen=True)
class IndexChange:
    """A notification for derived stores (the SPARQL store, the search projection).

    ``kind`` is ``harvested`` (an entry's nodes changed), ``removed`` (an entry's
    harvested data is gone: rejected or deleted), ``entries`` (entry fields such
    as state or title changed) or ``walked`` (a walk over an entry's metadata
    ended, whatever it found: its provenance changed, TASKS 15.3). Listeners must
    be cheap: record and return.
    """

    kind: Literal["harvested", "removed", "entries", "walked"]
    entry_id: UUID | None = None
    changes: HarvestChanges | None = None


@dataclass
class Registration:
    """The outcome of :meth:`IndexService.register`."""

    entry: IndexEntry
    new_entry: bool
    retrieved: bool  # False: skipped by the retrieval rate limit; the state is the last one
    error: str | None


@dataclass
class PingOutcome:
    event_id: UUID
    entry_id: UUID
    new_entry: bool


@dataclass
class Retrieval:
    state: EntryState
    error: str | None
    metadata: dict[str, Any] | None
    exchange: dict[str, Any]
    not_modified: bool = False
    content_hash: str | None = None
    etag: str | None = None
    last_modified: str | None = None
    # Who answered (TASKS 15.4): the host after redirects, and its address's country.
    served_from: str | None = None
    server_country: str | None = None
    # "index" when the URL described an index (TASKS 16.4), whatever was asked for.
    kind: str | None = None


def _read_pages(
    batch: list[tuple[str, str]], root: str, watched: frozenset[str] = frozenset()
) -> list[Page]:
    return [
        read_page(iri, text, root=page_key(iri) == root, watched=watched) for iri, text in batch
    ]


def _new_record(entry_id: UUID, started: datetime) -> HarvestRecord:
    return HarvestRecord(
        id=uuid4(),
        entry_uuid=entry_id,
        started_at=started,
        outcome="in progress",
        pages_read=0,
        added=0,
        changed=0,
        removed=0,
        not_modified=0,
        failed=0,
        at_ceiling=False,
        runs=[],
    )


def _record_run(
    record: HarvestRecord,
    *,
    run: int,
    started: datetime,
    ended: datetime,
    read: int,
    added: int,
    changed: int,
    removed: int,
    not_modified: int,
    failed: int,
    left_out: int = 0,
) -> None:
    """Add one run to a harvest record and to its totals."""
    record.runs = [
        *(record.runs or []),
        {
            "run": run,
            "startedAt": _instant(started),
            "endedAt": _instant(ended),
            "pagesRead": read,
            "added": added,
            "changed": changed,
            "removed": removed,
            "notModified": not_modified,
            "failed": failed,
            **({"leftOut": left_out} if left_out else {}),
        },
    ]
    record.pages_read += read
    record.added += added
    record.changed += changed
    record.removed += removed
    record.not_modified += not_modified
    record.failed += failed


def _instant(moment: datetime | None) -> str | None:
    """As ``java.time.Instant.toString()``, for event payloads."""
    if moment is None:
        return None
    return moment.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _first_permit(settings: IndexSettings, kind: str) -> EntryPermit:
    """What the approval policy gives an entry that comes by ping: only FDPs are ever
    approved without an administrator."""
    return EntryPermit.ACCEPTED if settings.auto_permit and kind == "fdp" else EntryPermit.PENDING


def _serialise_copies(copies: dict[str, Copy]) -> dict[str, HarvestedGraph]:
    return {iri: serialise(copy.graph, iri) for iri, copy in copies.items()}


CHILD_STATES = {
    "ACTIVE": EntryState.VALID,
    "INACTIVE": EntryState.VALID,
    "UNREACHABLE": EntryState.UNREACHABLE,
    "INVALID": EntryState.INVALID,
}


def _apply_child_state(entry: IndexEntry, member: Member, now: datetime) -> None:
    """What a child says of an FDP it reads for the index (design note hierarchy §4.7):
    its state and when the child last read its root. ACTIVE and INACTIVE are both
    valid here, told apart by the index's own valid duration from that moment."""
    entry.state = CHILD_STATES.get(member.state, EntryState.UNKNOWN)
    fetched = member.fetched_at or (now if member.state == "ACTIVE" else None)
    if fetched is not None:
        entry.last_retrieval_at = fetched
        if entry.state is EntryState.VALID:
            entry.last_success_at = fetched
            entry.expired_at = None
    entry.repository_uri = member.iri
    metadata = {"title": member.title} if member.title else {}
    if member.dcat_type:
        metadata["dcatType"] = member.dcat_type
    entry.repository_metadata = metadata
    entry.updated_at = now


def _harvest_due(entry: IndexEntry, now: datetime) -> bool:
    """The entry's own harvest interval has passed since its last harvest (TASKS 4.7)."""
    if not entry.harvest_interval_seconds:
        return False
    last = entry.last_harvest_at
    return last is None or now - last >= timedelta(seconds=entry.harvest_interval_seconds)


def last_contact(entry: IndexEntry) -> datetime:
    """The last successful retrieval, or the registration of an entry never retrieved."""
    return entry.last_success_at or entry.created_at


def next_check(now: datetime, interval: timedelta) -> datetime:
    """``now + interval``, spread by up to ±10% so checks do not bunch up."""
    jitter = interval.total_seconds() * random.uniform(-0.1, 0.1)  # noqa: S311 - not security
    return now + interval + timedelta(seconds=jitter)


@dataclass
class EntryPage:
    items: list[IndexEntry]
    total: int
    page: int
    size: int


# Sort properties the API accepts. The reference client sends createdAt / updatedAt,
# the reference API documents registrationTime / modificationTime: both work.
SORT_COLUMNS: dict[str, InstrumentedAttribute[Any]] = {
    "clientUrl": IndexEntry.client_url,
    "registrationTime": IndexEntry.created_at,
    "createdAt": IndexEntry.created_at,
    "modificationTime": IndexEntry.updated_at,
    "updatedAt": IndexEntry.updated_at,
    "lastRetrievalTime": IndexEntry.last_retrieval_at,
    "state": IndexEntry.state,
    "permit": IndexEntry.permit,
}


class IndexService:
    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        settings: SettingsService,
        outbound: OutboundClient,
        jobs: JobRunner,
        webhooks: WebhookService,
        *,
        body_limit: int,
        harvest_max_nodes: int,
        harvest_max_bytes: int = 50 * 1024 * 1024,
        harvest_max_seconds: float = 900.0,
        harvest_node_timeout: float = 20.0,
        harvest_walk_max_nodes: int = 100_000,
        harvest_continue_seconds: float = 600.0,
        geoip: GeoIp | None = None,
        public_url: str | None = None,
        dcat_dump_max_bytes: int = 50 * 1024 * 1024,
        parent_indexes: list[str] | None = None,
        parent_ping_seconds: float = 7 * 24 * 3600,
    ) -> None:
        self._session_factory = session_factory
        self._public_url = public_url
        # The index's own IRI, which a child's chain names when it comes back (a cycle).
        self.own_iri = index_iri(public_url) if public_url else None
        self._warned_no_iri = False
        self._parents = list(parent_indexes or [])
        self._parent_ping_seconds = parent_ping_seconds
        self._parents_pinged: dict[str, float] = {}
        self._dcat_dump_max_bytes = dcat_dump_max_bytes
        self._geoip = geoip
        self._settings = settings
        self._outbound = outbound
        self._jobs = jobs
        self._webhooks = webhooks
        self._body_limit = body_limit
        self._harvest_max_nodes = harvest_max_nodes
        self._harvest_max_bytes = harvest_max_bytes
        self._harvest_max_seconds = harvest_max_seconds
        self._harvest_node_timeout = harvest_node_timeout
        self._harvest_walk_max_nodes = harvest_walk_max_nodes
        self._harvest_continue_seconds = harvest_continue_seconds
        self._harvest_locks: dict[UUID, asyncio.Lock] = {}
        self._harvest_waiting: dict[UUID, set[UUID]] = {}
        self._health_running: set[UUID] = set()
        # The network profile's requirements (TASKS 15.9), set by the app.
        self.expectations: Callable[[], Awaitable[Expectations]] | None = None
        # The network profile (TASKS 12.4: what DCAT sources keep), set by the app.
        self.network_profile: Callable[[], Awaitable[NetworkProfile]] | None = None
        self._listeners: list[Callable[[IndexChange], None]] = []
        # Set when conformance runs (TASKS 11.4): a condition on IndexEntry that public
        # lists add, or None when the directory shows every FDP.
        self.directory_condition: Callable[[], Awaitable[ColumnElement[bool] | None]] | None = None

    def add_listener(self, listener: Callable[[IndexChange], None]) -> None:
        self._listeners.append(listener)

    def _notify(self, change: IndexChange) -> None:
        for listener in self._listeners:
            try:
                listener(change)
            except Exception:  # a derived store must never break the index
                log.exception("index_listener_failed", kind=change.kind)

    # --- ping intake --------------------------------------------------------

    async def accept_ping(
        self,
        client_url: str,
        *,
        remote_addr: str | None,
        method: str,
        path: str,
        headers: dict[str, list[str]],
        body: str | None,
        kind: str | None = None,
    ) -> PingOutcome:
        """A ping, or a visitor's registration: ``kind`` is set only by the latter."""
        settings = await self._settings.get()
        if settings.denies(client_url):
            log.info("ping_denied", client_url=client_url)
            raise PingDenied(f"Client URL is denied: {client_url}")
        since = utcnow() - settings.ping.rate_limit_duration
        async with self._session_factory() as session:
            previous = await session.scalar(
                select(func.count())
                .select_from(Event)
                .where(
                    Event.type == EventType.INCOMING_PING,
                    Event.remote_addr == remote_addr,
                    Event.created_at > since,
                )
            )
        hits = settings.ping.rate_limit_hits
        if (previous or 0) > hits:
            log.warning("ping_rate_limited", remote_addr=remote_addr)
            raise RateLimited(
                f"Rate limit reached for {remote_addr} (max. {hits} per "
                f"{format_duration(settings.ping.rate_limit_duration)}) - PING ignored"
            )
        ping_exchange = exchange.incoming(
            method=method,
            path=path,
            headers=headers,
            body=body,
            remote_addr=remote_addr,
            limit=self._body_limit,
        )
        for attempt in (1, 2):
            try:
                return await self._record_ping(
                    client_url, remote_addr, ping_exchange, settings, kind
                )
            except IntegrityError:
                # Two first pings for one URL at the same time: the loser updates instead.
                if attempt == 2:
                    raise
        raise AssertionError("unreachable")  # pragma: no cover

    async def _record_ping(
        self,
        client_url: str,
        remote_addr: str | None,
        ping_exchange: dict[str, Any],
        settings: IndexSettings,
        kind: str | None = None,
    ) -> PingOutcome:
        now = utcnow()
        async with self._session_factory() as session, session.begin():
            entry, new_entry = await self._store_entry(session, client_url, settings, kind)
            ping_exchange["state"] = "Retrieved"
            ping_exchange["response"]["code"] = 201
            event = Event(
                uuid=uuid4(),
                type=EventType.INCOMING_PING,
                related_to=entry.uuid,
                payload={"incomingPing": {"exchange": ping_exchange, "newEntry": new_entry}},
                remote_addr=remote_addr,
                created_at=now,
                executed_at=now,
                finished_at=utcnow(),
            )
            session.add(event)
        log.info("ping_accepted", client_url=client_url, new_entry=new_entry)
        return PingOutcome(event_id=event.uuid, entry_id=entry.uuid, new_entry=new_entry)

    async def _store_entry(
        self,
        session: AsyncSession,
        client_url: str,
        settings: IndexSettings,
        kind: str | None = None,
        *,
        claim: bool = True,
        by_admin: bool = False,
    ) -> tuple[IndexEntry, bool]:
        """The entry of ``client_url``, created when missing.

        ``kind`` is what a registration asks for (a ping asks for nothing; a new
        entry is then an FDP). A DCAT source always waits for an administrator
        (design note sources, decision 5), whatever the approval policy.
        ``claim``: a ping or a registration, which makes an entry known through a
        child index one registered here; an administrator's "check now" does not.
        A claim by ping is approved as a new entry would be: the child vouched for
        the entry, not for whoever pings it. A rejection stays.
        """
        now = utcnow()
        entry = await _known_entry(session, client_url)
        if entry is not None:
            if kind is not None and entry.kind != kind:
                raise BadRequest(f"{client_url} is already registered as {KIND_NAMES[entry.kind]}")
            entry.updated_at = now
            if claim and not entry.direct:
                # Known through a child index, now registered here: the index reads it
                # itself from now on (TASKS 16.5).
                entry.direct = True
                entry.through_uuid = None
                entry.next_check_at = None
                if not by_admin and entry.permit is EntryPermit.ACCEPTED:
                    entry.permit = _first_permit(settings, entry.kind)
            return entry, False
        kind = kind or "fdp"
        entry = IndexEntry(
            uuid=uuid4(),
            client_url=client_url,
            kind=kind,
            state=EntryState.UNKNOWN,
            permit=_first_permit(settings, kind),
            created_at=now,
            updated_at=now,
            repository_metadata={},
        )
        session.add(entry)
        await session.flush()
        return entry, True

    def after_trigger(self, event_id: UUID) -> None:
        """What every ping and admin trigger sets off: webhooks, then retrievals."""
        self._webhooks.schedule_trigger(event_id)
        self._jobs.submit(f"retrievals:{event_id}", lambda: self.start_retrievals(event_id))

    # --- admin triggers -------------------------------------------------------

    async def admin_trigger(
        self,
        client_url: str | None,
        *,
        actor: str,
        remote_addr: str | None,
        kind: str | None = None,
    ) -> UUID:
        """Record an ``AdminTrigger``; with a URL, the entry is created when missing (as in the reference)."""
        settings = await self._settings.get()
        now = utcnow()
        async with self._session_factory() as session, session.begin():
            entry_id: UUID | None = None
            if client_url is not None:
                entry, new_entry = await self._store_entry(
                    session, client_url, settings, kind, claim=kind is not None, by_admin=True
                )
                if new_entry and kind in ("dcat", "index"):
                    entry.permit = EntryPermit.ACCEPTED  # an administrator registered it
                entry_id = entry.uuid
            event = Event(
                uuid=uuid4(),
                type=EventType.ADMIN_TRIGGER,
                related_to=entry_id,
                payload={
                    "adminTrigger": {
                        "remoteAddr": remote_addr,
                        "tokenName": actor,
                        "clientUrl": client_url,
                    }
                },
                remote_addr=remote_addr,
                created_at=now,
                executed_at=now,
                finished_at=now,
            )
            session.add(event)
        return event.uuid

    # --- metadata retrieval -----------------------------------------------------

    async def start_retrievals(self, trigger_id: UUID) -> None:
        """One ``MetadataRetrieval`` per entry the trigger concerns (all entries for trigger-all)."""
        async with self._session_factory() as session, session.begin():
            trigger = await session.get(Event, trigger_id)
            if trigger is None:
                return
            if trigger.related_to is not None:
                entry_ids = [trigger.related_to]
            elif trigger.type is EventType.ADMIN_TRIGGER:
                entry_ids = list((await session.execute(select(IndexEntry.uuid))).scalars())
            else:
                entry_ids = []
            retrieval_ids: list[UUID] = []
            for entry_id in entry_ids:
                retrieval = Event(
                    uuid=uuid4(),
                    type=EventType.METADATA_RETRIEVAL,
                    triggered_by=trigger.uuid,
                    related_to=entry_id,
                    payload={
                        "metadataRetrieval": {"error": None, "exchange": None, "metadata": None}
                    },
                    created_at=utcnow(),
                )
                session.add(retrieval)
                retrieval_ids.append(retrieval.uuid)
        for retrieval_id in retrieval_ids:
            self._jobs.submit(
                f"retrieval:{retrieval_id}", lambda rid=retrieval_id: self.run_retrieval(rid)
            )

    async def run_retrieval(self, retrieval_id: UUID) -> None:
        """Run a ``MetadataRetrieval`` (after a ping or trigger) or a ``HealthCheck`` (scheduled)."""
        settings = await self._settings.get()
        async with self._session_factory() as session:
            event = await session.get(Event, retrieval_id)
            if event is None or event.finished_at is not None:
                return
            entry = await session.get(IndexEntry, event.related_to) if event.related_to else None
            if entry is None:
                event.finished_at = utcnow()
                await session.commit()
                return
            client_url = entry.client_url
            kind = entry.kind
            last = entry.last_retrieval_at
            scheduled = event.type is EventType.HEALTH_CHECK
            # Conditional requests only make sense for a check of something already valid.
            validators = (
                (entry.http_etag, entry.http_last_modified)
                if scheduled and entry.state is EntryState.VALID
                else (None, None)
            )
        wait = settings.retrieval.rate_limit_wait
        if last is not None and utcnow() - last <= wait:
            log.info("retrieval_rate_limited", client_url=client_url)
            await self._finish_retrieval(
                retrieval_id, None, error="Rate limit reached (skipping)", settings=settings
            )
            return
        async with self._session_factory() as session, session.begin():
            event = await session.get(Event, retrieval_id)
            if event is not None:
                event.executed_at = utcnow()
        result = await self.retrieve(
            client_url, settings, etag=validators[0], last_modified=validators[1], kind=kind
        )
        await self._finish_retrieval(retrieval_id, result, error=result.error, settings=settings)

    async def retrieve(
        self,
        client_url: str,
        settings: IndexSettings,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        kind: str = "fdp",
    ) -> Retrieval:
        """Read an entry's root: an FDP's root metadata, or a DCAT source's registered
        resource (TASKS 12.2; a dump is read whole, up to its own limit)."""
        dcat = kind == "dcat"
        headers = {"Accept": ACCEPT}
        if etag:
            headers["If-None-Match"] = etag
        if last_modified:
            headers["If-Modified-Since"] = last_modified
        response: OutboundResponse | None = None
        error: OutboundError | None = None
        try:
            if dcat:
                response = await request_rdf(
                    self._outbound,
                    client_url,
                    timeout_seconds=settings.retrieval.timeout.total_seconds(),
                    headers={**headers, "Accept": DUMP_ACCEPT},
                    max_bytes=self._dcat_dump_max_bytes,
                )
            else:
                response = await self._outbound.request(
                    "GET",
                    client_url,
                    timeout_seconds=settings.retrieval.timeout.total_seconds(),
                    headers=headers,
                )
        except OutboundError as err:
            error = err
        recorded = exchange.outgoing(
            method="GET",
            url=client_url,
            request_body=None,
            response=response,
            error=error,
            limit=self._body_limit,
        )
        if response is None:
            assert error is not None
            return Retrieval(EntryState.UNREACHABLE, error.message, None, recorded)
        served_from = urlsplit(response.url).hostname
        server_country = self._geoip.country(response.address) if self._geoip else None
        if response.status == 304 and (etag or last_modified):
            return Retrieval(
                EntryState.VALID,
                None,
                None,
                recorded,
                not_modified=True,
                served_from=served_from,
                server_country=server_country,
            )
        if response.status >= 500:
            return Retrieval(EntryState.UNREACHABLE, f"HTTP {response.status}", None, recorded)
        if not 200 <= response.status < 300:
            return Retrieval(EntryState.INVALID, f"HTTP {response.status}", None, recorded)
        if response.truncated:
            return Retrieval(EntryState.INVALID, "Response too large", None, recorded)
        body, media = response.body, response.content_type
        if dcat:
            try:
                body, media = document_text(response, client_url, self._dcat_dump_max_bytes)
            except DocumentError as err:
                return Retrieval(EntryState.INVALID, str(err), None, recorded)
        try:
            graph = await asyncio.to_thread(parse_rdf, body, media, client_url)
        except RdfParseError:
            return Retrieval(EntryState.INVALID, "Cannot parse metadata", None, recorded)
        detected: str | None = None
        repository: RepositoryMetadata | None
        index = None
        if not dcat:
            # An FDP's root may name the index it belongs to; that does not make it an
            # index. Only a document that is the index at this URL, or one that
            # describes no FDP at all, is read as one.
            index = describe(graph, client_url, own=self.own_iri, exact=kind != "index")
            if (
                index is None
                and kind != "index"
                and is_index(graph)
                and extract_repository_metadata(graph, client_url) is None
            ):
                index = describe(graph, client_url, own=self.own_iri)
        if index is not None:
            # An index (TASKS 16.4): it says so at its root, pinged or registered as anything.
            detected = "index"
            repository = RepositoryMetadata(index.iri, index.metadata())
        elif kind == "index":
            return Retrieval(
                EntryState.INVALID,
                "Not an index: no fdp-o:FAIRDataPointIndex at this URL",
                None,
                recorded,
            )
        elif dcat:
            repository = root_metadata(repair_iris(graph), client_url)
        else:
            repository = extract_repository_metadata(graph, client_url)
        if repository is None:
            reason = "No DCAT resource found" if dcat else "Repository not found in metadata"
            return Retrieval(EntryState.INVALID, reason, None, recorded)
        metadata = {
            "metadataVersion": repository.metadata_version,
            "repositoryUri": repository.repository_uri,
            "metadata": repository.metadata,
        }
        return Retrieval(
            EntryState.VALID,
            None,
            metadata,
            recorded,
            content_hash=hashlib.sha256(body.encode("utf-8")).hexdigest(),
            etag=(response.headers.get("etag") or [None])[0],
            last_modified=(response.headers.get("last-modified") or [None])[0],
            served_from=served_from,
            server_country=server_country,
            kind=detected,
        )

    async def _finish_retrieval(
        self,
        retrieval_id: UUID,
        result: Retrieval | None,
        *,
        error: str | None,
        settings: IndexSettings,
    ) -> None:
        check = settings.health_check
        harvest_entry: UUID | None = None
        state_changed = False
        scheduled = False
        async with self._session_factory() as session, session.begin():
            event = await session.get(Event, retrieval_id)
            if event is None:
                return
            scheduled = event.type is EventType.HEALTH_CHECK
            entry = await session.get(IndexEntry, event.related_to) if event.related_to else None
            payload: dict[str, Any] = {"error": error, "exchange": None, "metadata": None}
            now = utcnow()
            if entry is not None:
                # A check skipped by the rate limit counts from the retrieval that
                # caused the skip, not from now.
                base = (
                    entry.last_retrieval_at if result is None and entry.last_retrieval_at else now
                )
                entry.next_check_at = next_check(base, check.interval)
            if result is not None and entry is not None:
                previous = entry.state
                payload["exchange"] = result.exchange
                payload["metadata"] = result.metadata
                if result.kind == "index" and entry.kind != "index":
                    await self._became_index(session, entry, event)
                    payload["kind"] = "index"
                changed = self._apply(
                    entry, result, scheduled=scheduled, threshold=check.failure_threshold
                )
                entry.last_retrieval_at = now
                state_changed = entry.state is not previous
                if (
                    entry.permit is EntryPermit.PENDING
                    and entry.state is EntryState.VALID
                    and settings.verified_permit
                    and entry.kind == "fdp"  # a DCAT source waits for an administrator
                ):
                    # Verified approval (TASKS 4.8): the FDP answered with valid metadata.
                    entry.permit = EntryPermit.ACCEPTED
                    payload["approved"] = "verified"
                    log.info("entry_approved_verified", client_url=entry.client_url)
                if scheduled:
                    payload["notModified"] = result.not_modified
                    payload["metadataChanged"] = changed
                    payload["stateChanged"] = state_changed
                    payload["consecutiveFailures"] = entry.consecutive_failures
                wants_harvest = (
                    not scheduled
                    or (changed and check.reharvest_on_change)
                    or _harvest_due(entry, now)
                )
                if (
                    entry.state is EntryState.VALID
                    and entry.permit is EntryPermit.ACCEPTED
                    and entry.harvest_enabled
                    and wants_harvest
                ):
                    harvest_entry = self._new_harvest(session, entry.uuid, event.uuid).uuid
            key = "healthCheck" if scheduled else "metadataRetrieval"
            event.payload = {key: payload}
            event.finished_at = now
        # Pings notify on every retrieval, as in the reference; scheduled checks only
        # when the state changed, so an outage does not send a message per check.
        if result is not None and (not scheduled or state_changed):
            self._webhooks.schedule_trigger(retrieval_id)
        if result is not None:
            self._notify(IndexChange("entries"))
        if harvest_entry is not None:
            self.schedule_harvest(harvest_entry)

    @staticmethod
    async def _became_index(session: AsyncSession, entry: IndexEntry, event: Event) -> None:
        """A URL that describes an index (TASKS 16.4). One ping of an index brings many
        FDPs, so one that came by ping waits for an administrator whatever the approval
        policy (design note hierarchy, decision 2)."""
        entry.kind = "index"
        trigger = await session.get(Event, event.triggered_by) if event.triggered_by else None
        by_admin = trigger is not None and trigger.type is EventType.ADMIN_TRIGGER
        if not by_admin and entry.permit is EntryPermit.ACCEPTED:
            entry.permit = EntryPermit.PENDING
        log.info("entry_is_index", client_url=entry.client_url, by_admin=by_admin)

    @staticmethod
    def _apply(entry: IndexEntry, result: Retrieval, *, scheduled: bool, threshold: int) -> bool:
        """Update ``entry`` from ``result``; return whether its root metadata changed."""
        if result.state is EntryState.UNREACHABLE:
            entry.consecutive_failures += 1
            # A ping-triggered failure counts at once (reference behaviour); a scheduled
            # check only after ``threshold`` failures in a row, to ride out short outages.
            if not scheduled or entry.consecutive_failures >= threshold:
                entry.state = EntryState.UNREACHABLE
            return False
        entry.consecutive_failures = 0
        entry.state = result.state
        if result.state is not EntryState.VALID:
            return False
        if result.served_from:
            entry.served_from = result.served_from
            entry.server_country = result.server_country
        entry.last_success_at = utcnow()
        entry.expired_at = None  # contact again: no longer expired (TASKS 4.6)
        if result.not_modified or result.metadata is None:
            return False
        entry.repository_uri = result.metadata["repositoryUri"]
        entry.repository_metadata = dict(result.metadata["metadata"])
        entry.metadata_version = int(result.metadata["metadataVersion"])
        entry.http_etag = result.etag
        entry.http_last_modified = result.last_modified
        changed = result.content_hash != entry.metadata_hash
        entry.metadata_hash = result.content_hash
        return changed

    # --- liveness checks (ADR-0004) -------------------------------------------------

    async def schedule_due_checks(self, *, batch: int = 100) -> int:
        """Start a ``HealthCheck`` for every entry whose next check is due; return how many."""
        settings = await self._settings.get()
        check = settings.health_check
        if not check.enabled or not check.permits:
            return 0
        now = utcnow()
        busy = (
            select(Event.uuid)
            .where(
                Event.related_to == IndexEntry.uuid,
                Event.finished_at.is_(None),
                Event.type.in_([EventType.HEALTH_CHECK, EventType.METADATA_RETRIEVAL]),
            )
            .exists()
        )
        started: list[UUID] = []
        async with self._session_factory() as session, session.begin():
            rows = await session.execute(
                select(IndexEntry)
                .where(
                    IndexEntry.permit.in_(check.permits),
                    or_(IndexEntry.next_check_at.is_(None), IndexEntry.next_check_at <= now),
                    # Copied through a child index: the child checks it (TASKS 16.4).
                    IndexEntry.through_uuid.is_(None),
                    ~busy,
                )
                .order_by(IndexEntry.next_check_at.asc().nulls_first())
                .limit(batch)
                # Several replicas may sweep at once: each claims different rows.
                .with_for_update(skip_locked=True)
            )
            for entry in rows.scalars():
                # Claim it now, so the next sweep does not pick it up while the check runs.
                entry.next_check_at = next_check(now, check.interval)
                event = Event(
                    uuid=uuid4(),
                    type=EventType.HEALTH_CHECK,
                    related_to=entry.uuid,
                    payload={"healthCheck": {}},
                    created_at=now,
                )
                session.add(event)
                started.append(event.uuid)
        for event_id in started:
            self._jobs.submit(f"health:{event_id}", lambda eid=event_id: self.run_retrieval(eid))
        if started:
            log.info("health_checks_started", count=len(started))
        return len(started)

    # --- expiry (TASKS 4.6) ----------------------------------------------------------

    async def mark_expired(self, *, batch: int = 100) -> int:
        """Mark accepted entries without contact for longer than the expiry setting.

        Each is marked once: an ``Expiry`` event, which the webhooks turn into
        ``EntryExpired``. A successful retrieval clears the mark.
        """
        settings = await self._settings.get()
        expiry = settings.expiry
        if not expiry.enabled:
            return 0
        now = utcnow()
        cutoff = now - expiry.after
        marked: list[UUID] = []
        async with self._session_factory() as session, session.begin():
            rows = await session.scalars(
                select(IndexEntry)
                .where(
                    IndexEntry.permit == EntryPermit.ACCEPTED,
                    IndexEntry.expired_at.is_(None),
                    func.coalesce(IndexEntry.last_success_at, IndexEntry.created_at) < cutoff,
                )
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
            for entry in rows:
                entry.expired_at = now
                event = Event(
                    uuid=uuid4(),
                    type=EventType.EXPIRY,
                    related_to=entry.uuid,
                    payload={
                        "expiry": {
                            "lastContact": last_contact(entry).isoformat(),
                            "after": format_duration(expiry.after),
                            "hidden": expiry.hide,
                        }
                    },
                    created_at=now,
                    executed_at=now,
                    finished_at=now,
                )
                session.add(event)
                marked.append(event.uuid)
        for event_id in marked:
            self._webhooks.schedule_trigger(event_id)
        if marked:
            log.info("entries_expired", count=len(marked))
            self._notify(IndexChange("entries"))
        return len(marked)

    async def hides_expired(self) -> bool:
        settings = await self._settings.get()
        return settings.expiry.enabled and settings.expiry.hide

    # --- per-FDP options (TASKS 4.7) ------------------------------------------------

    async def update_options(
        self,
        entry_id: UUID,
        *,
        harvest_enabled: bool | None = None,
        harvest_interval: timedelta | None = None,
        clear_interval: bool = False,
        country: str | None = None,
        clear_country: bool = False,
        budget: dict[str, Any] | None = None,
        source_keep: list[dict[str, Any]] | None = None,
        harvest_directly: bool | None = None,
    ) -> IndexEntry:
        """Directory only (no harvest), the entry's own harvest interval, and its country.

        ``budget`` holds the keys given of ``run_pages``, ``walk_pages`` and
        ``origins`` (TASKS 15.7); ``None`` as a value returns to the default.
        ``source_keep``: a DCAT source's own rules (TASKS 12.4); ``[]`` returns to
        the network profile's. They apply from the next harvest. ``harvest_directly``:
        a child index's FDPs are read by the index itself, not copied through the
        child (TASKS 16.7, option a of the design); it applies at once, and the
        child is read again in the background.
        """
        async with self._session_factory() as session, session.begin():
            entry = await session.get(IndexEntry, entry_id)
            if entry is None:
                raise NotFound("Index entry not found")
            stop_harvest = harvest_enabled is False and entry.harvest_enabled
            if harvest_enabled is not None:
                entry.harvest_enabled = harvest_enabled
            if clear_interval:
                entry.harvest_interval_seconds = None
            elif harvest_interval is not None:
                entry.harvest_interval_seconds = int(harvest_interval.total_seconds())
            if clear_country:
                entry.country = None
            elif country is not None:
                entry.country = country
            for key, value in (budget or {}).items():
                setattr(entry, f"harvest_{key}", value or None)
            if source_keep is not None:
                entry.source_keep = source_keep or None
            switched = harvest_directly is not None and await self._switch_directly(
                session, entry, harvest_directly
            )
            # The child is read again in the background: a harvest may take minutes,
            # longer than a request should.
            harvest_id = self._new_harvest(session, entry_id, None).uuid if switched else None
        if harvest_id is not None:
            self.schedule_harvest(harvest_id)
        if stop_harvest:
            # Directory only: what was harvested leaves search and SPARQL.
            await self.delete_harvested(entry_id)
        return await self.get_entry(entry_id)

    @staticmethod
    async def _switch_directly(session: AsyncSession, entry: IndexEntry, directly: bool) -> bool:
        """Read a child's FDPs here, or copy them through it again; whether it changed."""
        if entry.kind != "index":
            raise BadRequest("Only a child index's FDPs can be harvested directly")
        child = await session.get(ChildIndex, entry.uuid)
        if child is None:
            child = ChildIndex(
                entry_uuid=entry.uuid,
                iri=entry.repository_uri or entry.client_url,
                directory="",
                indexes=[],
            )
            session.add(child)
        if child.harvest_directly == directly:
            return False
        child.harvest_directly = directly
        child.full_needed = True
        listed = select(IndexMembership.member_uuid).where(
            IndexMembership.child_uuid == entry.uuid, IndexMembership.depth == 1
        )
        members = await session.scalars(
            select(IndexEntry).where(IndexEntry.uuid.in_(listed), IndexEntry.direct.is_(False))
        )
        for member in members:
            if directly and member.through_uuid == entry.uuid:
                member.through_uuid = None
                member.next_check_at = None  # checked, then harvested, by the index
            elif not directly and member.through_uuid is None:
                member.through_uuid = entry.uuid
                await session.execute(
                    delete(HarvestWalk).where(HarvestWalk.entry_uuid == member.uuid)
                )
        return True

    async def child_index(self, entry_id: UUID) -> ChildIndex | None:
        async with self._session_factory() as session:
            return await session.get(ChildIndex, entry_id)

    async def memberships(self, entry_ids: list[UUID]) -> dict[UUID, list[IndexMembership]]:
        """Which indexes list each entry (TASKS 16.6), the nearest first."""
        found: dict[UUID, list[IndexMembership]] = {}
        if not entry_ids:
            return found
        async with self._session_factory() as session:
            for row in await session.scalars(
                select(IndexMembership)
                .where(IndexMembership.member_uuid.in_(entry_ids))
                .order_by(IndexMembership.depth, IndexMembership.index_iri)
            ):
                found.setdefault(row.member_uuid, []).append(row)
        return found

    async def index_tree(self) -> list[dict[str, Any]]:
        """The indexes below this one (TASKS 16.6): ``fdpindex.hierarchy.index_tree``."""
        async with self._session_factory() as session:
            return await index_tree(session)

    # --- location (TASKS 15.4) -------------------------------------------------------

    async def locate(self, entries: list[IndexEntry]) -> dict[UUID, tuple[str, str] | None]:
        """Each entry's country and the source that placed it (``fdpindex.geo``)."""
        publishers = {
            str(p) for e in entries if (p := (e.repository_metadata or {}).get("publisher"))
        }
        countries: dict[str, str] = {}
        if publishers:
            async with self._session_factory() as session:
                for start in range(0, len(publishers), 500):
                    chunk = sorted(publishers)[start : start + 500]
                    rows = await session.execute(
                        select(Concept.iri, Concept.country).where(
                            Concept.iri.in_(chunk), Concept.country.is_not(None)
                        )
                    )
                    countries.update({str(iri): str(code) for iri, code in rows.all()})
        return {
            e.uuid: geo.locate(
                admin=e.country,
                stated=geo.country_of((e.repository_metadata or {}).get("country")),
                publisher=countries.get(str((e.repository_metadata or {}).get("publisher"))),
                server=e.server_country,
                domain=geo.domain_country(e.served_from or urlsplit(e.client_url).hostname),
            )
            for e in entries
        }

    # --- registration (TASKS 4.9) ---------------------------------------------------

    async def register(
        self,
        client_url: str,
        *,
        remote_addr: str | None,
        actor: str | None = None,
        permit: EntryPermit | None = None,
        harvest_enabled: bool | None = None,
        harvest_interval: timedelta | None = None,
        kind: str = "fdp",
    ) -> Registration:
        """Register an FDP and retrieve its root metadata now; return the outcome.

        Visitors go through the ping intake (deny list, rate limit, approval
        policy); ``actor`` is an administrator, whose registration is an admin
        trigger. Either way the retrieval runs here rather than in the
        background, so the caller sees its result; harvests follow as usual.
        An administrator's ``permit`` and options apply before the retrieval, so
        a directory-only entry is never harvested.
        """
        if actor is None:
            outcome = await self.accept_ping(
                client_url,
                remote_addr=remote_addr,
                method="POST",
                path="/index/register",
                headers={},
                body=None,
                kind=kind,
            )
            trigger_id, entry_id, new_entry = outcome.event_id, outcome.entry_id, outcome.new_entry
        else:
            async with self._session_factory() as session:
                existing = await _known_entry(session, client_url)
            trigger_id = await self.admin_trigger(
                client_url, actor=actor, remote_addr=remote_addr, kind=kind
            )
            new_entry = existing is None
            entry_id = (await self.get_event(trigger_id)).related_to
            assert entry_id is not None
            async with self._session_factory() as session, session.begin():
                entry = await session.get(IndexEntry, entry_id)
                assert entry is not None
                if permit is not None:
                    entry.permit = permit
                if harvest_enabled is not None:
                    entry.harvest_enabled = harvest_enabled
                if harvest_interval is not None:
                    entry.harvest_interval_seconds = int(harvest_interval.total_seconds())
        self._webhooks.schedule_trigger(trigger_id)
        retrieval_id = uuid4()
        async with self._session_factory() as session, session.begin():
            session.add(
                Event(
                    uuid=retrieval_id,
                    type=EventType.METADATA_RETRIEVAL,
                    triggered_by=trigger_id,
                    related_to=entry_id,
                    payload={
                        "metadataRetrieval": {"error": None, "exchange": None, "metadata": None}
                    },
                    created_at=utcnow(),
                )
            )
        await self.run_retrieval(retrieval_id)
        retrieval = await self.get_event(retrieval_id)
        entry = await self.get_entry(entry_id)
        detail = (retrieval.payload or {}).get("metadataRetrieval") or {}
        return Registration(
            entry=entry,
            new_entry=new_entry,
            retrieved=retrieval.executed_at is not None,
            error=detail.get("error"),
        )

    async def current_profile(self) -> NetworkProfile:
        return (
            await self.network_profile() if self.network_profile is not None else NetworkProfile()
        )

    async def source_selection(
        self, entry_rules: list[dict[str, Any]], settings: IndexSettings | None = None
    ) -> Selection | None:
        """What a DCAT source keeps (TASKS 12.4): None keeps everything.

        With the setting ``filter``: the source's own rules, else the network
        profile's; no rules keep everything. Rules that no longer resolve (a
        prefix taken out of the profile) are logged and fall back the same way.
        """
        settings = settings or await self._settings.get()
        if settings.sources.selection != "filter":
            return None
        profile = await self.current_profile()
        rules = profile.sources.keep
        if entry_rules:
            try:
                rules = [KeepRule.model_validate(r) for r in entry_rules]
            except ValueError as err:
                log.warning("source_rules_invalid", error=str(err))
        try:
            return build(rules, profile.expand)
        except ValueError as err:
            log.warning("source_rules_unresolved", error=str(err))
            return None

    # --- harvest -------------------------------------------------------------------

    def schedule_harvest(self, harvest_id: UUID) -> None:
        self._jobs.submit(f"harvest:{harvest_id}", lambda: self.run_harvest(harvest_id))

    async def harvest_entry(self, entry_id: UUID, *, triggered_by: UUID | None = None) -> UUID:
        """Record a ``Harvest`` event for ``entry_id`` and run it now; return the event."""
        async with self._session_factory() as session, session.begin():
            event = self._new_harvest(session, entry_id, triggered_by)
        await self.run_harvest(event.uuid)
        return event.uuid

    @staticmethod
    def _new_harvest(session: AsyncSession, entry_id: UUID, triggered_by: UUID | None) -> Event:
        event = Event(
            uuid=uuid4(),
            type=EventType.HARVEST,
            triggered_by=triggered_by,
            related_to=entry_id,
            payload={"harvest": {}},
            created_at=utcnow(),
        )
        session.add(event)
        return event

    async def run_harvest(self, harvest_id: UUID) -> None:
        """Run a recorded ``Harvest``; one harvest per entry at a time.

        A harvest asked for while another one of the same entry runs is done by
        the running one's next pass, and both events get that pass's result.
        """
        async with self._session_factory() as session:
            event = await session.get(Event, harvest_id)
            if event is None or event.finished_at is not None or event.related_to is None:
                return
            entry_id = event.related_to
        self._harvest_waiting.setdefault(entry_id, set()).add(harvest_id)
        lock = self._harvest_locks.setdefault(entry_id, asyncio.Lock())
        if lock.locked():
            return
        async with lock:
            while self._harvest_waiting.get(entry_id):
                await self._harvest_once(entry_id, self._harvest_waiting.pop(entry_id))
        self._harvest_locks.pop(entry_id, None)

    async def _harvest_once(self, entry_id: UUID, harvest_ids: set[UUID]) -> None:
        """One run of the entry's walk (TASKS 15.7): a new walk, or the next run of one.

        A run reads up to its budget and stores what it read. While pages are
        queued the walk continues ``harvest_continue_seconds`` later (or when
        the FDP's ``Retry-After`` says), through :meth:`schedule_due_walks`.
        Only the run that ends the walk removes nodes no longer listed, and only
        when the walk reached everything below the pages it read.
        """
        started = utcnow()
        async with self._session_factory() as session, session.begin():
            entry = await session.get(IndexEntry, entry_id)
            kind = entry.kind if entry is not None else "fdp"
            through = entry.through_uuid if entry is not None else None
            if kind != "index" and through is None:
                for event in await session.scalars(
                    select(Event).where(Event.uuid.in_(harvest_ids))
                ):
                    event.executed_at = started
            accepted = entry is not None and entry.permit is EntryPermit.ACCEPTED
            client_url = entry.client_url if entry is not None else ""
            dcat = entry is not None and entry.kind == "dcat"
            run_pages = (entry.harvest_run_pages if entry else None) or self._harvest_max_nodes
            walk_pages = (
                entry.harvest_walk_pages if entry else None
            ) or self._harvest_walk_max_nodes
            origins = list((entry.harvest_origins if entry else None) or [])
            walk = await session.get(HarvestWalk, entry_id)
            walk_started = walk.started_at if walk is not None else started
            queue = list(walk.queue) if walk is not None else None
            already = walk.pages if walk is not None else 0
            known: dict[str, KnownNode] = {}
            read_in_walk: set[str] = set()
            for node in await session.scalars(
                select(HarvestedNode).where(HarvestedNode.entry_uuid == entry_id)
            ):
                iri = str(node.node_iri)
                known[iri] = KnownNode(
                    ntriples=node.ntriples,
                    content_hash=node.content_hash,
                    etag=node.http_etag,
                    last_modified=node.http_last_modified,
                )
                if walk is not None and node.harvested_at >= walk_started:
                    read_in_walk.add(iri)
            seen = {*read_in_walk, *(walk.failed if walk is not None else {})}
            documents: dict[str, KnownDocument] = {}
            docs_in_walk = False
            entry_rules = list(entry.source_keep or []) if entry is not None else []
            if dcat:
                for doc in await session.scalars(
                    select(SourceDocument).where(SourceDocument.entry_uuid == entry_id)
                ):
                    documents[doc.url] = KnownDocument(
                        etag=doc.etag,
                        last_modified=doc.last_modified,
                        content_hash=doc.content_hash,
                        resources=tuple(doc.resources),
                        links=tuple(doc.links),
                        next=tuple(doc.next_pages),
                        selection=doc.selection,
                    )
                    if walk is not None and doc.fetched_at >= walk_started:
                        seen.add(doc.url)
                        docs_in_walk = True
        if kind == "index":
            await self._harvest_index(entry_id, harvest_ids)
            return
        if through is not None:
            # Copied through a child index: the child's harvest brings it (TASKS 16.4).
            await self._finish_harvest(
                harvest_ids, {"outcome": "skipped", "copiedThrough": str(through)}
            )
            return
        if not accepted:
            await self._finish_harvest(harvest_ids, {"outcome": "skipped"})
            return
        settings = await self._settings.get()
        timeout = min(settings.retrieval.timeout.total_seconds(), self._harvest_node_timeout)
        result: HarvestResult
        if dcat:
            selection = await self.source_selection(entry_rules, settings)
            result = await read_dcat(
                self._outbound,
                client_url,
                genid=genid_base(self._public_url, entry_id),
                timeout_seconds=timeout,
                max_nodes=max(1, min(run_pages, walk_pages - already)),
                max_bytes=self._harvest_max_bytes,
                max_seconds=self._harvest_max_seconds,
                dump_max_bytes=self._dcat_dump_max_bytes,
                known=known,
                documents=documents,
                queue=queue,
                seen=seen,
                read_in_walk=read_in_walk,
                origins=origins,
                selection=selection,
            )
        else:
            result = await harvest(
                self._outbound,
                client_url,
                timeout_seconds=timeout,
                max_nodes=max(1, min(run_pages, walk_pages - already)),
                max_bytes=self._harvest_max_bytes,
                max_seconds=self._harvest_max_seconds,
                known=known,
                queue=queue,
                seen=seen,
                origins=origins,
            )
        now = utcnow()
        added: set[str] = set()
        changed: set[str] = set()
        removed: set[str] = set()
        stale = 0
        async with self._session_factory() as session, session.begin():
            entry = await session.get(IndexEntry, entry_id)
            if entry is None or entry.permit is not EntryPermit.ACCEPTED:
                await session.execute(delete(HarvestWalk).where(HarvestWalk.entry_uuid == entry_id))
                await self._finish_harvest(harvest_ids, {"outcome": "skipped"}, session=session)
                return
            # Upsert by node IRI, so unchanged nodes keep their rows and derived
            # stores learn exactly what changed.
            existing = {
                node.node_iri: node
                for node in (
                    await session.scalars(
                        select(HarvestedNode).where(HarvestedNode.entry_uuid == entry_id)
                    )
                )
            }
            fresh = {node.node_iri: node for node in result.nodes}
            for iri, node in fresh.items():
                row = existing.get(iri)
                if row is None:
                    added.add(iri)
                    session.add(
                        HarvestedNode(
                            entry_uuid=entry_id,
                            node_iri=iri,
                            ntriples=node.ntriples,
                            content_hash=node.content_hash,
                            harvested_at=now,
                            http_etag=node.etag,
                            http_last_modified=node.last_modified,
                        )
                    )
                    continue
                row.harvested_at = now
                row.http_etag = node.etag
                row.http_last_modified = node.last_modified
                row.stale_since = None
                row.fetch_error = None
                row.derived_from = None  # read here now, no longer a child's copy
                if row.content_hash != node.content_hash:
                    changed.add(iri)
                    row.ntriples = node.ntriples
                    row.content_hash = node.content_hash
            read_in_walk |= set(fresh)
            await _keep_documents(session, entry_id, result, now)
            # The FDP says these do not exist (404, 410): remove them whatever else happened.
            gone = result.gone & set(existing)
            if gone:
                removed |= gone
                await session.execute(
                    delete(HarvestedNode).where(
                        HarvestedNode.entry_uuid == entry_id, HarvestedNode.node_iri.in_(gone)
                    )
                )
            # A page that failed keeps its stored version, marked stale (TASKS 1.14).
            for iri, reason in result.failed.items():
                row = existing.get(iri)
                if row is not None:
                    row.stale_since = row.stale_since or now
                    row.fetch_error = reason[:512]
                    stale += 1

            walk = await session.get(HarvestWalk, entry_id)
            if walk is None:
                walk = HarvestWalk(
                    entry_uuid=entry_id,
                    started_at=walk_started,
                    runs=0,
                    pages=0,
                    queue=[],
                    failed={},
                    unreached=False,
                    skipped_off_origin=0,
                )
                session.add(walk)
            walk.runs += 1
            # The walk's public record (TASKS 15.3), made by its first run.
            record = await session.get(HarvestRecord, walk.harvest_id) if walk.harvest_id else None
            if record is None:
                record = _new_record(entry_id, walk_started)
                session.add(record)
                walk.harvest_id = record.id
            # A DCAT source's documents are pages too (paging that restates one catalogue
            # stores no new resource): the walk's ceiling counts the larger.
            walk.pages += max(len(result.nodes) + len(result.failed), len(result.documents))
            walk.failed = {**walk.failed, **{k: v[:200] for k, v in result.failed.items()}}
            walk.unreached = walk.unreached or bool(result.unreached_below)
            walk.skipped_off_origin += result.skipped_off_origin
            walk.queue = list(result.queue)
            at_ceiling = bool(result.queue) and walk.pages >= walk_pages
            # A run that read nothing because the FDP keeps asking the index to wait: a
            # walk that made no progress for a day ends, partial, removing nothing.
            stalled = (
                bool(result.queue)
                and not result.nodes
                and not result.failed
                and now - walk.started_at > STALLED_WALK_ENDS_AFTER
            )
            if stalled:
                first = result.queue[0]
                walk.failed = {
                    **walk.failed,
                    first: "Timeout: the page kept timing out"
                    if result.timed_out
                    else "the FDP kept asking the index to wait (HTTP 429 or 503)",
                }
                walk.unreached = True
            finished = not result.queue or at_ceiling or stalled
            continues_at: datetime | None = None
            if not finished:
                wait = self._harvest_continue_seconds
                if result.retry_after:
                    wait = max(wait, result.retry_after)
                continues_at = now + timedelta(seconds=wait)
                walk.continue_at = continues_at
                outcome = "in progress"
            else:
                missing = set(existing) - read_in_walk - set(walk.failed) - removed
                # A DCAT source whose selection kept nothing still read its documents.
                # Documents that gave nothing at all, with nothing left out by the
                # selection, are a source answering empty (a portal reindexing, a search
                # backend down): what it had is kept, as if not reached.
                left_out = result.left_out + sum(
                    int(run.get("leftOut") or 0) for run in record.runs or []
                )
                answered_empty = (
                    not read_in_walk and bool(existing) and not left_out and not at_ceiling
                )
                read_any = bool(read_in_walk) or (
                    (docs_in_walk or bool(result.documents)) and not answered_empty
                )
                if read_any and not at_ceiling and not walk.unreached:
                    # The walk reached everything below the pages it read: what it
                    # did not find is no longer listed.
                    removed |= missing
                    if dcat:  # documents the walk no longer reached
                        await session.execute(
                            delete(SourceDocument).where(
                                SourceDocument.entry_uuid == entry_id,
                                SourceDocument.fetched_at < walk_started,
                            )
                        )
                    if missing:
                        await session.execute(
                            delete(HarvestedNode).where(
                                HarvestedNode.entry_uuid == entry_id,
                                HarvestedNode.node_iri.in_(missing),
                            )
                        )
                else:
                    reason = (
                        "not reached: the walk stopped at its ceiling"
                        if at_ceiling
                        else "not reached: the source answered without any resource"
                        if answered_empty and not walk.failed
                        else "not reached: a page above it could not be fetched"
                    )
                    for iri in missing:
                        row = existing[iri]
                        row.stale_since = row.stale_since or now
                        row.fetch_error = reason
                        stale += 1
                complete = read_any and not walk.failed and not at_ceiling
                outcome = "complete" if complete else "partial" if read_any else "failed"
                # What the walk found, for the metadata health report (TASKS 15.8).
                summary = {
                    "failed": dict(list(walk.failed.items())[:MAX_HEALTH_FAILURES]),
                    "unread": len(result.queue),
                    "offSite": walk.skipped_off_origin,
                    "atCeiling": at_ceiling,
                    "complete": complete,
                }
                health = await session.get(MetadataHealth, entry_id)
                if health is None:
                    session.add(
                        MetadataHealth(entry_uuid=entry_id, walk=summary, walk_finished_at=now)
                    )
                else:
                    health.walk = summary
                    health.walk_finished_at = now
                if walk in session.new:  # a walk done in one run is never stored
                    session.expunge(walk)
                else:
                    await session.delete(walk)
            _record_run(
                record,
                run=walk.runs,
                started=started,
                ended=now,
                read=len(fresh),
                added=len(added),
                changed=len(changed),
                removed=len(removed),
                # Unchanged, by an HTTP 304 or by the content hash (fdp-o:pagesNotModified).
                not_modified=max(0, len(fresh) - len(added) - len(changed)),
                failed=len(result.failed),
                left_out=result.left_out,
            )
            if finished:
                record.ended_at = now
                record.outcome = outcome
                record.at_ceiling = at_ceiling
                if outcome != "complete":
                    reason = next(iter(walk.failed.values()), None)
                    record.failure_reason = reason or (
                        "stopped at the page limit" if at_ceiling else None
                    )
            failed = dict(list(result.failed.items())[:MAX_REPORTED_FAILURES])
            await self._finish_harvest(
                harvest_ids,
                {
                    "outcome": outcome,
                    "nodes": len(fresh),
                    "notModified": result.not_modified,
                    "added": len(added),
                    "changed": len(changed),
                    "removed": len(removed),
                    "stale": stale,
                    "failedCount": len(result.failed),
                    "failed": failed,
                    "limitReached": result.limit_reached,
                    "skippedOffOrigin": result.skipped_off_origin,
                    "leftOut": result.left_out,
                    "seconds": round((utcnow() - started).total_seconds(), 1),
                    "harvestId": str(record.id),
                    "walk": {
                        "startedAt": _instant(walk_started),
                        "run": walk.runs,
                        "pages": walk.pages,
                        "queued": len(result.queue),
                        "continuesAt": _instant(continues_at),
                        "atCeiling": at_ceiling,
                        "retryAfter": result.retry_after,
                        "timedOut": result.timed_out,
                        "stalled": stalled,
                    },
                },
                session=session,
            )
        log.info(
            "harvested",
            client_url=client_url,
            outcome=outcome,
            nodes=len(fresh),
            not_modified=result.not_modified,
            added=len(added),
            changed=len(changed),
            removed=len(removed),
            stale=stale,
            queued=len(result.queue),
        )
        changes = HarvestChanges(frozenset(added), frozenset(changed), frozenset(removed))
        if fresh or removed:
            self._notify(IndexChange("harvested", entry_id, changes))
        if finished:
            self._notify(IndexChange("walked", entry_id))

    # --- child indexes (TASKS 16.3 to 16.5; design note hierarchy) -----------------------

    async def ping_parents(self) -> int:
        """Ping the parent indexes that are due, as an FDP pings its index (TASKS 16.4).

        Each gets ``{"clientUrl": <this index's root>}`` when the index starts and
        every ``parent_ping_seconds`` after; a failed ping is tried again an hour
        later. Returns how many were pinged.
        """
        if not self._parents or self.own_iri is None:
            return 0
        now = time.monotonic()
        due = [
            parent
            for parent in self._parents
            if parent not in self._parents_pinged
            or now - self._parents_pinged[parent] >= self._parent_ping_seconds
        ]
        for parent in due:
            self._parents_pinged[parent] = now
            try:
                response = await self._outbound.request(
                    "POST",
                    parent,
                    timeout_seconds=30,
                    headers={"Content-Type": "application/json", "Accept": "application/json"},
                    content=json.dumps({"clientUrl": self.own_iri}),
                )
            except OutboundError as err:
                log.warning("parent_ping_failed", parent=parent, error=err.message)
                self._parents_pinged[parent] = now - self._parent_ping_seconds + 3600
                continue
            if not 200 <= response.status < 300:
                log.warning("parent_ping_refused", parent=parent, status=response.status)
                self._parents_pinged[parent] = now - self._parent_ping_seconds + 3600
            else:
                log.info("parent_pinged", parent=parent, status=response.status)
        return len(due)

    async def _read_description(self, client_url: str) -> tuple[Description | None, str | None]:
        """A child's description (``GET /`` in RDF), or why it could not be read."""
        settings = await self._settings.get()
        try:
            response = await self._outbound.request(
                "GET",
                client_url,
                timeout_seconds=settings.retrieval.timeout.total_seconds(),
                headers={"Accept": ACCEPT},
            )
        except OutboundError as err:
            return None, err.message
        if not 200 <= response.status < 300:
            return None, f"HTTP {response.status}"
        if response.truncated:
            return None, "response too large"
        try:
            graph = await asyncio.to_thread(
                parse_rdf, response.body, response.content_type, client_url
            )
        except RdfParseError:
            return None, "cannot parse its description"
        found = describe(graph, client_url, own=self.own_iri)
        return (found, None) if found is not None else (None, "the URL does not describe an index")

    async def _harvest_index(self, entry_id: UUID, harvest_ids: set[UUID]) -> None:
        """One run of a child index's harvest (design note hierarchy §4.5).

        The first run reads the child's description and brings what it lists up
        to date (:meth:`_sync_members`). Unless the index reads the child's FDPs
        itself, runs then read the child's catalogue feed: what changed since the
        last read, or all of it every ``FULL_READ_EVERY`` reads and whenever FDPs
        changed hands. Each copy is stored under the FDP or source it came from
        (``prov:hadPrimarySource``); a copy that names none is the child's own.
        While pages remain, the harvest goes on like a walk; the run that ends a
        full read without failures removes the copies it no longer saw.
        """
        started = utcnow()
        if self.own_iri is None and not self._warned_no_iri:
            # Without its own IRI the index cannot recognise itself in a child's chains:
            # cycles (A indexes B, B indexes A) are then cut only by the depth limit.
            log.warning("index_children_without_public_url", hint="set FDPINDEX_PUBLIC_URL")
            self._warned_no_iri = True
        async with self._session_factory() as session, session.begin():
            for event in await session.scalars(select(Event).where(Event.uuid.in_(harvest_ids))):
                event.executed_at = started
            entry = await session.get(IndexEntry, entry_id)
            accepted = entry is not None and entry.permit is EntryPermit.ACCEPTED
            client_url = entry.client_url if entry is not None else ""
            walk = await session.get(HarvestWalk, entry_id)
            queue = list(walk.queue) if walk is not None else []
        if not accepted:
            await self._finish_harvest(harvest_ids, {"outcome": "skipped"})
            return
        removed_entries: list[UUID] = []
        reason: str | None = None
        if not queue:
            description, reason = await self._read_description(client_url)
            if description is not None:
                async with self._session_factory() as session, session.begin():
                    synced = await self._sync_members(session, entry_id, description)
                    child = await session.get(ChildIndex, entry_id) if synced is not None else None
                    if child is None:
                        pass  # rejected or deleted while its description was read
                    elif child.harvest_directly:
                        reason = None
                    elif child.feed is None:
                        reason = "the index publishes no catalogue feed (search is off there)"
                    elif not same_site(child.feed, client_url):
                        # The feed is read where the child answers, not where it points.
                        reason = f"the catalogue feed is on another site: {child.feed[:200]}"
                    else:
                        full = (
                            child.full_needed
                            or child.read_since is None
                            or child.reads_since_full + 1 >= FULL_READ_EVERY
                        )
                        child.reading_full = full
                        # A margin for clocks and for records changed while the last read ran.
                        since = None if full else child.read_since - timedelta(minutes=5)  # pyright: ignore[reportOptionalOperand]
                        queue = [feed_url(child.feed, since=since)]
                if synced is None:
                    await self._finish_harvest(harvest_ids, {"outcome": "skipped"})
                    return
                removed_entries = synced
            for removed in removed_entries:
                self._notify(IndexChange("removed", removed))
            if removed_entries or description is not None:
                self._notify(IndexChange("entries"))
            if not queue:
                await self._finish_index_harvest(entry_id, harvest_ids, started, reason)
                return
        settings = await self._settings.get()
        timeout = min(settings.retrieval.timeout.total_seconds(), self._harvest_node_timeout)
        read = await read_feed(
            self._outbound,
            queue[0],
            own=self.own_iri,
            genid=genid_base(self._public_url, entry_id),
            timeout_seconds=timeout,
            max_seconds=self._harvest_max_seconds,
            max_bytes=self._harvest_max_bytes,
        )
        await self._store_copies(entry_id, harvest_ids, started, read)

    async def _sync_members(
        self, session: AsyncSession, child_id: UUID, description: Description
    ) -> list[UUID] | None:
        """Bring what a child lists up to date; return the entries that left the index,
        or None when the child is no longer accepted.

        An FDP or source the index does not know becomes an accepted entry
        (decision 3: all the child accepts), read through the child, or by the
        index itself when it harvests the child's FDPs directly. One the index
        knows stays one entry (TASKS 16.5): registered here, it is read here; read
        through another child, it moves only when this child read it more than a
        day more recently. A rejected one stays rejected: that is how an
        administrator leaves out single FDPs. What the child no longer lists
        loses this membership after :data:`MISSES_BEFORE_RELEASE` readings in a
        row (one short or empty answer removes nothing), and then leaves the index
        when nothing else lists it. A child's ``fdp-o:fetchedAt`` counts up to now.
        """
        now = utcnow()
        # The child is read again under a lock: one rejected or deleted while its
        # description was read must not have its members brought back.
        accepted = await session.scalar(
            select(IndexEntry.uuid)
            .where(IndexEntry.uuid == child_id, IndexEntry.permit == EntryPermit.ACCEPTED)
            .with_for_update()
        )
        if accepted is None:
            return None
        child = await session.get(ChildIndex, child_id)
        if child is None:
            child = ChildIndex(entry_uuid=child_id, iri=description.iri, directory="", indexes=[])
            session.add(child)
        child.iri = description.iri
        child.directory = description.directory
        child.feed = description.feed
        child.indexes = [node.view() for node in description.indexes]
        child.dropped = description.dropped
        level = depths(description)
        rows: dict[UUID, list[IndexMembership]] = {}
        for row in await session.scalars(
            select(IndexMembership).where(IndexMembership.child_uuid == child_id)
        ):
            rows.setdefault(row.member_uuid, []).append(row)
        listed: set[UUID] = set()
        for member in description.members:
            if member.fetched_at is not None and member.fetched_at > now:
                member = replace(member, fetched_at=now)
            entry = await _known_entry(session, member.url)
            if entry is None:
                entry = IndexEntry(
                    uuid=uuid4(),
                    client_url=member.url,
                    kind=member.kind,
                    state=EntryState.UNKNOWN,
                    permit=EntryPermit.ACCEPTED,
                    direct=False,
                    through_uuid=None if child.harvest_directly else child_id,
                    created_at=now,
                    updated_at=now,
                    repository_metadata={},
                )
                session.add(entry)
                await session.flush()
                if not child.harvest_directly:
                    child.full_needed = True
            elif entry.uuid == child_id or entry.kind != member.kind or entry.uuid in listed:
                continue
            listed.add(entry.uuid)
            if not entry.direct and entry.through_uuid not in (None, child_id):
                if await self._fresher(session, entry, member.fetched_at):
                    entry.through_uuid = child_id
                    child.full_needed = True
            elif not entry.direct and child.harvest_directly and entry.through_uuid == child_id:
                entry.through_uuid = None  # read by the index itself from now on
                entry.next_check_at = None
            if entry.through_uuid == child_id:
                _apply_child_state(entry, member, now)
            for row in rows.pop(entry.uuid, []):
                await session.delete(row)
            await session.flush()
            paths = {v: level.get(v, 2) for v in member.via}
            paths[description.iri] = 1
            for index, depth in paths.items():
                session.add(
                    IndexMembership(
                        member_uuid=entry.uuid,
                        child_uuid=child_id,
                        index_iri=index,
                        depth=depth,
                        state=member.state if depth == 1 else None,
                        record_iri=member.record if depth == 1 else None,
                        fetched_at=member.fetched_at if depth == 1 else None,
                        seen_at=now,
                    )
                )
        child.members = len(listed)
        gone: list[UUID] = []
        for member_id, member_rows in rows.items():
            missed = max(row.missed for row in member_rows) + 1
            if missed < MISSES_BEFORE_RELEASE:
                for row in member_rows:
                    row.missed = missed
                continue
            gone.append(member_id)
            for row in member_rows:
                await session.delete(row)
        await session.flush()
        return await self._release(session, child_id, gone)

    @staticmethod
    async def _fresher(session: AsyncSession, entry: IndexEntry, fetched: datetime | None) -> bool:
        """Whether a child read ``entry`` more than a day after the child it comes through.
        One that says nothing of when it read it is not taken over by a date."""
        if fetched is None or entry.through_uuid is None:
            return False
        current = await session.scalar(
            select(IndexMembership.fetched_at).where(
                IndexMembership.member_uuid == entry.uuid,
                IndexMembership.child_uuid == entry.through_uuid,
                IndexMembership.depth == 1,
            )
        )
        return current is not None and fetched > current + timedelta(days=1)

    async def _release(
        self, session: AsyncSession, child_id: UUID, members: list[UUID]
    ) -> list[UUID]:
        """Entries a child no longer lists: another child takes over the copies, or they
        leave the index unless registered here or rejected. A rejected one stays, read
        by no one, so the rejection holds if a child lists it again. Returns the
        entries removed."""
        removed: list[UUID] = []
        for member_id in members:
            entry = await session.get(IndexEntry, member_id)
            if entry is None or entry.direct:
                continue
            other = await session.scalar(
                select(IndexMembership.child_uuid)
                .where(
                    IndexMembership.member_uuid == member_id,
                    IndexMembership.child_uuid != child_id,
                    IndexMembership.depth == 1,
                )
                .order_by(IndexMembership.missed, IndexMembership.fetched_at.desc().nulls_last())
                .limit(1)
            )
            if other is None and entry.permit is EntryPermit.REJECTED:
                entry.through_uuid = None
            elif other is None:
                await session.execute(delete(Event).where(Event.related_to == member_id))
                await session.delete(entry)
                removed.append(member_id)
            elif entry.through_uuid == child_id:
                entry.through_uuid = other
                taker = await session.get(ChildIndex, other)
                if taker is not None:
                    taker.full_needed = True
        return removed

    async def _release_all(self, child_id: UUID) -> None:
        """A child rejected or deleted: what only it listed leaves the index."""
        async with self._session_factory() as session, session.begin():
            members = list(
                await session.scalars(
                    select(IndexMembership.member_uuid)
                    .where(IndexMembership.child_uuid == child_id)
                    .distinct()
                )
            )
            await session.execute(
                delete(IndexMembership).where(IndexMembership.child_uuid == child_id)
            )
            removed = await self._release(session, child_id, members)
            await session.execute(delete(ChildIndex).where(ChildIndex.entry_uuid == child_id))
        for member_id in removed:
            self._notify(IndexChange("removed", member_id))
        if members:
            self._notify(IndexChange("entries"))

    async def _store_copies(
        self, child_id: UUID, harvest_ids: set[UUID], started: datetime, read: FeedRead
    ) -> None:
        """Store one run's copies under their entries, and keep the harvest's books."""
        now = utcnow()
        touched: dict[UUID, tuple[set[str], set[str], set[str]]] = {}
        skipped = 0
        async with self._session_factory() as session, session.begin():
            child_entry = await session.get(IndexEntry, child_id)
            child = await session.get(ChildIndex, child_id)
            if (
                child_entry is None
                or child is None
                or child_entry.permit is not EntryPermit.ACCEPTED
            ):
                await session.execute(delete(HarvestWalk).where(HarvestWalk.entry_uuid == child_id))
                await self._finish_harvest(harvest_ids, {"outcome": "skipped"}, session=session)
                return
            owners: dict[str, UUID] = {}
            through: set[UUID] = {child_id}
            for member in await session.scalars(
                select(IndexEntry).where(IndexEntry.through_uuid == child_id)
            ):
                through.add(member.uuid)
                if member.permit is not EntryPermit.ACCEPTED or not member.harvest_enabled:
                    # Rejected, waiting, or directory only: nothing is stored, and a
                    # full read removes what was (decision 3 of the design note).
                    continue
                owners[member.client_url] = member.uuid
                if member.repository_uri:
                    owners[member.repository_uri] = member.uuid
            fresh: dict[UUID, dict[str, Copy]] = {}
            for copy in read.copies:
                if copy.member is None:
                    owner = child_id
                else:
                    found = owners.get(copy.member)
                    if found is None:
                        skipped += 1  # read here or elsewhere, rejected, or not listed
                        continue
                    owner = found
                fresh.setdefault(owner, {})[copy.iri] = copy
            for owner, copies in fresh.items():
                graphs = await asyncio.to_thread(_serialise_copies, copies)
                existing = {
                    node.node_iri: node
                    for node in await session.scalars(
                        select(HarvestedNode).where(
                            HarvestedNode.entry_uuid == owner,
                            HarvestedNode.node_iri.in_(list(copies)),
                        )
                    )
                }
                added, changed = set[str](), set[str]()
                for iri, node in graphs.items():
                    row = existing.get(iri)
                    if row is None:
                        added.add(iri)
                        session.add(
                            HarvestedNode(
                                entry_uuid=owner,
                                node_iri=iri,
                                ntriples=node.ntriples,
                                content_hash=node.content_hash,
                                harvested_at=now,
                                derived_from=copies[iri].record,
                            )
                        )
                        continue
                    row.harvested_at = now
                    row.stale_since = None
                    row.fetch_error = None
                    row.derived_from = copies[iri].record
                    if row.content_hash != node.content_hash:
                        changed.add(iri)
                        row.ntriples = node.ntriples
                        row.content_hash = node.content_hash
                touched[owner] = (added, changed, set())

            walk = await session.get(HarvestWalk, child_id)
            if walk is None:
                walk = HarvestWalk(
                    entry_uuid=child_id,
                    started_at=started,
                    runs=0,
                    pages=0,
                    queue=[],
                    failed={},
                    unreached=False,
                    skipped_off_origin=0,
                )
                session.add(walk)
            walk.runs += 1
            record = await session.get(HarvestRecord, walk.harvest_id) if walk.harvest_id else None
            if record is None:
                record = _new_record(child_id, walk.started_at)
                session.add(record)
                walk.harvest_id = record.id
            walk.pages += read.pages
            if read.failed:
                walk.failed = {**walk.failed, read.failed.split(": ", 1)[0]: read.failed[:200]}
            finished = read.next is None
            continues_at: datetime | None = None
            removed_count = 0
            if read.next is not None:
                walk.queue = [read.next]
                wait = max(self._harvest_continue_seconds, read.retry_after or 0)
                continues_at = now + timedelta(seconds=wait)
                walk.continue_at = continues_at
                outcome = "in progress"
            else:
                complete = not walk.failed
                if complete and child.reading_full:
                    # A full read saw everything the child republishes: the rest is gone.
                    for owner in through:
                        gone = set(
                            await session.scalars(
                                select(HarvestedNode.node_iri).where(
                                    HarvestedNode.entry_uuid == owner,
                                    HarvestedNode.harvested_at < walk.started_at,
                                )
                            )
                        )
                        if gone:
                            await session.execute(
                                delete(HarvestedNode).where(
                                    HarvestedNode.entry_uuid == owner,
                                    HarvestedNode.node_iri.in_(gone),
                                )
                            )
                            added, changed, _ = touched.get(owner, (set(), set(), set()))
                            touched[owner] = (added, changed, gone)
                            removed_count += len(gone)
                    child.last_full_at = now
                    child.reads_since_full = 0
                    child.full_needed = False
                elif complete:
                    child.reads_since_full += 1
                if complete:
                    child.read_since = walk.started_at
                outcome = "complete" if complete else "partial" if walk.pages else "failed"
                for owner in through - {child_id}:
                    member = await session.get(IndexEntry, owner)
                    if member is not None:
                        member.last_harvest_at = now
                for owner in touched:
                    health = await session.get(MetadataHealth, owner)
                    summary = {"complete": complete, "copiedThrough": str(child_id)}
                    if health is None:
                        session.add(
                            MetadataHealth(entry_uuid=owner, walk=summary, walk_finished_at=now)
                        )
                    else:
                        health.walk = summary
                        health.walk_finished_at = now
                if walk in session.new:
                    session.expunge(walk)
                else:
                    await session.delete(walk)
            added_count = sum(len(a) for a, _, _ in touched.values())
            changed_count = sum(len(c) for _, c, _ in touched.values())
            copies = sum(len(c) for c in fresh.values())
            _record_run(
                record,
                run=walk.runs,
                started=started,
                ended=now,
                read=copies,
                added=added_count,
                changed=changed_count,
                removed=removed_count,
                not_modified=max(0, copies - added_count - changed_count),
                failed=1 if read.failed else 0,
            )
            if finished:
                record.ended_at = now
                record.outcome = outcome
                if outcome != "complete":
                    record.failure_reason = (read.failed or "")[:512] or None
            await self._finish_harvest(
                harvest_ids,
                {
                    "outcome": outcome,
                    "nodes": copies,
                    "added": added_count,
                    "changed": changed_count,
                    "removed": removed_count,
                    "notModified": max(0, copies - added_count - changed_count),
                    "failedCount": 1 if read.failed else 0,
                    "failed": {read.failed.split(": ", 1)[0]: read.failed} if read.failed else {},
                    "index": {
                        "full": child.reading_full,
                        "pages": read.pages,
                        "records": read.records,
                        "dropped": read.dropped,
                        "skipped": skipped,
                        "entries": len(touched),
                    },
                    "seconds": round((utcnow() - started).total_seconds(), 1),
                    "harvestId": str(record.id),
                    "walk": {
                        "startedAt": _instant(walk.started_at),
                        "run": walk.runs,
                        "pages": walk.pages,
                        "queued": 0 if finished else 1,
                        "continuesAt": _instant(continues_at),
                        "retryAfter": read.retry_after,
                    },
                },
                session=session,
            )
        log.info(
            "index_harvested",
            child=str(child_id),
            outcome=outcome,
            copies=copies,
            entries=len(touched),
            skipped=skipped,
            dropped=read.dropped,
        )
        for owner, (added, changed, gone) in touched.items():
            changes = HarvestChanges(frozenset(added), frozenset(changed), frozenset(gone))
            if not changes.empty:
                self._notify(IndexChange("harvested", owner, changes))
        if finished:
            self._notify(IndexChange("walked", child_id))
            self._notify(IndexChange("entries"))

    async def _finish_index_harvest(
        self, child_id: UUID, harvest_ids: set[UUID], started: datetime, reason: str | None
    ) -> None:
        """A child's harvest that read no feed: its FDPs are read here, or it failed."""
        now = utcnow()
        async with self._session_factory() as session, session.begin():
            record = _new_record(child_id, started)
            record.ended_at = now
            record.outcome = "failed" if reason else "complete"
            record.failure_reason = reason[:512] if reason else None
            _record_run(
                record,
                run=1,
                started=started,
                ended=now,
                read=0,
                added=0,
                changed=0,
                removed=0,
                not_modified=0,
                failed=1 if reason else 0,
            )
            session.add(record)
            await self._finish_harvest(
                harvest_ids,
                {
                    "outcome": record.outcome,
                    "nodes": 0,
                    "failedCount": 1 if reason else 0,
                    "failed": {"": reason} if reason else {},
                    "index": {"full": False, "pages": 0, "directly": not reason},
                    "harvestId": str(record.id),
                },
                session=session,
            )
        self._notify(IndexChange("walked", child_id))

    async def schedule_due_walks(self, *, batch: int = 100) -> int:
        """Start the next run of every walk whose wait is over; return how many (TASKS 15.7).

        The claim pushes ``continue_at`` ahead by the longest a run may take, so
        a run that dies is retried, and replicas sweeping at once skip it.
        """
        now = utcnow()
        lease = timedelta(seconds=self._harvest_max_seconds * 2 + 60)
        started: list[UUID] = []
        async with self._session_factory() as session, session.begin():
            walks = await session.scalars(
                select(HarvestWalk)
                .where(HarvestWalk.continue_at.is_not(None), HarvestWalk.continue_at <= now)
                .order_by(HarvestWalk.continue_at)
                .limit(batch)
                .with_for_update(skip_locked=True)
            )
            for walk in walks:
                walk.continue_at = now + lease
                started.append(self._new_harvest(session, walk.entry_uuid, None).uuid)
        for event_id in started:
            self.schedule_harvest(event_id)
        if started:
            log.info("harvest_walks_continued", count=len(started))
        return len(started)

    async def _finish_harvest(
        self,
        harvest_ids: set[UUID],
        report: dict[str, Any],
        *,
        session: AsyncSession | None = None,
    ) -> None:
        async def write(active: AsyncSession) -> None:
            now = utcnow()
            for event in await active.scalars(select(Event).where(Event.uuid.in_(harvest_ids))):
                event.payload = {"harvest": report}
                event.executed_at = event.executed_at or now
                event.finished_at = now
                entry = await active.get(IndexEntry, event.related_to) if event.related_to else None
                if entry is not None:
                    entry.last_harvest_at = now

        if session is not None:
            await write(session)
            return
        async with self._session_factory() as active, active.begin():
            await write(active)

    async def delete_harvested(self, entry_id: UUID) -> None:
        async with self._session_factory() as session, session.begin():
            await session.execute(delete(HarvestedNode).where(HarvestedNode.entry_uuid == entry_id))
            await session.execute(delete(HarvestWalk).where(HarvestWalk.entry_uuid == entry_id))
            await session.execute(
                delete(MetadataHealth).where(MetadataHealth.entry_uuid == entry_id)
            )
            # The network's benchmark results on it (TASKS 15.10).
            await session.execute(
                delete(BenchmarkResult).where(BenchmarkResult.entry_uuid == entry_id)
            )
            await session.execute(delete(BenchmarkPlan).where(BenchmarkPlan.entry_uuid == entry_id))
            # A DCAT source's documents (TASKS 12.3): read again from scratch.
            await session.execute(
                delete(SourceDocument).where(SourceDocument.entry_uuid == entry_id)
            )
        self._notify(IndexChange("removed", entry_id))

    async def harvested_ntriples(self, entry_id: UUID) -> str:
        """The entry's harvested nodes as one N-Triples document, as stored."""
        async with self._session_factory() as session:
            entry = await session.get(IndexEntry, entry_id)
            if entry is None:
                raise NotFound("Index entry not found")
            rows = await session.execute(
                select(HarvestedNode.ntriples)
                .where(HarvestedNode.entry_uuid == entry_id)
                .order_by(HarvestedNode.node_iri)
            )
            return "".join(str(ntriples) for (ntriples,) in rows)

    async def harvested_graph(self, entry_id: UUID) -> Graph:
        text = await self.harvested_ntriples(entry_id)

        def parse() -> Graph:
            graph = Graph()
            graph.parse(data=text, format="nt")
            return graph

        return await asyncio.to_thread(parse)

    # --- metadata health (TASKS 15.8) --------------------------------------------------

    async def health_expectations_changed(self) -> None:
        """The network profile changed: every report is computed again (TASKS 15.9)."""
        async with self._session_factory() as session, session.begin():
            await session.execute(update(MetadataHealth).values(computed_at=None))

    async def metadata_health(self, entry_id: UUID) -> MetadataHealth | None:
        async with self._session_factory() as session:
            return await session.get(MetadataHealth, entry_id)

    async def health_reports(self, entry_ids: list[UUID]) -> dict[UUID, MetadataHealth]:
        """The computed reports of these entries."""
        if not entry_ids:
            return {}
        async with self._session_factory() as session:
            rows = await session.scalars(
                select(MetadataHealth).where(
                    MetadataHealth.entry_uuid.in_(entry_ids), MetadataHealth.report.is_not(None)
                )
            )
            return {row.entry_uuid: row for row in rows}

    async def schedule_health(self, *, batch: int = 2) -> int:
        """Compute the health reports that are due; return how many were started.

        Due: a walk ended after the report was computed, or an accepted FDP has
        harvested pages and no report (harvested before TASKS 15.8). An FDP whose
        walk is in progress waits for it to end.
        """
        started: list[UUID] = []
        async with self._session_factory() as session, session.begin():
            has_pages = (
                select(HarvestedNode.id).where(HarvestedNode.entry_uuid == IndexEntry.uuid).exists()
            )
            has_health = (
                select(MetadataHealth.entry_uuid)
                .where(MetadataHealth.entry_uuid == IndexEntry.uuid)
                .exists()
            )
            for entry_id in await session.scalars(
                select(IndexEntry.uuid).where(
                    IndexEntry.permit == EntryPermit.ACCEPTED,
                    has_pages,
                    ~has_health,
                )
            ):
                session.add(MetadataHealth(entry_uuid=entry_id, walk={}))
            walking = (
                select(HarvestWalk.entry_uuid)
                .where(HarvestWalk.entry_uuid == MetadataHealth.entry_uuid)
                .exists()
            )
            due = await session.scalars(
                select(MetadataHealth.entry_uuid)
                .where(
                    or_(
                        MetadataHealth.computed_at.is_(None),
                        MetadataHealth.computed_at < MetadataHealth.walk_finished_at,
                    ),
                    ~walking,
                )
                .order_by(MetadataHealth.walk_finished_at.desc().nulls_last())
                .limit(batch + len(self._health_running))
            )
            for entry_id in due:
                if entry_id not in self._health_running and len(started) < batch:
                    started.append(entry_id)
        for entry_id in started:
            self._health_running.add(entry_id)
            self._jobs.submit(
                f"metadata-health:{entry_id}", lambda eid=entry_id: self.compute_health(eid)
            )
        return len(started)

    async def compute_health(self, entry_id: UUID) -> None:
        """Compute an FDP's health report from its stored pages (``fdpindex.findings``).

        One that fails is marked computed all the same, until its next walk: picked
        again at every sweep, it would hold the batch's slots for the others.
        """
        started = utcnow()
        try:
            await self._compute_health(entry_id, started)
        except Exception:
            log.exception("metadata_health_failed", entry=str(entry_id))
            async with self._session_factory() as session, session.begin():
                health = await session.get(MetadataHealth, entry_id)
                if health is not None:
                    health.computed_at = started
        finally:
            self._health_running.discard(entry_id)

    async def _compute_health(self, entry_id: UUID, started: datetime) -> None:
        async with self._session_factory() as session:
            entry = await session.get(IndexEntry, entry_id)
            health = await session.get(MetadataHealth, entry_id)
            if entry is None or health is None:
                return
            client_url = entry.client_url
            # Copied through a child index: no walk of its own (TASKS 16.7).
            kind = "copied" if entry.through_uuid is not None else entry.kind
            origins = list(entry.harvest_origins or [])
            walk = dict(health.walk or {})
        root = page_key(client_url)
        expected = await self.expectations() if self.expectations is not None else None
        watched = expected.watched if expected is not None else frozenset[str]()
        pages: list[Page] = []
        last = 0
        while True:
            async with self._session_factory() as session:
                rows = (
                    await session.execute(
                        select(HarvestedNode.id, HarvestedNode.node_iri, HarvestedNode.ntriples)
                        .where(HarvestedNode.entry_uuid == entry_id, HarvestedNode.id > last)
                        .order_by(HarvestedNode.id)
                        .limit(HEALTH_BATCH)
                    )
                ).all()
            if not rows:
                break
            last = rows[-1][0]
            batch = [(str(iri), str(text)) for _id, iri, text in rows]
            pages.extend(await asyncio.to_thread(_read_pages, batch, root, watched))
        summary = WalkSummary(
            failed=walk.get("failed") or {},
            unread=int(walk.get("unread") or 0),
            off_site=int(walk.get("offSite") or 0),
            at_ceiling=bool(walk.get("atCeiling")),
            complete=walk.get("complete"),
        )
        report = await asyncio.to_thread(
            lambda: analyse(
                client_url,
                pages,
                summary,
                origins=origins,
                expectations=expected,
                kind=kind,
            )
        )
        # The network profile may have changed while the pages were read: the report
        # is kept, but left due, so the next sweep computes it with the new one.
        now_expected = await self.expectations() if self.expectations is not None else None
        current = (expected is None and now_expected is None) or (
            expected is not None
            and now_expected is not None
            and expected.digest() == now_expected.digest()
        )
        async with self._session_factory() as session, session.begin():
            health = await session.get(MetadataHealth, entry_id)
            if health is None:
                return
            health.report = report
            health.reach = report["reach"]
            health.status = report["status"]
            health.computed_at = started if current else None
        log.info(
            "metadata_health_computed",
            entry=str(entry_id),
            pages=report["pages"],
            reach=report["reach"],
            status=report["status"],
        )

    async def sample_health(
        self,
        client_url: str,
        *,
        origins: list[str],
        pages: int,
        per_page: int,
        seconds: float,
    ) -> tuple[Retrieval, dict[str, Any] | None, int]:
        """Check an FDP before registering it (TASKS 15.11); nothing is stored.

        The root metadata as a ping's retrieval reads it, then, when that is an
        FDP's, the health report of a sample: at most ``pages`` pages and
        ``per_page`` children of each, so the sample goes down every level.
        Returns the retrieval, the report and how many pages the sample left out.
        """
        settings = await self._settings.get()
        root = await self.retrieve(client_url, settings)
        if root.state is not EntryState.VALID:
            return root, None, 0
        result = await harvest(
            self._outbound,
            client_url,
            timeout_seconds=min(
                settings.retrieval.timeout.total_seconds(), self._harvest_node_timeout
            ),
            max_nodes=pages,
            max_bytes=min(self._harvest_max_bytes, 10 * 1024 * 1024),
            max_seconds=seconds,
            origins=origins,
            per_page=per_page,
        )
        expected = await self.expectations() if self.expectations is not None else None
        watched = expected.watched if expected is not None else frozenset[str]()
        batch = [(node.node_iri, node.ntriples) for node in result.nodes]
        read = await asyncio.to_thread(_read_pages, batch, page_key(client_url), watched)
        summary = WalkSummary(
            failed=dict(list(result.failed.items())[:MAX_HEALTH_FAILURES]),
            unread=len(result.queue),
            off_site=result.skipped_off_origin,
            at_ceiling=bool(result.queue),
            complete=bool(result.nodes) and not result.failed and not result.queue,
            not_read=frozenset({*result.queue, *result.sampled_out}),
        )
        report = await asyncio.to_thread(
            lambda: analyse(client_url, read, summary, origins=origins, expectations=expected)
        )
        return root, report, len(result.sampled_out)

    async def find_entry(self, client_url: str) -> IndexEntry | None:
        """The entry for ``client_url`` (or the same FDP under another spelling)."""
        async with self._session_factory() as session:
            return await _known_entry(session, client_url)

    # --- harvest provenance (TASKS 15.3) -------------------------------------------------

    async def harvest_record(self, harvest_id: UUID) -> HarvestRecord:
        async with self._session_factory() as session:
            record = await session.get(HarvestRecord, harvest_id)
        if record is None:
            raise NotFound("Harvest not found")
        return record

    async def harvest_records(
        self, entry_id: UUID, *, page: int = 0, size: int = 20
    ) -> tuple[list[HarvestRecord], int]:
        """An FDP's harvests, the latest first."""
        async with self._session_factory() as session:
            total = int(
                await session.scalar(
                    select(func.count())
                    .select_from(HarvestRecord)
                    .where(HarvestRecord.entry_uuid == entry_id)
                )
                or 0
            )
            records = list(
                await session.scalars(
                    select(HarvestRecord)
                    .where(HarvestRecord.entry_uuid == entry_id)
                    .order_by(HarvestRecord.started_at.desc())
                    .offset(page * size)
                    .limit(size)
                )
            )
        return records, total

    async def backfill_harvests(self) -> int:
        """Rebuild the harvests of walks run before harvest records existed (TASKS 15.3).

        Once, while the table is empty: each ``Harvest`` event is a run, and runs
        with the same walk start (``walk.startedAt``) are one harvest; events from
        before walks (TASKS 15.7) are a harvest each. A walk still in progress gets
        its record linked. Returns how many harvests were made.
        """
        async with self._session_factory() as session:
            if await session.scalar(select(HarvestRecord.id).limit(1)) is not None:
                return 0
            events = list(
                await session.scalars(
                    select(Event)
                    .where(Event.type == EventType.HARVEST, Event.finished_at.is_not(None))
                    .order_by(Event.related_to, Event.executed_at)
                )
            )
            walks = {walk.entry_uuid: walk for walk in await session.scalars(select(HarvestWalk))}
        groups: dict[tuple[UUID, str], list[tuple[datetime, datetime, dict[str, Any]]]] = {}
        seen: set[tuple[UUID, datetime]] = set()
        for event in events:
            report = dict((event.payload or {}).get("harvest") or {})
            if event.related_to is None or report.get("outcome") in (None, "skipped"):
                continue
            begun = event.executed_at or event.created_at
            if (event.related_to, begun) in seen:  # one pass done for several requests
                continue
            seen.add((event.related_to, begun))
            walk_info: dict[str, Any] = dict(report.get("walk") or {})
            key = (event.related_to, str(walk_info.get("startedAt") or event.uuid))
            ended = event.finished_at or begun
            groups.setdefault(key, []).append((begun, ended, report))
        made: list[HarvestRecord] = []
        for (entry_id, start), runs in groups.items():
            try:
                started = datetime.fromisoformat(start)
            except ValueError:
                started = runs[0][0]
            if started.tzinfo is None:
                started = started.replace(tzinfo=UTC)
            record = _new_record(entry_id, started)
            for number, (begun, ended, report) in enumerate(runs, start=1):
                _record_run(
                    record,
                    run=number,
                    started=begun,
                    ended=ended,
                    read=int(report.get("nodes") or 0),
                    added=int(report.get("added") or 0),
                    changed=int(report.get("changed") or 0),
                    removed=int(report.get("removed") or 0),
                    not_modified=max(
                        0,
                        int(report.get("nodes") or 0)
                        - int(report.get("added") or 0)
                        - int(report.get("changed") or 0),
                    ),
                    failed=int(report.get("failedCount") or len(report.get("failed") or {})),
                )
                failures: dict[str, Any] = dict(report.get("failed") or {})
                if failures and record.failure_reason is None:
                    record.failure_reason = str(next(iter(failures.values())))[:512]
            last = runs[-1][2]
            outcome = str(last.get("outcome"))
            walk = walks.get(entry_id)
            if outcome == "in progress":
                current = walk is not None and abs((walk.started_at - started).total_seconds()) < 1
                if current:
                    record.outcome = "in progress"
                    walk.harvest_id = record.id  # pyright: ignore[reportOptionalMemberAccess]
                else:  # a walk that never had its last run
                    record.outcome, record.ended_at = "partial", runs[-1][1]
                    record.failure_reason = record.failure_reason or "ended without its last run"
            else:
                record.outcome = (
                    outcome if outcome in {"complete", "partial", "failed"} else "partial"
                )
                record.ended_at = runs[-1][1]
                last_walk: dict[str, Any] = dict(last.get("walk") or {})
                record.at_ceiling = bool(last_walk.get("atCeiling"))
                if record.outcome == "complete":
                    record.failure_reason = None
            made.append(record)
        if not made:
            return 0
        async with self._session_factory() as session, session.begin():
            session.add_all(made)
            for walk in walks.values():
                if walk.harvest_id is not None:
                    current = await session.get(HarvestWalk, walk.entry_uuid)
                    if current is not None:
                        current.harvest_id = walk.harvest_id
        log.info("harvests_backfilled", harvests=len(made), events=len(events))
        return len(made)

    async def harvest_walk(self, entry_id: UUID) -> HarvestWalk | None:
        """The entry's walk in progress, if any (TASKS 15.7)."""
        async with self._session_factory() as session:
            return await session.get(HarvestWalk, entry_id)

    def harvest_budget(self, entry: IndexEntry) -> tuple[int, int]:
        """Pages per run and per walk for ``entry``: its own, or the deployment's."""
        return (
            entry.harvest_run_pages or self._harvest_max_nodes,
            entry.harvest_walk_pages or self._harvest_walk_max_nodes,
        )

    async def harvest_summary(self, entry_id: UUID) -> tuple[int, datetime | None]:
        async with self._session_factory() as session:
            row = (
                await session.execute(
                    select(func.count(), func.max(HarvestedNode.harvested_at)).where(
                        HarvestedNode.entry_uuid == entry_id
                    )
                )
            ).one()
        return int(row[0]), row[1]

    # --- start-up ------------------------------------------------------------------

    async def resume_unfinished(self) -> int:
        """Resume retrievals, harvests and webhook deliveries a stopped process left unfinished."""
        async with self._session_factory() as session:
            rows = await session.execute(
                select(Event.uuid, Event.type)
                .where(Event.finished_at.is_(None))
                .order_by(Event.created_at)
            )
            unfinished = [(row[0], row[1]) for row in rows]
        for event_id, event_type in unfinished:
            if event_type in (EventType.METADATA_RETRIEVAL, EventType.HEALTH_CHECK):
                self._jobs.submit(
                    f"resume:{event_id}", lambda eid=event_id: self.run_retrieval(eid)
                )
            elif event_type is EventType.WEBHOOK_TRIGGER:
                self._jobs.submit(
                    f"resume:{event_id}", lambda eid=event_id: self._webhooks.resume(eid)
                )
            elif event_type is EventType.HARVEST:
                self._jobs.submit(f"resume:{event_id}", lambda eid=event_id: self.run_harvest(eid))
        if unfinished:
            log.info("resumed_unfinished_events", count=len(unfinished))
        return len(unfinished)

    # --- entries ----------------------------------------------------------------------

    def _state_filter(self, state: str, valid_threshold: datetime) -> ColumnElement[bool] | None:
        match state.upper():
            case "ACTIVE":
                return and_(
                    IndexEntry.state == EntryState.VALID,
                    IndexEntry.last_retrieval_at > valid_threshold,
                )
            case "INACTIVE":
                return and_(
                    IndexEntry.state == EntryState.VALID,
                    IndexEntry.last_retrieval_at <= valid_threshold,
                )
            case "UNREACHABLE":
                return IndexEntry.state == EntryState.UNREACHABLE
            case "INVALID":
                return IndexEntry.state == EntryState.INVALID
            case "UNKNOWN":
                return IndexEntry.state == EntryState.UNKNOWN
            case _:
                return None

    async def valid_threshold(self) -> datetime:
        settings = await self._settings.get()
        return utcnow() - settings.ping.valid_duration

    async def list_entries(
        self,
        *,
        permits: list[EntryPermit],
        state: str = "",
        kind: str = "",
        query: str = "",
        sort: list[str] | None = None,
        page: int = 0,
        size: int = 20,
        public: bool = False,
        via: str = "",
    ) -> EntryPage:
        threshold = await self.valid_threshold()
        conditions: list[ColumnElement[bool]] = [
            IndexEntry.permit.in_(permits),
            *await self._public_conditions(public),
        ]
        state_condition = self._state_filter(state, threshold)
        if state_condition is not None:
            conditions.append(state_condition)
        if kind:
            conditions.append(IndexEntry.kind == kind)
        if via:
            conditions.append(via_condition([via]))
        if query.strip():
            # A small directory: a substring match on the URL and the title is enough.
            text = (
                query.strip().lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            )
            needle = f"%{text}%"
            conditions.append(
                func.lower(IndexEntry.client_url).like(needle, escape="\\")
                | func.lower(IndexEntry.repository_metadata["title"].as_string()).like(
                    needle, escape="\\"
                )
            )
        order = _order_by(sort or [])
        async with self._session_factory() as session:
            total = await session.scalar(
                select(func.count()).select_from(IndexEntry).where(*conditions)
            )
            rows = await session.execute(
                select(IndexEntry)
                .where(*conditions)
                .order_by(*order)
                .offset(page * size)
                .limit(size)
            )
            items = list(rows.scalars().all())
        return EntryPage(items=items, total=int(total or 0), page=page, size=size)

    async def public_conditions(self) -> list[ColumnElement[bool]]:
        """The public FDP list's conditions on ``index_entry`` (the statistics use them)."""
        return await self._public_conditions(True)

    async def _public_conditions(self, public: bool) -> list[ColumnElement[bool]]:
        """For anonymous callers: expired entries leave the lists when the policy hides them,
        and FDPs below the directory's minimum conformance (TASKS 11.4) when one is set."""
        if not public:
            return []
        conditions: list[ColumnElement[bool]] = []
        if await self.hides_expired():
            conditions.append(IndexEntry.expired_at.is_(None))
        if self.directory_condition is not None:
            extra = await self.directory_condition()
            if extra is not None:
                conditions.append(extra)
        return conditions

    async def all_entries(
        self, permits: list[EntryPermit], *, public: bool = False
    ) -> list[IndexEntry]:
        hidden = await self._public_conditions(public)
        async with self._session_factory() as session:
            rows = await session.execute(
                select(IndexEntry)
                .where(IndexEntry.permit.in_(permits), *hidden)
                .order_by(IndexEntry.created_at.desc())
            )
            return list(rows.scalars().all())

    async def kind_counts(
        self, permits: list[EntryPermit], *, public: bool = False
    ) -> dict[str, int]:
        """Entries per kind of source (TASKS 12.5), as the directory lists them."""
        hidden = await self._public_conditions(public)
        async with self._session_factory() as session:
            rows = await session.execute(
                select(IndexEntry.kind, func.count())
                .where(IndexEntry.permit.in_(permits), *hidden)
                .group_by(IndexEntry.kind)
            )
            counts = {"fdp": 0, "dcat": 0, "index": 0}
            counts.update({str(k): int(n) for k, n in rows.all()})
        return counts

    async def counts(self, permits: list[EntryPermit], *, public: bool = False) -> dict[str, int]:
        threshold = await self.valid_threshold()
        hidden = await self._public_conditions(public)
        result: dict[str, int] = {}
        async with self._session_factory() as session:
            base = (
                select(func.count())
                .select_from(IndexEntry)
                .where(IndexEntry.permit.in_(permits), *hidden)
            )
            result["ALL"] = int(await session.scalar(base) or 0)
            for state in API_STATES:
                condition = self._state_filter(state, threshold)
                assert condition is not None
                result[state] = int(await session.scalar(base.where(condition)) or 0)
        return result

    async def get_entry(self, entry_id: UUID) -> IndexEntry:
        async with self._session_factory() as session:
            entry = await session.get(IndexEntry, entry_id)
        if entry is None:
            raise NotFound("Index entry not found")
        return entry

    async def events(
        self, entry_id: UUID, *, limit: int = EVENTS_IN_DETAIL, offset: int = 0
    ) -> tuple[list[Event], int]:
        async with self._session_factory() as session:
            total = await session.scalar(
                select(func.count()).select_from(Event).where(Event.related_to == entry_id)
            )
            rows = await session.execute(
                select(Event)
                .where(Event.related_to == entry_id)
                .order_by(Event.created_at.desc())
                .offset(offset)
                .limit(limit)
            )
            return list(rows.scalars().unique().all()), int(total or 0)

    async def get_event(self, event_id: UUID) -> Event:
        async with self._session_factory() as session:
            event = await session.get(Event, event_id)
        if event is None:
            raise NotFound("Event not found")
        return event

    async def update_permit(
        self, entry_id: UUID, permit: EntryPermit, *, actor: str, remote_addr: str | None
    ) -> IndexEntry:
        async with self._session_factory() as session, session.begin():
            entry = await session.get(IndexEntry, entry_id)
            if entry is None:
                raise NotFound("Index entry not found")
            if entry.permit is not permit:
                entry.permit = permit
            client_url = entry.client_url
        if permit is EntryPermit.ACCEPTED:
            event_id = await self.admin_trigger(client_url, actor=actor, remote_addr=remote_addr)
            self.after_trigger(event_id)
        else:
            await self.delete_harvested(entry_id)
            await self._release_all(entry_id)  # a child index: what only it listed leaves
        return await self.get_entry(entry_id)

    async def delete_entry(self, entry_id: UUID) -> None:
        await self._release_all(entry_id)  # a child index: what only it listed leaves
        async with self._session_factory() as session, session.begin():
            entry = await session.get(IndexEntry, entry_id)
            if entry is None:
                raise NotFound("Index entry not found")
            await session.execute(delete(HarvestedNode).where(HarvestedNode.entry_uuid == entry_id))
            await session.execute(delete(Event).where(Event.related_to == entry_id))
            await session.delete(entry)
        self._notify(IndexChange("removed", entry_id))

    # --- duplicates (fdpindex.urls) ---------------------------------------------------------

    async def duplicates(self) -> list[DuplicateGroup]:
        """Entries that are one FDP under variants of its URL, and which one to keep."""
        async with self._session_factory() as session:
            keys = (
                select(IndexEntry.url_key)
                .group_by(IndexEntry.url_key)
                .having(func.count() > 1)
                .scalar_subquery()
            )
            rows = (
                await session.scalars(
                    select(IndexEntry)
                    .where(IndexEntry.url_key.in_(keys))
                    .order_by(IndexEntry.url_key, IndexEntry.created_at)
                )
            ).all()
        groups: dict[str, list[IndexEntry]] = {}
        for row in rows:
            groups.setdefault(row.url_key, []).append(row)
        return [_duplicate_group(key, entries) for key, entries in groups.items()]

    async def merge_duplicates(self) -> list[DuplicateGroup]:
        """Keep one entry of each group and delete the others, unless the group needs a person."""
        groups = await self.duplicates()
        for group in groups:
            if group.conflicts:
                continue
            for entry in group.remove:
                await self.delete_entry(entry.uuid)
            group.merged = True
            log.info(
                "duplicates_merged",
                kept=group.keep.client_url,
                removed=[entry.client_url for entry in group.remove],
            )
        return groups


async def _known_entry(session: AsyncSession, client_url: str) -> IndexEntry | None:
    """The entry for this URL or a variant of it; the exact URL first, then the oldest."""
    candidates = (
        await session.scalars(
            select(IndexEntry)
            .where(IndexEntry.url_key == url_key(client_url))
            .order_by(IndexEntry.created_at)
        )
    ).all()
    exact = [entry for entry in candidates if entry.client_url == client_url]
    return (exact or list(candidates) or [None])[0]


@dataclass
class DuplicateGroup:
    key: str
    keep: IndexEntry
    remove: list[IndexEntry]
    # Why the group is left to an administrator; empty when it can be merged.
    conflicts: list[str]
    merged: bool = False


_STATE_RANK = {
    EntryState.VALID: 0,
    EntryState.UNKNOWN: 1,
    EntryState.INVALID: 2,
    EntryState.UNREACHABLE: 3,
}


def _duplicate_group(key: str, entries: list[IndexEntry]) -> DuplicateGroup:
    """Keep the entry that works, then the one the FDP names as itself, then https, then the oldest."""

    def rank(entry: IndexEntry) -> tuple[int, int, int, float, float]:
        declared = entry.repository_uri is not None and (
            entry.repository_uri.rstrip("/") == entry.client_url.strip().rstrip("/")
        )
        success = entry.last_success_at.timestamp() if entry.last_success_at else 0.0
        return (
            _STATE_RANK.get(entry.state, 9),
            0 if declared else 1,
            0 if entry.client_url.lower().startswith("https:") else 1,
            -success,
            entry.created_at.timestamp(),
        )

    keep, *remove = sorted(entries, key=rank)
    conflicts: list[str] = []
    if any(entry.permit != keep.permit for entry in remove):
        conflicts.append(
            "approval differs: " + ", ".join(sorted({e.permit.value for e in entries}))
        )
    for entry in remove:
        if entry.country and entry.country != keep.country:
            conflicts.append(f"{entry.client_url} has a country set by an administrator")
        if entry.harvest_enabled != keep.harvest_enabled:
            conflicts.append(f"{entry.client_url} differs in whether it is harvested")
        if (
            entry.harvest_interval_seconds is not None
            and entry.harvest_interval_seconds != keep.harvest_interval_seconds
        ):
            conflicts.append(f"{entry.client_url} has its own harvest interval")
    return DuplicateGroup(key=key, keep=keep, remove=remove, conflicts=conflicts)


def _order_by(sort: list[str]) -> list[Any]:
    order: list[Any] = []
    for item in sort:
        field, _, direction = item.partition(",")
        column = SORT_COLUMNS.get(field.strip())
        if column is None:
            continue
        descending = direction.strip().lower() == "desc"
        order.append(column.desc().nulls_last() if descending else column.asc().nulls_last())
    if not order:
        order.append(IndexEntry.created_at.desc())
    order.append(IndexEntry.uuid)  # stable pages when the sort key ties
    return order


async def _keep_documents(
    session: AsyncSession, entry_id: UUID, result: HarvestResult, now: datetime
) -> None:
    """Store what a DCAT source's documents gave (TASKS 12.3), for the next read."""
    if not result.documents:
        return
    urls = [d.url for d in result.documents]
    rows = {
        row.url: row
        for row in await session.scalars(
            select(SourceDocument).where(
                SourceDocument.entry_uuid == entry_id, SourceDocument.url.in_(urls)
            )
        )
    }
    for doc in result.documents:
        row = rows.get(doc.url)
        if row is None:
            row = SourceDocument(entry_uuid=entry_id, url=doc.url)
            session.add(row)
            rows[doc.url] = row
        row.etag = doc.etag
        row.last_modified = doc.last_modified
        row.content_hash = doc.content_hash
        row.resources = doc.resources
        row.links = doc.links
        row.next_pages = doc.next
        row.selection = doc.selection
        row.fetched_at = now
