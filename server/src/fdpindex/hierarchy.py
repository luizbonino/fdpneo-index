"""Indexes of indexes: reading a child index (TASKS 16.3 to 16.5; design note hierarchy §4).

A **child index** is an index another index (its **parent**) indexes. The
parent reads two things the child publishes (16.2):

* its **description**, ``GET /`` in RDF (``fdpindex.catalog.directory``):
  the index (``fdp-o:FAIRDataPointIndex``), its directory and catalogue
  feed, the FDPs and DCAT sources it lists with their state, and the indexes
  below it. :func:`describe` reads it into a :class:`Description`;
* its **catalogue feed**, ``GET /index/catalog``, paged with Hydra: a
  catalogue record per resource, the resource's triples as the child
  harvested them, and on each record the FDP it came from
  (``prov:hadPrimarySource``) and the indexes it came through
  (``fdp-o:indexedVia``). :func:`read_feed_page` splits a page into copies,
  one per resource, as the DCAT reader of phase 12 splits a document
  (``fdpindex.dcat``: by subject, with the blank nodes and the non-DCAT
  things a resource refers to; a dataset's distributions with it).

Nothing here depends on one network: an index is a child because it says it
is an index, not because of its name.

**Cycles** (A indexes B, B indexes A): what a child lists or republishes
through the parent itself (its IRI among ``fdp-o:indexedVia``) is dropped,
and so is anything deeper than :data:`MAX_DEPTH` levels, which guards
against chains whose indexes have no IRI to recognise. Both are counted.
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import parse_qsl, urldefrag, urlencode, urlsplit, urlunsplit

import structlog
from rdflib import RDF, Graph, Literal, Namespace, URIRef
from rdflib.namespace import DCTERMS, FOAF
from sqlalchemy import ColumnElement, and_, or_, select

from fdpindex.dcat import (
    DISTRIBUTION,
    MAX_IRI,
    RECORD,
    _closure,  # pyright: ignore[reportPrivateUsage]
    skolemize,
    typed_resources,
)
from fdpindex.harvest import _retry_after  # pyright: ignore[reportPrivateUsage]
from fdpindex.models import ChildIndex, EntryPermit, IndexEntry, IndexMembership
from fdpindex.outbound import OutboundError
from fdpindex.rdf import DCAT3, RdfParseError, parse_rdf

if TYPE_CHECKING:
    from typing import Any

    from rdflib.term import Node
    from sqlalchemy.ext.asyncio import AsyncSession

    from fdpindex.outbound import OutboundClient

log = structlog.get_logger(__name__)

DCAT = DCAT3
FDPO = Namespace("https://w3id.org/fdp/fdp-o#")
PROV = Namespace("http://www.w3.org/ns/prov#")
HYDRA = Namespace("http://www.w3.org/ns/hydra/core#")
INDEX = FDPO.FAIRDataPointIndex

# An FDP at most this many indexes below the parent: the child is level 1.
MAX_DEPTH = 5
FEED_PAGE_SIZE = 500
FEED_ACCEPT = "text/turtle, application/n-triples;q=0.9, application/ld+json;q=0.8"

STATES = {
    FDPO.IndexStateUnknown: "UNKNOWN",
    FDPO.IndexStateActive: "ACTIVE",
    FDPO.IndexStateInactive: "INACTIVE",
    FDPO.IndexStateUnreachable: "UNREACHABLE",
    FDPO.IndexStateInvalid: "INVALID",
}
DCAT_CLASSES = ("Catalog", "DatasetSeries", "Dataset", "DataService", "Distribution", "Resource")


@dataclass(frozen=True)
class Member:
    """An FDP or DCAT source a child index lists (a record of its directory)."""

    iri: str
    url: str  # where it is read: the FDP's endpoint, or the source's registered URL
    kind: str  # "fdp" or "dcat"
    title: str | None
    state: str  # the child's state name: UNKNOWN, ACTIVE, INACTIVE, UNREACHABLE, INVALID
    record: str | None
    fetched_at: datetime | None
    # The indexes below the child it came through, as the child's record says.
    via: tuple[str, ...] = ()
    dcat_type: str | None = None

    @property
    def depth(self) -> int:
        return 1 + len(self.via)


@dataclass(frozen=True)
class IndexNode:
    """An index below the one described: ``parent`` is None for its own children."""

    iri: str
    title: str | None
    parent: str | None
    directory: str | None = None

    def view(self) -> dict[str, str | None]:
        return {
            "iri": self.iri,
            "title": self.title,
            "parent": self.parent,
            "directory": self.directory,
        }


@dataclass
class Description:
    """What an index says of itself at ``GET /``."""

    iri: str
    title: str | None
    description: str | None
    directory: str
    feed: str | None
    members: list[Member] = field(default_factory=lambda: [])
    indexes: list[IndexNode] = field(default_factory=lambda: [])
    # Members dropped: listed through this index itself, or too deep.
    dropped: int = 0

    def metadata(self) -> dict[str, str]:
        """What the directory shows of the index, as an entry's metadata."""
        found = {"title": self.title, "description": self.description}
        return {k: v for k, v in found.items() if v}


