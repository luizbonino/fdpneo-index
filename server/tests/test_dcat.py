"""Plain DCAT sources: registration and the reader (TASKS 12.2, 12.3)."""

from __future__ import annotations

import gzip
from typing import Any

import pytest
from rdflib import RDF, Graph, Namespace, URIRef
from sqlalchemy import select

from fdpindex.dcat import (
    DocumentError,
    _gunzip,  # pyright: ignore[reportPrivateUsage]
    find_roots,
    read_document,
    root_metadata,
    skolemize,
)
from fdpindex.models import EntryPermit, EntryState, HarvestedNode, HarvestRecord, SourceDocument
from tests.conftest import FakeNetwork, Services
from tests.test_api import (
    ADMIN,
    Api,
    api,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)

pytestmark = pytest.mark.unit

DCAT = Namespace("http://www.w3.org/ns/dcat#")
DCT = Namespace("http://purl.org/dc/terms/")
P = "https://portal.example.org"
PREFIXES = """
@prefix dcat: <http://www.w3.org/ns/dcat#> .
@prefix dct: <http://purl.org/dc/terms/> .
@prefix foaf: <http://xmlns.com/foaf/0.1/> .
@prefix hydra: <http://www.w3.org/ns/hydra/core#> .
"""

CATALOG = f"""{PREFIXES}
<{P}/catalog> a dcat:Catalog ;
    dct:title "Portal"@en ;
    dct:publisher <{P}/org> ;
    dcat:dataset <{P}/dataset/a> , <{P}/dataset/b> , <{P}/dataset/c> .
<{P}/org> a foaf:Agent ; foaf:name "Portal organisation" .
<{P}/dataset/a> a dcat:Dataset ;
    dct:title "A" ;
    dcat:distribution <{P}/dist/a1> .
<{P}/dist/a1> a dcat:Distribution ;
    dcat:accessURL <https://files.example.org/a1.csv> .
<{P}/dataset/b> a dcat:Dataset ;
    dct:title "B" ;
    dcat:distribution [ a dcat:Distribution ;
        dcat:downloadURL <https://files.example.org/b.csv> ] .
"""
# Dataset c is only linked: the reader fetches it. Its document describes its
# catalogue too, with a sibling the reader must not take from there.
DATASET_C = f"""{PREFIXES}
<{P}/dataset/c> a dcat:Dataset ;
    dct:title "C" ;
    dct:isPartOf <{P}/catalog> .
<{P}/catalog> a dcat:Catalog ;
    dct:title "Something else" ;
    dcat:dataset <{P}/dataset/c> , <{P}/dataset/elsewhere> .
"""


def _graph(text: str, url: str) -> Graph:
    return Graph().parse(data=text, format="turtle", publicID=url)


async def _register(services: Services, url: str, **extra: Any) -> Any:
    outcome = await services.index.register(
        url, remote_addr=None, actor="admin", kind="dcat", **extra
    )
    await services.jobs.drain()
    return outcome.entry.uuid


async def _nodes(services: Services, entry_id: Any) -> dict[str, HarvestedNode]:
    async with services.session_factory() as session:
        rows = await session.scalars(
            select(HarvestedNode).where(HarvestedNode.entry_uuid == entry_id)
        )
        return {row.node_iri: row for row in rows}


async def _records(services: Services) -> list[HarvestRecord]:
    async with services.session_factory() as session:
        return list(await session.scalars(select(HarvestRecord).order_by(HarvestRecord.started_at)))


def _requested(network: FakeNetwork) -> list[str]:
    return [str(r.url) for r in network.requests]


# --- the reader's parts ------------------------------------------------------------------


def test_a_document_is_split_by_subject_and_leaves_links() -> None:
    url = f"{P}/catalog.ttl"
    graph = skolemize(_graph(CATALOG, url), "urn:test:")
    document = read_document(graph, url, registered=True, page=False)
    resources = set(document.resources)
    [blank] = [r for r in resources if r.startswith("urn:test:")]
    assert resources == {
        f"{P}/catalog",
        f"{P}/dataset/a",
        f"{P}/dist/a1",
        f"{P}/dataset/b",
        blank,
    }
    assert document.links == [f"{P}/dataset/c"]  # linked, not described
    catalog = document.resources[f"{P}/catalog"]
    # The publisher stays with the catalogue; datasets are nodes of their own.
    assert (URIRef(f"{P}/org"), None, None) in catalog
    assert (URIRef(f"{P}/dataset/a"), DCT.title, None) not in catalog
    # A distribution's data is not followed.
    assert "https://files.example.org/a1.csv" not in document.links


def test_a_loose_record_brings_what_lies_below_not_above() -> None:
    url = f"{P}/dataset/c"
    document = read_document(_graph(DATASET_C, url), url, registered=False, page=False)
    assert set(document.resources) == {url}
    assert document.links == []
    assert document.own == {url}
    # Its link up stays a link; the catalogue's triples are not copied into it.
    node = document.resources[url]
    assert (URIRef(url), DCT.isPartOf, URIRef(f"{P}/catalog")) in node
    assert (URIRef(f"{P}/catalog"), None, None) not in node


