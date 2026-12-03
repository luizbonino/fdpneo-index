"""Plain DCAT sources (TASKS 12.2, 12.3; design note sources §4, §5).

A DCAT source is registered by the URL of an RDF document: a catalogue, a
dump file (optionally gzipped), a page of a catalogue endpoint paged with
Hydra, or a **loose record**: a single dataset, series, data service,
distribution or catalogue. There are no LDP containers; the reader walks
DCAT's own relations, **downward only** (§4):

* a catalogue's datasets, services, catalogues, resources, records (then
  the record's topic) and parts;
* a dataset's distributions and parts; a series' members and distributions;
* a distribution's access service;
* a data service's datasets, only when the service is what was registered.

Never up or sideways (``dct:isPartOf``, ``dcat:inSeries``, ``dcat:prev``,
``dcat:next``), and never a distribution's access or download URL: a loose
record brings what lies below it, not the portal around it.

A document describes many resources. It is **split by subject**: each DCAT
resource reached from the document's starting points, with the blank nodes
and the non-DCAT things it refers to that the document describes (a
publisher, a contact point), is one node keyed by its IRI. A linked resource
is fetched only when nothing read so far describes it (no triple but its
type), and only on the source's own site or sites an administrator allowed
(ADR-0002). Pages follow ``hydra:next``, ``hydra:nextPage`` and a ``Link:
rel="next"`` header.

Blank-node DCAT resources get a skolem IRI of the index's own (§5.3), from
their ``dct:identifier`` when they have one, else from their content.

Per document, the reader returns its validators and hash, the resources it
described, its links and its next pages (``DocumentState``): an unchanged
document (``304``, or the same bytes) reuses its stored resources without
being parsed again. A resource described by several documents of one walk
(a catalogue restated on every page) keeps the union of its triples, blank
nodes from the first; a resource's own document replaces what listings said.

A document that fails sets ``unreached_below``: the walk then removes
nothing and marks what it did not read as stale, because what the document
held is unknown.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import time
import zlib
from collections import deque
from dataclasses import dataclass, field
from typing import TYPE_CHECKING
from urllib.parse import urldefrag, urljoin, urlsplit

import structlog
from rdflib import BNode, Graph, Namespace, URIRef
from rdflib.namespace import DCTERMS, FOAF, RDF

from fdpindex.harvest import (
    DocumentState,
    HarvestedGraph,
    HarvestResult,
    KnownNode,
    _retry_after,  # pyright: ignore[reportPrivateUsage]
    serialise,
)
from fdpindex.outbound import OutboundError
from fdpindex.rdf import (
    ACCEPT,
    DCAT3,
    FORMATS,
    RdfParseError,
    RepositoryMetadata,
    parse_rdf,
    subject_metadata,
)

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping

    from rdflib.term import Node

    from fdpindex.outbound import OutboundClient, OutboundResponse

log = structlog.get_logger(__name__)

DCAT = DCAT3  # DCAT 3: dcat:DatasetSeries, dcat:seriesMember, dcat:resource
HYDRA = Namespace("http://www.w3.org/ns/hydra/core#")

CATALOG = DCAT.Catalog
DATASET = DCAT.Dataset
SERIES = DCAT.DatasetSeries
SERVICE = DCAT.DataService
DISTRIBUTION = DCAT.Distribution
RECORD = DCAT.CatalogRecord
# In the order a root is preferred: a catalogue over what it lists.
DCAT_TYPES: tuple[URIRef, ...] = (CATALOG, SERIES, DATASET, SERVICE, DISTRIBUTION, RECORD)

NAVIGATION: dict[URIRef, tuple[URIRef, ...]] = {
    CATALOG: (
        DCAT.dataset,
        DCAT.service,
        DCAT.catalog,
        DCAT.resource,
        DCAT.record,
        DCTERMS.hasPart,
    ),
    SERIES: (DCAT.seriesMember, DCAT.distribution, DCTERMS.hasPart),
    DATASET: (DCAT.distribution, DCTERMS.hasPart),
    DISTRIBUTION: (DCAT.accessService,),
    SERVICE: (),
    RECORD: (FOAF.primaryTopic,),
}
# Followed only from the registered resource: a service reached through a
# distribution does not lead on to everything it serves.
ROOT_ONLY: dict[URIRef, tuple[URIRef, ...]] = {SERVICE: (DCAT.servesDataset,)}
# The class a link implies for a resource that does not state its type.
IMPLIED: dict[URIRef, URIRef] = {
    DCAT.dataset: DATASET,
    DCAT.service: SERVICE,
    DCAT.catalog: CATALOG,
    DCAT.record: RECORD,
    DCAT.distribution: DISTRIBUTION,
    DCAT.seriesMember: DATASET,
    DCAT.accessService: SERVICE,
    DCAT.servesDataset: DATASET,
}
LINKS: frozenset[URIRef] = frozenset(
    {p for predicates in NAVIGATION.values() for p in predicates} | {DCAT.servesDataset}
)
NEXT_PAGE = (HYDRA.next, HYDRA.nextPage)
# Formats by file name, for files served as text/plain or application/octet-stream.
SUFFIXES = (
    (".ttl", "text/turtle"),
    (".nt", "application/n-triples"),
    (".jsonld", "application/ld+json"),
    (".json", "application/ld+json"),
    (".rdf", "application/rdf+xml"),
    (".owl", "application/rdf+xml"),
    (".xml", "application/rdf+xml"),
    (".n3", "text/n3"),
)
# Static files are often served under a generic type: accept anything, RDF first.
# Not */*: a portal that negotiates content then answers its web page.
DUMP_ACCEPT = f"{ACCEPT}, application/gzip;q=0.2, application/octet-stream;q=0.1"
PAGE = "page "  # marks a queued page of a paged catalogue (URLs hold no spaces)
MAX_CLOSURE_DEPTH = 4
MAX_IRI = 2048  # harvested_node.node_iri
_LINK_NEXT = re.compile(r'<([^>]+)>\s*;[^,]*rel\s*=\s*"?next"?', re.IGNORECASE)


class DocumentError(Exception):
    pass


# --- one document -----------------------------------------------------------------------


def _variants(url: str) -> list[str]:
    base = urldefrag(url)[0]
    return list(dict.fromkeys([url, base, base.rstrip("/"), base.rstrip("/") + "/"]))


def _described(graph: Graph, node: Node) -> bool:
    """Whether the document says anything about ``node`` beyond its type."""
    return any(p != RDF.type for p, _ in graph.predicate_objects(node))  # pyright: ignore[reportArgumentType]


def typed_resources(graph: Graph) -> dict[Node, set[URIRef]]:
    found: dict[Node, set[URIRef]] = {}
    for cls in DCAT_TYPES:
        for subject in graph.subjects(RDF.type, cls):
            found.setdefault(subject, set()).add(cls)
    return found


def _rank(classes: Collection[URIRef]) -> int:
    return min((DCAT_TYPES.index(c) for c in classes if c in DCAT_TYPES), default=len(DCAT_TYPES))


def _top(graph: Graph, typed: Mapping[Node, set[URIRef]]) -> list[URIRef]:
    """The typed resources no other resource of the document links to, catalogues first."""
    listed = {o for s in typed for p in LINKS for o in graph.objects(s, p)}  # pyright: ignore[reportArgumentType]
    top = [r for r in typed if isinstance(r, URIRef) and r not in listed]
    return sorted(top, key=lambda r: (_rank(typed[r]), str(r)))


def find_roots(graph: Graph, url: str) -> list[URIRef]:
    """The registered resource (§5.1): the one whose IRI is the URL, else the top ones.

    A top catalogue that lists more resources than the document describes is
    context, not content: a portal's page for one dataset that names the
    dataset's catalogue, with the catalogue's other datasets as bare links.
    Then the roots are what the document does describe below it, so a loose
    record stays loose. A document with a next page is a listing: its
    catalogue is the root, whatever one page describes.
    """
    typed = typed_resources(graph)
    for candidate in _variants(url):
        if URIRef(candidate) in typed:
            return [URIRef(candidate)]
    top = _top(graph, typed)
    if any(True for p in NEXT_PAGE for _ in graph.subjects(p, None)):
        return top
    roots: list[URIRef] = []
    for resource in top:
        if CATALOG not in typed[resource]:
            roots.append(resource)
            continue
        listed = [
            o
            for p in NAVIGATION[CATALOG]
            for o in graph.objects(resource, p)
            if isinstance(o, URIRef)
        ]
        described = [o for o in listed if _described(graph, o)]
        if described and len(described) * 2 < len(listed):
            roots.extend(o for o in described if o not in roots)
        else:
            roots.append(resource)
    return sorted(dict.fromkeys(roots), key=lambda r: (_rank(typed.get(r, set())), str(r)))


def root_metadata(graph: Graph, url: str) -> RepositoryMetadata | None:
    """What the directory shows of a DCAT source, or None when the document has no DCAT resource."""
    roots = find_roots(graph, url)
    if not roots:
        return None
    root = roots[0]
    metadata = subject_metadata(graph, root)
    classes = typed_resources(graph).get(root, set())
    best = min(classes, key=lambda c: DCAT_TYPES.index(c))
    metadata.metadata["dcatType"] = str(best).rsplit("#", 1)[-1]
    return metadata


def skolemize(graph: Graph, genid: str) -> Graph:
    """Blank-node DCAT resources get an IRI under ``genid`` (design note §5.3)."""
    nodes: set[BNode] = {
        n for cls in DCAT_TYPES for n in graph.subjects(RDF.type, cls) if isinstance(n, BNode)
    }
    nodes |= {
        o
        for p in LINKS
        for o in graph.objects(None, p)
        if isinstance(o, BNode) and _described(graph, o)
    }
    if not nodes:
        return graph
    names = {node: URIRef(genid + _key(graph, node)) for node in nodes}
    out = Graph()
    for s, p, o in graph:
        out.add((names.get(s, s), p, names.get(o, o)))  # pyright: ignore[reportArgumentType, reportCallIssue]
    return out


def _key(graph: Graph, node: BNode) -> str:
    identifiers = sorted(
        str(o) for o in graph.objects(node, DCTERMS.identifier) if not isinstance(o, BNode)
    )
    if identifiers:
        basis = "identifier\n" + identifiers[0]
    else:
        basis = "\n".join(
            sorted(
                f"{p} {o.n3()}"
                for p, o in graph.predicate_objects(node)
                if not isinstance(o, BNode)
            )
        )
    return hashlib.sha256(basis.encode()).hexdigest()[:24]


@dataclass
class Document:
    resources: dict[str, Graph] = field(default_factory=lambda: {})
    own: set[str] = field(default_factory=lambda: set())
    links: list[str] = field(default_factory=lambda: [])
    next: list[str] = field(default_factory=lambda: [])


def read_document(graph: Graph, url: str, *, registered: bool, page: bool) -> Document:
    """The resources a document gives, by subject; the links and pages it leaves."""
    typed = typed_resources(graph)
    variants = [URIRef(v) for v in _variants(url)]
    # The document's own resource: typed with a DCAT class; a resource fetched through a
    # link may leave its type to the link. A registered document or a page whose URL
    # carries only paging (hydra:next) describes what it lists, not itself.
    own = next((v for v in variants if v in typed), None)
    if own is None and not registered and not page:
        own = next((v for v in variants if _described(graph, v)), None)
    if own is not None and not page:
        starts = [own]
    elif registered:
        starts = find_roots(graph, url)
    else:
        starts = _top(graph, typed)
    found: dict[URIRef, set[URIRef]] = {}
    links: list[str] = []
    queue: deque[tuple[URIRef, set[URIRef]]] = deque((s, typed.get(s, set())) for s in starts)
    while queue:
        node, classes = queue.popleft()
        if node in found:
            continue
        found[node] = classes
        predicates: list[URIRef] = []
        for cls in classes:
            predicates.extend(NAVIGATION.get(cls, ()))
            if registered and node in starts:
                predicates.extend(ROOT_ONLY.get(cls, ()))
        for predicate in dict.fromkeys(predicates):
            for target in graph.objects(node, predicate):
                if not isinstance(target, URIRef) or target in found:
                    continue
                if _described(graph, target):
                    implied = {IMPLIED[predicate]} if predicate in IMPLIED else set()
                    queue.append((target, typed.get(target) or implied))
                else:
                    links.append(str(target))
    document = Document(links=list(dict.fromkeys(links)))
    for node in found:
        if len(str(node)) > MAX_IRI:
            continue
        document.resources[str(node)] = _closure(graph, node, found, typed)
    if own is not None and str(own) in document.resources:
        document.own.add(str(own))
    pages = [str(o) for p in NEXT_PAGE for o in graph.objects(None, p) if isinstance(o, URIRef)]
    document.next = [p for p in dict.fromkeys(pages) if urldefrag(p)[0] != urldefrag(url)[0]]
    return document


def _closure(
    graph: Graph,
    node: URIRef,
    resources: Collection[Node],
    typed: Mapping[Node, set[URIRef]],
) -> Graph:
    """A resource's triples, with the blank nodes and other things it refers to that the
    document describes, but not other DCAT resources: those are nodes of their own."""
    out = Graph()
    frontier: list[tuple[Node, int]] = [(node, 0)]
    seen: set[Node] = {node}
    while frontier:
        subject, depth = frontier.pop()
        for p, o in graph.predicate_objects(subject):  # pyright: ignore[reportArgumentType]
            out.add((subject, p, o))  # pyright: ignore[reportArgumentType]
            if o in seen or o in resources or o in typed or depth >= MAX_CLOSURE_DEPTH:
                continue
            if isinstance(o, BNode) or (isinstance(o, URIRef) and (o, None, None) in graph):
                seen.add(o)
                frontier.append((o, depth + 1))
    return out


def _merge(base: Graph, more: Graph) -> None:
    """Add what another document says about a resource; its blank nodes stay out."""
    for s, p, o in more:
        if not isinstance(s, BNode) and not isinstance(o, BNode):
            base.add((s, p, o))


# --- bodies -------------------------------------------------------------------------------


def _site(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def _suffix_type(url: str) -> str | None:
    path = urlsplit(url).path.lower().removesuffix(".gz")
    return next((media for suffix, media in SUFFIXES if path.endswith(suffix)), None)


def _gunzip(data: bytes, limit: int) -> bytes:
    inflater = zlib.decompressobj(zlib.MAX_WBITS | 16)
    try:
        out = inflater.decompress(data, limit + 1)
    except zlib.error as err:
        raise DocumentError(f"cannot decompress: {err}") from err
    if len(out) > limit or inflater.unconsumed_tail:
        raise DocumentError("response too large once decompressed")
    return out


def document_text(response: OutboundResponse, url: str, limit: int) -> tuple[str, str]:
    """The document as text, gunzipped when it is a gzip file, and its media type."""
    media = response.content_type
    raw = response.raw
    if raw is not None and raw[:2] == b"\x1f\x8b":
        if media not in FORMATS:
            media = _suffix_type(response.url or url) or media
        return _gunzip(raw, limit).decode("utf-8", errors="replace"), media
    if media in WEB_PAGES:
        raise DocumentError("the URL answered a web page, not RDF")
    if media not in FORMATS:
        media = _suffix_type(response.url or url) or media
    return response.body, media


WEB_PAGES = {"text/html", "application/xhtml+xml"}


async def request_rdf(
    outbound: OutboundClient,
    url: str,
    *,
    headers: Mapping[str, str],
    timeout_seconds: float,
    max_bytes: int | None = None,
) -> OutboundResponse:
    """GET ``url`` as RDF. A server that answers a web page to a weighted Accept list
    is asked once more for Turtle alone: some portals negotiate only exact types."""
    response = await outbound.request(
        "GET",
        url,
        timeout_seconds=timeout_seconds,
        headers=headers,
        max_bytes=max_bytes,
        keep_raw=True,
    )
    if 200 <= response.status < 300 and response.content_type in WEB_PAGES:
        response = await outbound.request(
            "GET",
            url,
            timeout_seconds=timeout_seconds,
            headers={**headers, "Accept": "text/turtle"},
            max_bytes=max_bytes,
            keep_raw=True,
        )
    return response


def _parse(
    text: str, media: str, url: str, genid: str, *, registered: bool, page: bool
) -> Document:
    graph = skolemize(parse_rdf(text, media, url), genid)
    return read_document(graph, url, registered=registered, page=page)


def _link_next(response: OutboundResponse) -> list[str]:
    found: list[str] = []
    for value in response.headers.get("link") or []:
        found.extend(urljoin(response.url, m.group(1)) for m in _LINK_NEXT.finditer(value))
    return found


# --- a run --------------------------------------------------------------------------------


@dataclass(frozen=True)
class KnownDocument:
    """A document as an earlier read stored it."""

    etag: str | None
    last_modified: str | None
    content_hash: str
    resources: tuple[str, ...]
    links: tuple[str, ...]
    next: tuple[str, ...]


async def read_dcat(
    outbound: OutboundClient,
    client_url: str,
    *,
    genid: str,
    timeout_seconds: float,
    max_nodes: int,
    max_bytes: int = 50 * 1024 * 1024,
    max_seconds: float = 900.0,
    dump_max_bytes: int = 50 * 1024 * 1024,
    known: Mapping[str, KnownNode] | None = None,
    documents: Mapping[str, KnownDocument] | None = None,
    queue: Iterable[str] | None = None,
    seen: Collection[str] = (),
    read_in_walk: Collection[str] = (),
    origins: Iterable[str] = (),
) -> HarvestResult:
    """One budgeted run of a walk over a DCAT source (the FDP walk's counterpart).

    ``max_nodes`` bounds the resources a run stores; a document is read whole,
    so one dump may take more. ``dump_max_bytes`` is the limit of the
    registered document (a dump, gzip unpacked included); the outbound limit
    holds for the others. ``seen`` are documents and resources earlier runs of
    the walk read; ``read_in_walk`` the resources among them, whose stored
    version a listing in this run adds to.
    """
    known = known or {}
    documents = documents or {}
    result = HarvestResult()
    start = urldefrag(client_url)[0]
    # Sites by host: a portal's IRIs are often http while its API is https.
    allowed = {_site(start), *(_site(o) for o in origins)}
    pending: deque[str] = deque(dict.fromkeys(queue if queue is not None else [start]))
    visited: set[str] = {*seen, *(item.removeprefix(PAGE) for item in pending)}
    produced: dict[str, Graph] = {}
    own: set[str] = set()
    reused: dict[str, KnownNode] = {}
    deadline = time.monotonic() + max_seconds
    total_bytes = 0

    def enqueue(urls: Iterable[str], *, page: bool = False) -> None:
        for url in urls:
            url = urldefrag(url)[0]
            if url in visited or url in produced:
                continue
            visited.add(url)
            if _site(url) not in allowed:
                result.skipped_off_origin += 1
                continue
            pending.append(PAGE + url if page else url)

    def failed(url: str, reason: str, stored: KnownDocument | None) -> None:
        result.failed[url] = reason
        result.unreached_below.add(url)
        if stored is not None:  # what it listed before still says where the walk goes on
            enqueue(stored.links)
            enqueue(stored.next, page=True)

    def reuse(url: str, stored: KnownDocument, etag: str | None, last_modified: str | None) -> None:
        for iri in stored.resources:
            node = known.get(iri)
            if node is not None and iri not in produced:
                reused[iri] = node
        enqueue(stored.links)
        enqueue(stored.next, page=True)
        result.documents.append(
            DocumentState(
                url,
                etag or stored.etag,
                last_modified or stored.last_modified,
                stored.content_hash,
                list(stored.resources),
                list(stored.links),
                list(stored.next),
            )
        )

    def keep(iri: str, graph: Graph, is_own: bool) -> None:
        reused.pop(iri, None)
        if iri in produced:
            if is_own:
                produced[iri] = graph
                own.add(iri)
            elif iri not in own:
                _merge(produced[iri], graph)
            return
        if not is_own and iri in read_in_walk and iri in known:
            base = Graph()
            base.parse(data=known[iri].ntriples, format="nt")
            _merge(base, graph)
            produced[iri] = base
            return
        produced[iri] = graph
        if is_own:
            own.add(iri)

    while pending:
        if len(produced) + len(reused) + len(result.failed) >= max_nodes:
            result.limit_reached = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0 or total_bytes >= max_bytes:
            result.limit_reached = True
            break
        item = pending.popleft()
        page = item.startswith(PAGE)
        url = item.removeprefix(PAGE)
        registered = url == start and not page
        stored = documents.get(url)
        headers = {"Accept": DUMP_ACCEPT if registered else ACCEPT}
        if stored is not None and stored.etag:
            headers["If-None-Match"] = stored.etag
        if stored is not None and stored.last_modified:
            headers["If-Modified-Since"] = stored.last_modified
        try:
            response = await request_rdf(
                outbound,
                url,
                timeout_seconds=min(timeout_seconds, remaining),
                headers=headers,
                max_bytes=dump_max_bytes if registered else None,
            )
        except OutboundError as err:
            failed(url, err.message, stored)
            continue
        if response.status == 429 or (
            response.status == 503 and response.headers.get("retry-after")
        ):
            pending.appendleft(item)
            result.retry_after = _retry_after(response.headers)
            break
        etag = (response.headers.get("etag") or [None])[0]
        last_modified = (response.headers.get("last-modified") or [None])[0]
        if response.status == 304 and stored is not None:
            reuse(url, stored, etag, last_modified)
            continue
        if response.status in (404, 410) and not registered and not page:
            result.gone.add(url)  # a resource on its own URL that no longer exists
            continue
        if not 200 <= response.status < 300:
            failed(url, f"HTTP {response.status}", stored)
            continue
        if response.truncated:
            failed(url, "response too large", stored)
            continue
        try:
            text, media = document_text(response, url, dump_max_bytes)
        except DocumentError as err:
            failed(url, str(err), stored)
            continue
        content_hash = hashlib.sha256(text.encode()).hexdigest()
        if stored is not None and stored.content_hash == content_hash:
            reuse(url, stored, etag, last_modified)
            continue
        try:
            document = await asyncio.to_thread(
                _parse, text, media, url, genid, registered=registered, page=page
            )
        except RdfParseError as err:
            failed(url, f"cannot parse: {err}", stored)
            continue
        total_bytes += len(text)
        for iri, graph in document.resources.items():
            keep(iri, graph, iri in document.own)
        pages = [*document.next, *_link_next(response)]
        enqueue(document.links)
        enqueue(pages, page=True)
        result.documents.append(
            DocumentState(
                url,
                etag[:512] if etag else None,
                last_modified[:64] if last_modified else None,
                content_hash,
                list(document.resources),
                document.links,
                list(dict.fromkeys(pages)),
            )
        )
    result.queue = list(pending)

    def finish() -> list[HarvestedGraph]:
        nodes = [serialise(graph, iri) for iri, graph in produced.items()]
        nodes.extend(
            HarvestedGraph(iri, node.ntriples, node.content_hash, not_modified=True)
            for iri, node in reused.items()
        )
        return nodes

    result.nodes = await asyncio.to_thread(finish)
    log.info(
        "dcat_read",
        client_url=client_url,
        documents=len(result.documents),
        nodes=len(result.nodes),
        failed=len(result.failed),
        not_modified=result.not_modified,
        skipped_off_origin=result.skipped_off_origin,
        limit_reached=result.limit_reached,
        queued=len(result.queue),
    )
    return result


def genid_base(public_url: str | None, entry_id: object) -> str:
    """Where a source's skolem IRIs live (design note §5.3)."""
    if public_url:
        return f"{public_url.rstrip('/')}/.well-known/genid/{entry_id}/"
    return f"urn:fdpindex:genid:{entry_id}:"