def _literal(graph: Graph, subject: Node, predicate: URIRef) -> str | None:
    values = [o for o in graph.objects(subject, predicate) if isinstance(o, Literal)]  # pyright: ignore[reportArgumentType]
    if not values:
        return None
    english = [v for v in values if (v.language or "").startswith("en")]
    return str((english or values)[0])


def _time(graph: Graph, subject: Node, predicate: URIRef) -> datetime | None:
    for value in graph.objects(subject, predicate):  # pyright: ignore[reportArgumentType]
        if isinstance(value, Literal):
            moment = value.toPython()
            if isinstance(moment, datetime):
                return moment if moment.tzinfo else moment.replace(tzinfo=UTC)
    return None


def _variants(url: str) -> set[str]:
    base = urldefrag(url)[0]
    return {url, base, base.rstrip("/"), base.rstrip("/") + "/"}


def _web(value: str) -> bool:
    return urlsplit(value).scheme in ("http", "https") and len(value) <= MAX_IRI


def _via(graph: Graph, record: Node, *, besides: str | None = None) -> tuple[str, ...]:
    """The indexes a record came through, once each, without the one describing it."""
    found = {
        str(v)
        for v in graph.objects(record, FDPO.indexedVia)  # pyright: ignore[reportArgumentType]
        if isinstance(v, URIRef) and _web(str(v))
    }
    found.discard(besides or "")
    return tuple(sorted(found))


def is_index(graph: Graph) -> bool:
    return any(isinstance(s, URIRef) for s in graph.subjects(RDF.type, INDEX))


def _served(graph: Graph, index: URIRef) -> list[URIRef]:
    return [o for o in graph.objects(index, DCAT.servesDataset) if isinstance(o, URIRef)]


def _catalogues(graph: Graph, index: URIRef) -> tuple[URIRef | None, URIRef | None]:
    """An index's directory and feed among what it serves. The feed is the paged one
    (``hydra:Collection``); without that mark, the directory is the one with records or
    the ``#directory`` fragment, as FDPneo Index 16.2 publishes it."""
    served = _served(graph, index)
    feeds = [s for s in served if (s, RDF.type, HYDRA.Collection) in graph]
    rest = [s for s in served if s not in feeds]
    directory = next(
        (s for s in rest if (s, DCAT.record, None) in graph or str(s).endswith("#directory")),
        rest[0] if len(rest) == 1 else None,
    )
    if feeds:
        return directory, feeds[0]
    others = [s for s in rest if s != directory and (s, RDF.type, DCAT.Catalog) in graph]
    return directory, (others[0] if others else None)


def _directories_of(graph: Graph, directory: URIRef) -> dict[URIRef, URIRef]:
    """The indexes a directory lists with ``dcat:catalog``: their directory -> the index."""
    found: dict[URIRef, URIRef] = {}
    for listed in graph.objects(directory, DCAT.catalog):
        if not isinstance(listed, URIRef):
            continue
        for index in graph.subjects(DCAT.servesDataset, listed):
            if isinstance(index, URIRef) and (index, RDF.type, INDEX) in graph:
                found[listed] = index
    return found