def test_a_service_leads_to_what_it_serves_only_when_registered() -> None:
    text = f"""{PREFIXES}
    <{P}/api> a dcat:DataService ; dct:title "API" ; dcat:servesDataset <{P}/dataset/x> .
    """
    url = f"{P}/api"
    assert read_document(_graph(text, url), url, registered=True, page=False).links == [
        f"{P}/dataset/x"
    ]
    assert read_document(_graph(text, url), url, registered=False, page=False).links == []


def test_blank_node_datasets_get_stable_iris() -> None:
    text = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dcat:dataset [ a dcat:Dataset ; dct:identifier "ds-1" ;
        dct:title "One" ] , [ a dcat:Dataset ; dct:title "Two" ] .
    """
    first = skolemize(_graph(text, P), "urn:g:")
    retitled = text.replace('"One"', '"One, retitled"').replace('"Two"', '"Two, retitled"')
    again = skolemize(_graph(retitled, P), "urn:g:")
    named = {str(s) for s in first.subjects(RDF.type, DCAT.Dataset)}
    renamed = {str(s) for s in again.subjects(RDF.type, DCAT.Dataset)}
    assert all(iri.startswith("urn:g:") for iri in named)
    # With an identifier, the IRI survives a change; without one it follows the content.
    assert len(named & renamed) == 1


def test_roots_and_what_the_directory_shows() -> None:
    url = f"{P}/dump.ttl"
    assert find_roots(_graph(CATALOG, url), url) == [URIRef(f"{P}/catalog")]
    meta = root_metadata(_graph(CATALOG, url), url)
    assert meta is not None
    assert (meta.metadata["title"], meta.metadata["dcatType"]) == ("Portal", "Catalog")
    assert meta.metadata["publisherName"] == "Portal organisation"
    loose = root_metadata(_graph(DATASET_C, f"{P}/dataset/c"), f"{P}/dataset/c")
    assert loose is not None and loose.metadata["dcatType"] == "Dataset"
    foaf_only = f'{PREFIXES} <{P}/me> a foaf:Person ; foaf:name "Me" .'
    assert root_metadata(_graph(foaf_only, P), P) is None


def test_gzip_is_unpacked_within_its_limit() -> None:
    data = gzip.compress(b"x" * 1000)
    assert _gunzip(data, 1000) == b"x" * 1000
    with pytest.raises(DocumentError):
        _gunzip(data, 999)
    with pytest.raises(DocumentError):
        _gunzip(b"\x1f\x8bnot gzip", 1000)


# --- registering and reading a source ------------------------------------------------------


async def test_a_catalogue_is_read_through_its_dcat_relations(
    services: Services, network: FakeNetwork
) -> None:
    network.serve(f"{P}/catalog.ttl", CATALOG)
    network.serve(f"{P}/dataset/c", DATASET_C)
    entry_id = await _register(services, f"{P}/catalog.ttl")
    entry = await services.index.get_entry(entry_id)
    assert (entry.kind, entry.state, entry.permit) == (
        "dcat",
        EntryState.VALID,
        EntryPermit.ACCEPTED,
    )
    assert entry.repository_metadata["title"] == "Portal"
    nodes = await _nodes(services, entry_id)
    assert {
        f"{P}/catalog",
        f"{P}/dataset/a",
        f"{P}/dist/a1",
        f"{P}/dataset/b",
        f"{P}/dataset/c",
    } <= set(nodes)
    assert len(nodes) == 6  # and b's blank distribution, under the index's own IRI
    # The catalogue as its own document said it, not as c's document did.
    assert '"Portal"@en' in nodes[f"{P}/catalog"].ntriples
    assert "Something else" not in nodes[f"{P}/catalog"].ntriples
    requested = _requested(network)
    assert f"{P}/dataset/elsewhere" not in requested
    assert not any("files.example.org" in u for u in requested)
    [record] = await _records(services)
    assert (record.outcome, record.pages_read, record.added) == ("complete", 6, 6)


async def test_pages_are_followed_and_a_restated_catalogue_keeps_every_link(
    services: Services, network: FakeNetwork
) -> None:
    page1 = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dct:title "Portal" ; dcat:dataset <{P}/dataset/a> .
    <{P}/dataset/a> a dcat:Dataset ; dct:title "A" .
    <{P}/api/datasets?page=1> hydra:next <{P}/api/datasets?page=2> .
    """
    page2 = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dct:title "Portal" ; dcat:dataset <{P}/dataset/b> .
    <{P}/dataset/b> a dcat:Dataset ; dct:title "B" .
    """
    network.serve(f"{P}/api/datasets?page=1", page1)
    network.serve(f"{P}/api/datasets?page=2", page2)
    entry_id = await _register(services, f"{P}/api/datasets?page=1")
    nodes = await _nodes(services, entry_id)
    assert set(nodes) == {f"{P}/catalog", f"{P}/dataset/a", f"{P}/dataset/b"}
    catalog = nodes[f"{P}/catalog"].ntriples
    assert f"<{P}/dataset/a>" in catalog and f"<{P}/dataset/b>" in catalog


async def test_a_gzipped_dump(services: Services, network: FakeNetwork) -> None:
    network.serve(
        f"{P}/dump.ttl.gz",
        gzip.compress(CATALOG.encode()),
        content_type="application/gzip",
    )
    network.serve(f"{P}/dataset/c", DATASET_C)
    entry_id = await _register(services, f"{P}/dump.ttl.gz")
    assert len(await _nodes(services, entry_id)) == 6


async def test_unchanged_documents_are_reused_and_removals_follow_the_source(
    services: Services, network: FakeNetwork
) -> None:
    network.serve(f"{P}/catalog.ttl", CATALOG)
    network.etags[f"{P}/catalog.ttl"] = '"v1"'
    network.serve(f"{P}/dataset/c", DATASET_C)
    entry_id = await _register(services, f"{P}/catalog.ttl")
    async with services.session_factory() as session:
        stored = await session.scalar(
            select(SourceDocument).where(SourceDocument.url == f"{P}/catalog.ttl")
        )
    assert stored is not None and stored.etag == '"v1"' and f"{P}/dataset/a" in stored.resources

    await services.index.harvest_entry(entry_id)
    await services.jobs.drain()
    second = (await _records(services))[-1]
    assert (second.outcome, second.changed, second.removed) == ("complete", 0, 0)
    assert second.not_modified == second.pages_read == 6

    # Dataset b leaves the catalogue: it goes, with its distribution.
    network.etags.pop(f"{P}/catalog.ttl")
    network.serve(
        f"{P}/catalog.ttl",
        CATALOG.replace(f", <{P}/dataset/b> ", " ").split(f"<{P}/dataset/b> a")[0],
    )
    await services.index.harvest_entry(entry_id)
    await services.jobs.drain()
    third = (await _records(services))[-1]
    assert third.outcome == "complete" and third.removed == 2
    assert f"{P}/dataset/b" not in await _nodes(services, entry_id)


async def test_a_failed_document_removes_nothing(services: Services, network: FakeNetwork) -> None:
    network.serve(f"{P}/catalog.ttl", CATALOG)
    network.serve(f"{P}/dataset/c", DATASET_C)
    entry_id = await _register(services, f"{P}/catalog.ttl")
    network.failing.add(f"{P}/catalog.ttl")
    await services.index.harvest_entry(entry_id)
    await services.jobs.drain()
    last = (await _records(services))[-1]
    assert last.outcome == "partial" and last.removed == 0
    nodes = await _nodes(services, entry_id)
    assert len(nodes) == 6
    assert nodes[f"{P}/dataset/a"].stale_since is not None


async def test_a_document_without_dcat_is_invalid(services: Services, network: FakeNetwork) -> None:
    network.serve(f"{P}/me.ttl", f'{PREFIXES} <{P}/me> a foaf:Person ; foaf:name "Me" .')
    outcome = await services.index.register(
        f"{P}/me.ttl", remote_addr=None, actor="admin", kind="dcat"
    )
    assert outcome.entry.state is EntryState.INVALID
    assert outcome.error == "No DCAT resource found"


# --- over the API -------------------------------------------------------------------------


def test_a_visitor_proposes_a_source_and_an_administrator_approves_it(
    api: Api,  # noqa: F811
    network: FakeNetwork,
) -> None:
    network.serve(f"{P}/catalog.ttl", CATALOG)
    body = {"clientUrl": f"{P}/catalog.ttl", "kind": "dcat"}
    proposed = api.client.post("/index/register", json=body).json()
    # Pending although this index accepts FDPs without an administrator.
    assert (proposed["kind"], proposed["permit"], proposed["state"]) == (
        "dcat",
        "PENDING",
        "ACTIVE",
    )
    assert proposed["title"] == "Portal"
    # One URL, one kind.
    again = api.client.post("/index/register", json={"clientUrl": f"{P}/catalog.ttl"})
    assert again.status_code == 400
    [entry] = api.client.get("/index/entries", params={"permit": "pending"}, headers=ADMIN).json()[
        "content"
    ]
    assert entry["kind"] == "dcat"
    api.client.put(f"/index/entries/{entry['uuid']}", json={"permit": "ACCEPTED"}, headers=ADMIN)

    graph = Graph().parse(
        data=api.client.get("/", headers={"Accept": "text/turtle"}).text, format="turtle"
    )
    directory = URIRef("http://testserver/#directory")
    assert (directory, DCAT.catalog, URIRef(f"{P}/catalog")) in graph
    assert (URIRef(f"{P}/catalog"), RDF.type, DCAT.Catalog) in graph
    assert list(graph.objects(directory, DCAT.service)) == []
