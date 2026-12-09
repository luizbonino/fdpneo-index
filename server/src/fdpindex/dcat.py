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
(ADR-0002). Pages follow ``hydra:next``, ``hydra:nextPage``, ``xhv:next`` (the
XHTML vocabulary's link, as the Linked Data API pages with it: datos.gob.es) and
a ``Link: rel="next"`` header.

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
from urllib.parse import quote, urldefrag, urljoin, urlsplit

import structlog
from rdflib import BNode, Graph, Literal, Namespace, URIRef
from rdflib.namespace import DCTERMS, FOAF, RDF
from rdflib.term import _is_valid_uri  # pyright: ignore[reportPrivateUsage]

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
from fdpindex.selection import Selection

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Mapping
    from typing import Any

    from rdflib.term import Node

    from fdpindex.outbound import OutboundClient, OutboundResponse

log = structlog.get_logger(__name__)

DCAT = DCAT3  # DCAT 3: dcat:DatasetSeries, dcat:seriesMember, dcat:resource
HYDRA = Namespace("http://www.w3.org/ns/hydra/core#")
XHV = Namespace("http://www.w3.org/1999/xhtml/vocab#")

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
NEXT_PAGE = (HYDRA.next, HYDRA.nextPage, XHV.next)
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
# A queued document is its URL after flags, space-separated (URLs hold no spaces):
# "page" (a page of a paged catalogue), "below" (reached below a catalogue a
# selection names), "keep" (linked from a kept resource).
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


def find_roots(graph: Graph, url: str, *, paged: bool = False) -> list[URIRef]:
    """The registered resource (§5.1): the one whose IRI is the URL, else the top ones.

    A top catalogue that describes only one of what it lists, with at least two
    others as bare links, is context, not content: a portal's page for one dataset
    that names the dataset's catalogue and the catalogue's other datasets.
    Then the root is the one it describes, so a loose record stays loose. A
    catalogue that describes several of what it lists is content, even when it
    links more. A document with a next page (in it, or ``paged``: a ``Link``
    header) is a listing: its catalogue is the root, whatever one page describes.
    """
    typed = typed_resources(graph)
    for candidate in _variants(url):
        if URIRef(candidate) in typed:
            return [URIRef(candidate)]
    top = _top(graph, typed)
    if paged or any(True for p in NEXT_PAGE for _ in graph.subjects(p, None)):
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
        if len(described) == 1 and len(listed) > 2:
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
    # For the selection (TASKS 12.4): each resource's classes, in the order it was
    # reached; the resources that lead to it; where each link was found.
    starts: list[str] = field(default_factory=lambda: [])
    kinds: dict[str, set[URIRef]] = field(default_factory=lambda: {})
    parents: dict[str, list[str]] = field(default_factory=lambda: {})
    link_sources: list[tuple[str, str]] = field(default_factory=lambda: [])


def _address(text: str) -> bool:
    text = text.strip()
    return urlsplit(text).scheme in ("http", "https") or text.startswith(("?", "/"))


def read_document(
    graph: Graph, url: str, *, registered: bool, page: bool, paged: bool = False
) -> Document:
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
        starts = find_roots(graph, url, paged=paged)
    else:
        starts = _top(graph, typed)
    found: dict[URIRef, set[URIRef]] = {}
    links: list[str] = []
    parents: dict[str, list[str]] = {}
    link_sources: list[tuple[str, str]] = []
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
                if not isinstance(target, URIRef) or target == node:
                    continue
                if _described(graph, target):
                    parents.setdefault(str(target), []).append(str(node))
                    if target not in found:
                        implied = {IMPLIED[predicate]} if predicate in IMPLIED else set()
                        queue.append((target, typed.get(target) or implied))
                else:
                    links.append(str(target))
                    link_sources.append((str(node), str(target)))
    document = Document(
        links=list(dict.fromkeys(links)),
        starts=[str(s) for s in starts],
        kinds={str(n): c for n, c in found.items() if len(str(n)) <= MAX_IRI},
        parents=parents,
        link_sources=link_sources,
    )
    for node in found:
        if len(str(node)) > MAX_IRI:
            continue
        document.resources[str(node)] = _closure(graph, node, found, typed)
    if own is not None and str(own) in document.resources:
        document.own.add(str(own))
    # Some portals (older CKAN DCAT) give the next page as a string: a web address, or
    # one relative to the page ("?page=2", "/catalog?page=2"), is followed as a link.
    pages = [
        urljoin(url, str(o).strip())
        for p in NEXT_PAGE
        for o in graph.objects(None, p)
        if isinstance(o, URIRef) or (isinstance(o, Literal) and _address(str(o)))
    ]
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
    """Every member of a gzip file (pigz and ``cat a.gz b.gz`` make several), within
    ``limit`` once unpacked; a file cut short is an error, not a shorter dump."""
    out = bytearray()
    rest = data
    while rest:
        inflater = zlib.decompressobj(zlib.MAX_WBITS | 16)
        try:
            out += inflater.decompress(rest, limit + 1 - len(out))
        except zlib.error as err:
            raise DocumentError(f"cannot decompress: {err}") from err
        if len(out) > limit or inflater.unconsumed_tail:
            raise DocumentError("response too large once decompressed")
        if not inflater.eof:
            raise DocumentError("cannot decompress: the file is cut short")
        rest = inflater.unused_data
        if rest and rest[:2] != b"\x1f\x8b":
            break  # trailing bytes that are no gzip member, as some servers add
    return bytes(out)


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


@dataclass
class Selected:
    """What a document keeps under a selection, and the links to follow, as queue items."""

    kept: list[str]
    left_out: int
    links: list[str]


def select(
    document: Document,
    selection: Selection | None,
    *,
    registered: bool,
    incoming: frozenset[str] = frozenset(),
) -> Selected:
    """Apply the selection (TASKS 12.4) to one document.

    A dataset or series is kept when a rule matches it, or when it is part of a
    kept dataset; a distribution, data service or untyped part when what leads
    to it is kept (or it is the registered resource); a catalogue record with
    its topic; a catalogue when something below it is kept, it still has links
    to follow, or it is the registered resource. ``incoming`` carries the
    context of the link that led to the document: ``below`` a listed
    catalogue, ``keep`` from a kept resource. Links are followed from
    catalogues and from kept resources.
    """
    kinds = document.kinds
    starts = set(document.starts)
    if selection is None:
        links = [_item(target) for _, target in document.link_sources]
        return Selected(list(kinds), 0, list(dict.fromkeys(links)))
    catalogs = selection.catalogs
    below: dict[str, bool] = {}
    kept: dict[str, bool] = {}
    later: list[str] = []
    for iri, classes in kinds.items():
        parents = document.parents.get(iri, [])
        start = iri in starts
        below[iri] = (
            iri in catalogs
            or any(below.get(p, False) for p in parents)
            or (start and "below" in incoming)
        )
        parent_kept = any(
            kept.get(p, False) and CATALOG not in kinds.get(p, set()) for p in parents
        )
        parent_kept = parent_kept or (start and "keep" in incoming)
        if classes & {DATASET, SERIES}:
            graph = document.resources.get(iri)
            kept[iri] = parent_kept or (
                graph is not None and selection.keeps(graph, URIRef(iri), below_catalog=below[iri])
            )
        elif classes & {CATALOG, RECORD}:
            later.append(iri)
        else:
            kept[iri] = parent_kept or (start and registered)
    children: dict[str, list[str]] = {}
    for child, parents in document.parents.items():
        for parent in parents:
            children.setdefault(parent, []).append(child)
    linking = {source for source, _ in document.link_sources}

    def holds(iri: str, seen: frozenset[str]) -> bool:
        if iri in kept:
            return kept[iri]
        if iri in seen:
            return False
        nested = seen | {iri}
        return any(holds(child, nested) for child in children.get(iri, []))

    for iri in later:
        is_catalog = CATALOG in kinds[iri]
        kept[iri] = holds(iri, frozenset()) or (
            is_catalog and (iri in linking or (iri in starts and registered))
        )
    links: list[str] = []
    for source, target in document.link_sources:
        if CATALOG in kinds.get(source, set()):
            links.append(_item(target, below=below.get(source, False)))
        elif kept.get(source, False):
            links.append(_item(target, below=below.get(source, False), keep=True))
    chosen = [iri for iri in kinds if kept.get(iri, False)]
    return Selected(chosen, len(kinds) - len(chosen), list(dict.fromkeys(links)))


def _item(url: str, *, page: bool = False, below: bool = False, keep: bool = False) -> str:
    """A queued document: its URL after the flags that say how it was reached."""
    flags = [f for f, on in (("page", page), ("below", below), ("keep", keep)) if on]
    return " ".join([*flags, url])


def _flags(item: str) -> tuple[frozenset[str], str]:
    *flags, url = item.split(" ")
    return frozenset(flags), url


_IRI_SAFE = ":/?#[]@!$&'()*+,;=%~"


def repair_iris(graph: Graph) -> Graph:
    """Percent-encode IRIs that cannot be written (a space, say), as portals' RDF/XML
    and JSON-LD let through; a triple whose IRI still cannot be written is left out.
    One such IRI would otherwise make the whole harvest fail when it is stored."""

    def fixed(term: Any) -> Any:
        if isinstance(term, URIRef) and not _is_valid_uri(term):
            return URIRef(quote(str(term), safe=_IRI_SAFE))
        return term

    if all(_is_valid_uri(t) for t in graph.all_nodes() if isinstance(t, URIRef)):
        return graph
    repaired = Graph()
    for prefix, namespace in graph.namespaces():
        repaired.bind(prefix, namespace)
    for triple in graph:
        s, p, o = (fixed(t) for t in triple)
        if all(_is_valid_uri(t) for t in (s, p, o) if isinstance(t, URIRef)):
            repaired.add((s, p, o))
    return repaired


def _parse(
    text: str,
    media: str,
    url: str,
    genid: str,
    *,
    registered: bool,
    page: bool,
    selection: Selection | None,
    incoming: frozenset[str],
    paged: bool = False,
) -> tuple[Document, Selected]:
    graph = skolemize(repair_iris(parse_rdf(text, media, url)), genid)
    document = read_document(graph, url, registered=registered, page=page, paged=paged)
    return document, select(document, selection, registered=registered, incoming=incoming)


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
    links: tuple[str, ...]  # queue items: flags, then the URL
    next: tuple[str, ...]
    selection: str | None = None  # the selection's key it was read with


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
    selection: Selection | None = None,
) -> HarvestResult:
    """One budgeted run of a walk over a DCAT source (the FDP walk's counterpart).

    ``max_nodes`` bounds the resources a run stores; a document is read whole,
    so one dump may take more. ``dump_max_bytes`` is the limit of the
    registered document (a dump, gzip unpacked included); the outbound limit
    holds for the others. ``seen`` are documents and resources earlier runs of
    the walk read; ``read_in_walk`` the resources among them, whose stored
    version a listing in this run adds to.

    ``selection`` (TASKS 12.4) decides per document what is kept; what it
    leaves out is counted (``left_out``) and not followed. A document read
    under other rules is read again, not reused.
    """
    known = known or {}
    documents = documents or {}
    result = HarvestResult()
    genid_root = _genid_root(genid)
    start = urldefrag(client_url)[0]
    # Sites by host: a portal's IRIs are often http while its API is https.
    allowed = {_site(start), *(_site(o) for o in origins)}
    key = selection.key if selection is not None else None
    pending: deque[str] = deque(dict.fromkeys(queue if queue is not None else [start]))
    visited: set[str] = {*seen, *(_flags(item)[1] for item in pending)}
    produced: dict[str, Graph] = {}
    own: set[str] = set()
    reused: dict[str, KnownNode] = {}
    reused_own: set[str] = set()
    deadline = time.monotonic() + max_seconds
    total_bytes = 0

    def enqueue(items: Iterable[str]) -> None:
        for item in items:
            flags, url = _flags(item)
            url = urldefrag(url)[0]
            if url in visited or url in produced:
                continue
            visited.add(url)
            if len(url) > MAX_IRI:
                # No column holds it (source_document.url): storing it would fail the
                # run's transaction, on every run. Left aside, as an off-site link is.
                log.warning("dcat_address_too_long", url=url[:200])
                continue
            if _site(url) not in allowed:
                result.skipped_off_origin += 1
                continue
            pending.append(" ".join([*sorted(flags), url]))

    def pages_of(urls: Iterable[str]) -> list[str]:
        return [_item(u, page=True) for u in urls]

    def failed(url: str, reason: str, stored: KnownDocument | None) -> None:
        result.failed[url] = reason
        result.unreached_below.add(url)
        if stored is not None:  # what it listed before still says where the walk goes on
            enqueue(stored.links)
            enqueue(pages_of(stored.next))

    def stored_graph(iri: str) -> Graph:
        graph = Graph()
        graph.parse(data=known[iri].ntriples, format="nt")
        return graph

    def reuse(
        url: str,
        stored: KnownDocument,
        etag: str | None,
        last_modified: str | None,
        *,
        page: bool,
    ) -> None:
        # An unchanged document still says what it said: what it gave a resource is in
        # the stored version, which a changed document read in the same walk adds to
        # rather than replaces. Its own resource (on its own URL) is as stored, and what
        # listings say of it gives way, as when it is read.
        mine = set() if page else set(_variants(url))
        for iri in stored.resources:
            node = known.get(iri)
            if node is None:
                continue
            is_own = iri in mine
            if iri not in produced:
                reused[iri] = node
                if is_own:
                    reused_own.add(iri)
            elif is_own:
                produced[iri] = stored_graph(iri)
                own.add(iri)
            elif iri not in own:
                _merge(produced[iri], stored_graph(iri))
        enqueue(stored.links)
        enqueue(pages_of(stored.next))
        result.documents.append(
            DocumentState(
                url,
                (etag or stored.etag or "")[:512] or None,
                (last_modified or stored.last_modified or "")[:64] or None,
                stored.content_hash,
                list(stored.resources),
                list(stored.links),
                list(stored.next),
                key,
            )
        )

    def keep(iri: str, graph: Graph, is_own: bool) -> None:
        if iri in reused_own and not is_own:
            return  # its own document is unchanged: a listing does not override it
        if reused.pop(iri, None) is not None and not is_own:
            # Also given by an unchanged document this walk: add to what it said.
            base = stored_graph(iri)
            _merge(base, graph)
            produced[iri] = base
            return
        reused_own.discard(iri)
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
        # Resources and documents both count: pages that restate one catalogue add no
        # resource, and would otherwise be read without end within a run.
        resources = len(produced) + len(reused) + len(result.failed)
        if max(resources, len(result.documents)) >= max_nodes:
            result.limit_reached = True
            break
        remaining = deadline - time.monotonic()
        if remaining <= 0 or total_bytes >= max_bytes:
            result.limit_reached = True
            break
        item = pending.popleft()
        flags, url = _flags(item)
        page = "page" in flags
        registered = url == start and not page
        stored = documents.get(url)
        if stored is not None and stored.selection != key:
            stored = None  # read under other rules: read it again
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
            if err.kind == "timeout" and page:
                # A slow listing page: every page after it is known only from it, so a
                # failure would cut the walk off there. It is read again at the next
                # run, as after a 429; one that keeps timing out ends the walk once it
                # has made no progress for a day (STALLED_WALK_ENDS_AFTER).
                pending.appendleft(item)
                result.timed_out = url
                break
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
            reuse(url, stored, etag, last_modified, page=page)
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
            reuse(url, stored, etag, last_modified, page=page)
            continue
        try:
            document, selected = await asyncio.to_thread(
                _parse,
                text,
                media,
                url,
                genid,
                registered=registered,
                page=page,
                selection=selection,
                incoming=flags - {"page"},
                paged=bool(_link_next(response)),
            )
        except RdfParseError as err:
            failed(url, f"cannot parse: {err}", stored)
            continue
        total_bytes += len(text)
        for iri in selected.kept:
            if iri.startswith(genid_root) and not iri.startswith(genid):
                # The index's own IRI for another entry's blank node: not this source's
                # to give, and it would be stored as a copy of that entry's resource.
                log.warning("dcat_foreign_genid", client_url=client_url, iri=iri[:200])
                continue
            keep(iri, document.resources[iri], iri in document.own)
        result.left_out += selected.left_out
        pages = list(dict.fromkeys([*document.next, *_link_next(response)]))
        enqueue(selected.links)
        enqueue(pages_of(pages))
        result.documents.append(
            DocumentState(
                url,
                etag[:512] if etag else None,
                last_modified[:64] if last_modified else None,
                content_hash,
                selected.kept,
                selected.links,
                pages,
                key,
            )
        )
    result.queue = list(pending)

    def finish() -> list[HarvestedGraph]:
        nodes: list[HarvestedGraph] = []
        for iri, graph in produced.items():
            try:
                nodes.append(serialise(graph, iri))
            except Exception as err:  # rdflib refuses what it cannot write
                result.failed[iri] = f"cannot store: {err}"[:200]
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
        left_out=result.left_out,
        limit_reached=result.limit_reached,
        queued=len(result.queue),
    )
    return result


_GENID_PATH = "/.well-known/genid/"
_GENID_URN = "urn:fdpindex:genid:"


def _genid_root(genid: str) -> str:
    """Where every entry's skolem IRIs live, from one entry's base (:func:`genid_base`)."""
    if _GENID_PATH in genid:
        return genid[: genid.index(_GENID_PATH) + len(_GENID_PATH)]
    return _GENID_URN if genid.startswith(_GENID_URN) else genid


def genid_base(public_url: str | None, entry_id: object) -> str:
    """Where a source's skolem IRIs live (design note §5.3)."""
    if public_url:
        return f"{public_url.rstrip('/')}{_GENID_PATH}{entry_id}/"
    return f"{_GENID_URN}{entry_id}:"