def describe(
    graph: Graph, url: str, *, own: str | None = None, exact: bool = False
) -> Description | None:
    """The index ``url`` describes, or None when the document describes no index.

    The described index is the one whose IRI is the URL, else (unless ``exact``) the
    one no directory of the document lists. ``exact`` is for documents that may only
    mention an index, such as an FDP's root naming the index it belongs to.
    ``own`` is the reading index's IRI: what comes through it is a cycle and is
    left out.
    """
    indexes = [s for s in graph.subjects(RDF.type, INDEX) if isinstance(s, URIRef)]
    if not indexes:
        return None
    wanted = _variants(url)
    chosen = next((i for i in indexes if str(i) in wanted), None)
    if chosen is None and exact:
        return None
    if chosen is None:
        listed = set(graph.objects(None, DCAT.catalog))
        top = [i for i in indexes if not any(d in listed for d in _served(graph, i))]
        chosen = sorted(top or indexes, key=str)[0]
    if not _web(str(chosen)):
        return None
    directory, feed = _catalogues(graph, chosen)
    # What the index says of itself is read like anything else from outside.
    directory = directory if directory is not None and _web(str(directory)) else None
    feed = feed if feed is not None and _web(str(feed)) else None
    description = Description(
        iri=str(chosen),
        title=_literal(graph, chosen, DCTERMS.title),
        description=_literal(graph, chosen, DCTERMS.description),
        directory=str(directory) if directory is not None else f"{chosen}#directory",
        feed=str(feed) if feed is not None else None,
    )
    if directory is None:
        return description
    own_variants = _variants(own) if own else set()
    # The indexes below, breadth first; a cycle through this index is cut there.
    queue: list[tuple[URIRef, str | None, int]] = [(directory, None, 1)]
    seen: set[URIRef] = {directory}
    while queue:
        current, parent, depth = queue.pop(0)
        for child_directory, index in sorted(_directories_of(graph, current).items()):
            # The described index is level 1, so what its directory lists is level 2:
            # the same limit as members (1 + the indexes they came through).
            if child_directory in seen or str(index) in own_variants or depth + 1 > MAX_DEPTH:
                continue
            seen.add(child_directory)
            title = _literal(graph, index, DCTERMS.title)
            description.indexes.append(IndexNode(str(index), title, parent, str(child_directory)))
            queue.append((child_directory, str(index), depth + 1))
    services = set(graph.objects(directory, DCAT.service))
    sources = set(graph.objects(directory, DCAT.catalog)) | set(
        graph.objects(directory, DCAT.resource)
    )
    for record in sorted(graph.objects(directory, DCAT.record), key=str):
        topic = next(iter(graph.objects(record, FOAF.primaryTopic)), None)  # pyright: ignore[reportArgumentType]
        if not isinstance(topic, URIRef) or (topic, RDF.type, INDEX) in graph:
            continue
        via = _via(graph, record, besides=str(chosen))
        if own_variants & set(via) or str(topic) in own_variants or 1 + len(via) > MAX_DEPTH:
            description.dropped += 1
            continue
        if topic in services or (topic, RDF.type, FDPO.FAIRDataPoint) in graph:
            kind = "fdp"
            endpoint = next(iter(graph.objects(topic, DCAT.endpointURL)), topic)
            where = str(endpoint)
            dcat_type = None
        elif topic in sources:
            kind = "dcat"
            where = str(next(iter(graph.objects(record, DCTERMS.source)), topic))  # pyright: ignore[reportArgumentType]
            dcat_type = next(
                (c for c in DCAT_CLASSES if (topic, RDF.type, DCAT[c]) in graph), "Resource"
            )
        else:
            continue
        if not _web(where) or not _web(str(topic)):
            continue
        state_node = next(iter(graph.objects(record, FDPO.indexState)), None)  # pyright: ignore[reportArgumentType]
        description.members.append(
            Member(
                iri=str(topic),
                url=where,
                kind=kind,
                title=_literal(graph, topic, DCTERMS.title),
                state=STATES.get(URIRef(str(state_node)), "UNKNOWN") if state_node else "UNKNOWN",
                record=str(record) if isinstance(record, URIRef) and _web(str(record)) else None,
                fetched_at=_time(graph, record, FDPO.fetchedAt),
                via=via,
                dcat_type=dcat_type,
            )
        )
    return description


# --- the feed ---------------------------------------------------------------------------


@dataclass
class Copy:
    """One resource as a child's feed republishes it."""

    iri: str
    # The FDP or source it came from (prov:hadPrimarySource), None when the record does
    # not say: the copy is then the child's own.
    member: str | None
    record: str  # the child's catalogue record of it
    via: tuple[str, ...]  # the indexes below the child it came through
    graph: Graph


