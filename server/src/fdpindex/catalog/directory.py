"""The index's description of itself (TASKS 16.2; design note hierarchy §4.1).

``GET /`` in RDF, on request (``format`` or an RDF type in ``Accept``; the
JSON service information stays the default):

* the index: ``fdp-o:FAIRDataPointIndex`` (a metadata service and the agent of
  its harvests, FDP-O 2.1), ``dcat:DataService``, with ``dcat:servesDataset``
  its directory and, when it is on, its catalogue feed;
* its **directory**, ``<{public URL}/#directory>``: a ``dcat:Catalog`` that
  lists every FDP visitors can see with ``dcat:service``, and has for each a
  catalogue record of the index's own, ``<{public URL}/#entry-{uuid}>``, with
  the FDP's state in the index (``fdp-o:indexState``), when it was registered
  (``dct:issued``) and when the index last read its root metadata
  (``fdp-o:fetchedAt``).

DCAT sources (TASKS 12.2) are listed with ``dcat:catalog`` when they are a
catalogue and ``dcat:resource`` otherwise, typed with their DCAT class, not as
FDPs.

A parent index reads this to learn what an index lists and in which state;
the copies themselves come from the catalogue feed. The FDP's IRI is the
subject of its root metadata, as in the feed, or its URL until the index has
read it. ``/index/entries`` keeps the reference's JSON contract.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from rdflib import RDF, XSD, Graph, Literal, URIRef

from fdpindex.catalog.feed import DCAT, DCT, FOAF, CatalogMeta, bind, describe_catalogue
from fdpindex.provenance import FDPO, describe_index, index_iri

if TYPE_CHECKING:
    from collections.abc import Sequence
    from datetime import datetime

    from fdpindex.models import IndexEntry

RDFS_SEE_ALSO = URIRef("http://www.w3.org/2000/01/rdf-schema#seeAlso")
DCAT3_RESOURCE = URIRef("http://www.w3.org/ns/dcat#resource")  # DCAT 3; not in rdflib's DCAT

INDEX_STATES = {
    "UNKNOWN": FDPO.IndexStateUnknown,
    "ACTIVE": FDPO.IndexStateActive,
    "INACTIVE": FDPO.IndexStateInactive,
    "UNREACHABLE": FDPO.IndexStateUnreachable,
    "INVALID": FDPO.IndexStateInvalid,
}


def _time(moment: datetime) -> Literal:
    return Literal(moment.isoformat(), datatype=XSD.dateTime)


def fdp_iri(entry: IndexEntry) -> str:
    """The FDP as the index names it: its root metadata's subject, else its URL."""
    return entry.repository_uri or entry.client_url


def directory_graph(
    *,
    base: str,
    meta: CatalogMeta,
    entries: Sequence[tuple[IndexEntry, str]],
    feed_iri: str | None,
) -> Graph:
    """The index, its directory and the FDPs in it, each with its state (API state names)."""
    graph = bind(Graph())
    root = index_iri(base)
    index = describe_index(graph, base, meta.title)
    graph.add((index, RDF.type, DCAT.DataService))
    graph.add((index, DCT.description, Literal(meta.description, lang="en")))
    graph.add((index, DCAT.endpointURL, URIRef(root)))
    directory = URIRef(f"{root}#directory")
    describe_catalogue(graph, directory, meta)
    graph.add((index, DCAT.servesDataset, directory))
    if feed_iri is not None:
        graph.add((index, DCAT.servesDataset, URIRef(feed_iri)))
        graph.add((URIRef(feed_iri), RDF.type, DCAT.Catalog))
    for entry, state in entries:
        fdp = URIRef(fdp_iri(entry))
        record = URIRef(f"{root}#entry-{entry.uuid}")
        graph.add((directory, DCAT.record, record))
        if entry.kind == "dcat":
            dcat_type = (entry.repository_metadata or {}).get("dcatType") or "Resource"
            graph.add((directory, DCAT.catalog if dcat_type == "Catalog" else DCAT3_RESOURCE, fdp))
            graph.add((fdp, RDF.type, DCAT[dcat_type]))
            graph.add((record, DCT.source, URIRef(entry.client_url)))  # where it is read
        else:
            graph.add((directory, DCAT.service, fdp))
            graph.add((fdp, RDF.type, FDPO.FAIRDataPoint))
            graph.add((fdp, DCAT.endpointURL, URIRef(entry.client_url)))
        title = (entry.repository_metadata or {}).get("title")
        if title:
            graph.add((fdp, DCT.title, Literal(title)))
        graph.add((record, RDF.type, DCAT.CatalogRecord))
        graph.add((record, FOAF.primaryTopic, fdp))
        graph.add((record, DCT.issued, _time(entry.created_at)))
        graph.add((record, DCT.modified, _time(entry.updated_at)))
        if entry.last_retrieval_at is not None:
            graph.add((record, FDPO.fetchedAt, _time(entry.last_retrieval_at)))
        graph.add((record, FDPO.indexState, INDEX_STATES.get(state, FDPO.IndexStateUnknown)))
        graph.add((record, RDFS_SEE_ALSO, URIRef(f"{base.rstrip('/')}/index/entries/{entry.uuid}")))
    return graph