@dataclass
class FeedPage:
    copies: list[Copy] = field(default_factory=lambda: [])
    next: str | None = None
    records: int = 0
    dropped: int = 0


def read_feed_page(graph: Graph, url: str, *, own: str | None, genid: str) -> FeedPage:
    """Split one page of a child's feed into copies (see the module docstring)."""
    graph = skolemize(graph, genid)
    typed = typed_resources(graph)
    for subject in graph.subjects(RDF.type, DCAT.DataService):  # FDP roots, typed by the feed
        typed.setdefault(subject, set()).add(DCAT.DataService)
    own_variants = _variants(own) if own else set()
    page = FeedPage()
    pages = [
        str(o)
        for p in (HYDRA.next, HYDRA.nextPage)
        for o in graph.objects(None, p)
        if isinstance(o, URIRef)
    ]
    page.next = next((p for p in pages if urldefrag(p)[0] != urldefrag(url)[0]), None)
    for record in sorted(graph.subjects(RDF.type, RECORD), key=str):
        topic = next(iter(graph.objects(record, FOAF.primaryTopic)), None)  # pyright: ignore[reportArgumentType]
        if not isinstance(record, URIRef) or not isinstance(topic, URIRef):
            continue
        page.records += 1
        via = _via(graph, record)
        source = next(iter(graph.objects(record, PROV.hadPrimarySource)), None)
        member = str(source) if isinstance(source, URIRef) else None
        if (
            own_variants & set(via)
            or 1 + len(via) > MAX_DEPTH
            or not _web(str(record))
            or (member is not None and not _web(member))
        ):
            # Through this index, too deep, or a record or source no IRI column holds:
            # a source that cannot be told would make the copy the child's own.
            page.dropped += 1
            continue
        resources = [topic]
        resources += [
            d
            for d in graph.objects(topic, DCAT.distribution)
            if isinstance(d, URIRef) and DISTRIBUTION in typed.get(d, set())
        ]
        for resource in resources:
            if len(str(resource)) > MAX_IRI:
                continue
            copy = _closure(graph, resource, typed, typed)
            if len(copy):
                page.copies.append(Copy(str(resource), member, str(record), via, copy))
    return page


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError:
        port = None
    return (parts.scheme, (parts.hostname or "").lower(), port)


def same_site(url: str, other: str) -> bool:
    """Whether two addresses share scheme, host and port: a child's feed is read only
    where the child itself answers."""
    return _origin(url) == _origin(other)


MIN_FEED_PAGE = 25


def _smaller(url: str) -> str | None:
    """The same page asked with half its ``size``; None at :data:`MIN_FEED_PAGE`."""
    parts = urlsplit(url)
    query = parse_qsl(parts.query)
    size = next((int(v) for k, v in query if k == "size" and v.isdigit()), FEED_PAGE_SIZE)
    if size <= MIN_FEED_PAGE:
        return None
    query = [(k, v) for k, v in query if k != "size"] + [
        ("size", str(max(MIN_FEED_PAGE, size // 2)))
    ]
    return urlunsplit(parts._replace(query=urlencode(query)))


def feed_url(feed: str, *, since: datetime | None, size: int = FEED_PAGE_SIZE) -> str:
    """The feed's first page, with ``size`` and, for a read of what changed, ``since``."""
    parts = urlsplit(feed)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k not in ("size", "since", "after")]
    query.append(("size", str(size)))
    if since is not None:
        query.append(("since", since.astimezone(UTC).isoformat().replace("+00:00", "Z")))
    return urlunsplit(parts._replace(query=urlencode(query), fragment=""))


@dataclass
class FeedRead:
    """One run over a child's feed: the copies, and where it stopped."""

    copies: list[Copy] = field(default_factory=lambda: [])
    pages: int = 0
    records: int = 0
    dropped: int = 0
    # The page to read next when the run ran out of time; None when the feed ended.
    next: str | None = None
    failed: str | None = None
    retry_after: float | None = None


async def read_feed(
    outbound: OutboundClient,
    start: str,
    *,
    own: str | None,
    genid: str,
    timeout_seconds: float,
    max_seconds: float,
    max_bytes: int,
) -> FeedRead:
    """Read a child's feed from ``start``, page after page, until it ends or the run's
    time or bytes run out. Pages stay on the feed's own site (ADR-0002)."""
    result = FeedRead()
    site = _origin(start)
    deadline = time.monotonic() + max_seconds
    total = 0
    url: str | None = start
    visited: set[str] = set()
    while url is not None:
        remaining = deadline - time.monotonic()
        if remaining <= 0 or total >= max_bytes:
            result.next = url
            break
        visited.add(url)
        try:
            response = await outbound.request(
                "GET",
                url,
                timeout_seconds=min(timeout_seconds, remaining),
                headers={"Accept": FEED_ACCEPT},
            )
        except OutboundError as err:
            result.failed = f"{url}: {err.message}"
            break
        if response.status == 429 or (
            response.status == 503 and response.headers.get("retry-after")
        ):
            result.retry_after = _retry_after(response.headers)
            result.next = url
            break
        if not 200 <= response.status < 300:
            result.failed = f"{url}: HTTP {response.status}"
            break
        if response.truncated:
            smaller = _smaller(url)
            if smaller is None:
                result.failed = f"{url}: response too large"
                break
            url = smaller  # a page of rich records: ask for fewer at a time
            continue
        total += len(response.body)
        try:
            graph = await asyncio.to_thread(
                parse_rdf, response.body, response.content_type, response.url or url
            )
            page = await asyncio.to_thread(read_feed_page, graph, url, own=own, genid=genid)
        except RdfParseError as err:
            result.failed = f"{url}: cannot parse: {err}"
            break
        result.pages += 1
        result.records += page.records
        result.dropped += page.dropped
        result.copies.extend(page.copies)
        following = page.next
        if following is not None and (following in visited or _origin(following) != site):
            if following not in visited:
                result.failed = f"{following}: the next page is on another site"
            following = None
        url = following
    log.info(
        "index_feed_read",
        start=start,
        pages=result.pages,
        records=result.records,
        copies=len(result.copies),
        dropped=result.dropped,
        failed=result.failed,
        more=result.next is not None,
    )
    return result


def depths(description: Description) -> dict[str, int]:
    """How deep each index below the described one is: its own children are level 2."""
    parents = {node.iri: node.parent for node in description.indexes}
    found: dict[str, int] = {}
    for iri in parents:
        depth, current, seen = 2, parents[iri], {iri}
        while current is not None and current not in seen and depth <= MAX_DEPTH:
            seen.add(current)
            depth += 1
            current = parents.get(current)
        found[iri] = depth
    return found


# --- scope (TASKS 16.6) -----------------------------------------------------------------


def via_condition(via: list[str], entry_uuid: Any = None) -> ColumnElement[bool]:
    """Entries an index lists: ``self`` for those registered with this index itself,
    else a listing index's IRI, at any depth below this one."""
    column = IndexEntry.uuid if entry_uuid is None else entry_uuid
    parts: list[ColumnElement[bool]] = []
    if "self" in via:
        parts.append(column.in_(select(IndexEntry.uuid).where(IndexEntry.direct.is_(True))))
    indexes = [v for v in via if v != "self"]
    if indexes:
        listed = select(IndexMembership.member_uuid).where(IndexMembership.index_iri.in_(indexes))
        parts.append(column.in_(listed))
    return or_(*parts) if parts else and_(True)


async def index_tree(session: AsyncSession) -> list[dict[str, Any]]:
    """The indexes below this one: each accepted child, then what its directory says lies
    below it. ``{iri, title, parent, uuid, directory}``; ``uuid`` only for children."""
    rows = (
        await session.execute(
            select(IndexEntry, ChildIndex)
            .join(ChildIndex, ChildIndex.entry_uuid == IndexEntry.uuid)
            .where(IndexEntry.kind == "index", IndexEntry.permit == EntryPermit.ACCEPTED)
            .order_by(IndexEntry.created_at)
        )
    ).all()
    tree: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry, child in rows:
        if child.iri in seen:
            continue
        seen.add(child.iri)
        tree.append(
            {
                "iri": child.iri,
                "title": (entry.repository_metadata or {}).get("title"),
                "parent": None,
                "uuid": str(entry.uuid),
                "directory": child.directory or None,
            }
        )
        for node in child.indexes or []:
            iri = str(node.get("iri"))
            if iri in seen:
                continue
            seen.add(iri)
            tree.append(
                {
                    "iri": iri,
                    "title": node.get("title"),
                    "parent": node.get("parent") or child.iri,
                    "uuid": None,
                    "directory": node.get("directory"),
                }
            )
    return tree
