"""Plain DCAT sources: registration and the reader (TASKS 12.2, 12.3)."""

from __future__ import annotations

import gzip
import json
from datetime import timedelta
from typing import Any

import pytest
from rdflib import RDF, Graph, Namespace, URIRef
from sqlalchemy import select, update

from fdpindex.db import utcnow
from fdpindex.dcat import (
    DocumentError,
    _gunzip,  # pyright: ignore[reportPrivateUsage]
    find_roots,
    read_document,
    root_metadata,
    skolemize,
)
from fdpindex.models import (
    EntryPermit,
    EntryState,
    HarvestedNode,
    HarvestRecord,
    HarvestWalk,
    SourceDocument,
)
from tests.conftest import FakeNetwork, Services
from tests.test_api import (
    ADMIN,
    Api,
    api,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)
from tests.test_conformance_service import (
    search_api,  # noqa: F401  # pyright: ignore[reportUnusedImport]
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
    # Several members (pigz, cat a.gz b.gz): all of them, and the limit over all.
    two = gzip.compress(b"a" * 600) + gzip.compress(b"b" * 400)
    assert _gunzip(two, 1000) == b"a" * 600 + b"b" * 400
    with pytest.raises(DocumentError):
        _gunzip(two, 999)
    with pytest.raises(DocumentError):
        _gunzip(data[:-12], 1000)  # cut short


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


# --- selection (TASKS 12.4) ----------------------------------------------------------------

HEAL = "http://publications.europa.eu/resource/authority/data-theme/HEAL"
SELECTIVE = f"""{PREFIXES}
<{P}/catalog> a dcat:Catalog ; dct:title "Portal" ;
    dcat:dataset <{P}/dataset/health> , <{P}/dataset/roads> , <{P}/dataset/rare> ,
        <{P}/dataset/linked> .
<{P}/dataset/health> a dcat:Dataset ; dct:title "Hospital beds" ;
    dcat:theme <{HEAL}> ;
    dcat:distribution <{P}/dist/health1> , <{P}/dist/health2> .
<{P}/dist/health1> a dcat:Distribution ; dcat:accessURL <https://files.example.org/h.csv> .
<{P}/dataset/roads> a dcat:Dataset ; dct:title "Road works" ;
    dcat:keyword "roads" ;
    dcat:distribution <{P}/dist/roads1> , <{P}/dist/roads2> .
<{P}/dist/roads1> a dcat:Distribution ; dcat:accessURL <https://files.example.org/r.csv> .
<{P}/dataset/rare> a dcat:Dataset ; dct:title "Registry" ;
    dct:description "Patients with a Rare Disease in the region." .
"""
LINKED = f"""{PREFIXES}
<{P}/dataset/linked> a dcat:Dataset ; dct:title "Linked one" ; dcat:keyword "Rare diseases" .
"""
HEALTH2 = f'{PREFIXES} <{P}/dist/health2> a dcat:Distribution ; dct:title "H2" .'


def _selection(*rules: dict[str, Any], prefixes: dict[str, str] | None = None) -> Any:
    from fdpindex.network import NetworkProfile
    from fdpindex.selection import KeepRule, build

    profile = NetworkProfile(prefixes=prefixes or {})
    return build([KeepRule.model_validate(r) for r in rules], profile.expand)


def test_rules_match_datasets() -> None:
    graph = _graph(SELECTIVE, P)

    def kept(selection: Any, iri: str) -> bool:
        return selection.keeps(graph, URIRef(iri), below_catalog=False)

    theme = _selection({"theme": [HEAL]})
    assert kept(theme, f"{P}/dataset/health") and not kept(theme, f"{P}/dataset/roads")
    # Whole words, any case, in titles and descriptions.
    text = _selection({"text": ["rare disease"]})
    assert kept(text, f"{P}/dataset/rare") and not kept(text, f"{P}/dataset/health")
    assert not kept(_selection({"text": ["rare dis"]}), f"{P}/dataset/rare")
    keyword = _selection({"keyword": ["ROADS"]})
    assert kept(keyword, f"{P}/dataset/roads")
    # Any property, with CURIEs from the profile's prefixes; one rule of several suffices.
    either = _selection(
        {"property": "dcat:theme", "values": ["eu-theme:HEAL"]},
        {"keyword": ["roads"]},
        prefixes={"eu-theme": "http://publications.europa.eu/resource/authority/data-theme/"},
    )
    assert kept(either, f"{P}/dataset/health") and kept(either, f"{P}/dataset/roads")
    assert not kept(either, f"{P}/dataset/rare")
    assert _selection() is None  # no rules: everything


def test_rules_are_checked() -> None:
    from pydantic import ValidationError

    from fdpindex.network import ProfileError, parse
    from fdpindex.selection import KeepRule

    for bad in ({"theme": [HEAL], "keyword": ["x"]}, {"property": "dct:subject"}, {"text": []}, {}):
        with pytest.raises(ValidationError):
            KeepRule.model_validate(bad)
    with pytest.raises(ProfileError):
        parse("profile: 1\nsources:\n  keep:\n    - theme: [nope:HEAL]\n")
    assert parse("profile: 1\nsources:\n  keep:\n    - keyword: [rare]\n").sources.keep


def test_a_document_keeps_what_the_rules_select() -> None:
    from fdpindex.dcat import select

    url = f"{P}/catalog.ttl"
    document = read_document(_graph(SELECTIVE, url), url, registered=True, page=False)
    selected = select(document, _selection({"theme": [HEAL]}), registered=True)
    # The health dataset, its described distribution, and the catalogue above it.
    assert set(selected.kept) == {f"{P}/catalog", f"{P}/dataset/health", f"{P}/dist/health1"}
    assert selected.left_out == 3  # roads, its distribution, rare
    # Links: from the catalogue (to be judged where they are read), and a kept
    # dataset's distribution, which comes with it; not those of left-out datasets.
    assert set(selected.links) == {f"{P}/dataset/linked", f"keep {P}/dist/health2"}


async def _filter(services: Services, *rules: dict[str, Any]) -> None:
    from fdpindex.network import NetworkProfile
    from fdpindex.selection import KeepRule, SourceRules

    settings = await services.settings.get()
    settings.sources.selection = "filter"
    await services.settings.update(settings)
    profile = NetworkProfile(sources=SourceRules(keep=[KeepRule.model_validate(r) for r in rules]))

    async def current() -> NetworkProfile:
        return profile

    services.index.network_profile = current


async def test_a_filtered_source_keeps_what_matches_and_counts_the_rest(
    services: Services, network: FakeNetwork
) -> None:
    network.serve(f"{P}/catalog.ttl", SELECTIVE)
    network.etags[f"{P}/catalog.ttl"] = '"v1"'
    network.serve(f"{P}/dataset/linked", LINKED)
    network.serve(f"{P}/dist/health2", HEALTH2)
    await _filter(services, {"theme": [HEAL]}, {"keyword": ["rare diseases"]})
    entry_id = await _register(services, f"{P}/catalog.ttl")
    assert set(await _nodes(services, entry_id)) == {
        f"{P}/catalog",
        f"{P}/dataset/health",
        f"{P}/dist/health1",
        f"{P}/dist/health2",
        f"{P}/dataset/linked",
    }
    [record] = await _records(services)
    assert (record.outcome, record.runs[0]["leftOut"]) == ("complete", 3)

    # Everything again: the document is read anew although it did not change.
    settings = await services.settings.get()
    settings.sources.selection = "everything"
    await services.settings.update(settings)
    await services.index.harvest_entry(entry_id)
    await services.jobs.drain()
    assert len(await _nodes(services, entry_id)) == 8


async def test_a_loose_record_left_out_keeps_its_entry(
    services: Services, network: FakeNetwork
) -> None:
    network.serve(f"{P}/dataset/linked", LINKED)
    await _filter(services, {"theme": [HEAL]})
    entry_id = await _register(services, f"{P}/dataset/linked")
    assert await _nodes(services, entry_id) == {}
    [record] = await _records(services)
    assert (record.outcome, record.pages_read, record.runs[0]["leftOut"]) == ("complete", 0, 1)


def test_a_source_has_rules_of_its_own(api: Api, network: FakeNetwork) -> None:  # noqa: F811
    network.serve(f"{P}/catalog.ttl", SELECTIVE)
    created = api.client.post(
        "/index/entries",
        # Directory only: no harvest runs beside the requests (one shared SQLite connection).
        json={"clientUrl": f"{P}/catalog.ttl", "kind": "dcat", "options": {"harvest": False}},
        headers=ADMIN,
    ).json()
    url = f"/index/entries/{created['uuid']}"
    rules = [{"keyword": ["roads"]}]
    response = api.client.put(url, json={"options": {"sourceKeep": rules}}, headers=ADMIN)
    assert response.status_code == 200, response.text
    assert response.json()["options"]["sourceKeep"] == rules
    bad = api.client.put(
        url, json={"options": {"sourceKeep": [{"theme": ["nope:HEAL"]}]}}, headers=ADMIN
    )
    assert bad.status_code == 400 and "unknown prefix" in bad.json()["message"]
    cleared = api.client.put(url, json={"options": {"sourceKeep": None}}, headers=ADMIN)
    assert cleared.json()["options"]["sourceKeep"] is None


# --- display (TASKS 12.5) -------------------------------------------------------------------


def _with_a_dcat_source(index: Any, network: FakeNetwork) -> str:
    network.serve(f"{P}/catalog.ttl", CATALOG)
    network.serve(f"{P}/dataset/c", DATASET_C)
    created = index.client.post(
        "/index/entries", json={"clientUrl": f"{P}/catalog.ttl", "kind": "dcat"}, headers=ADMIN
    ).json()
    index.settle()
    return created["uuid"]


def _hits(index: Any, **params: Any) -> dict[str, Any]:
    response = index.client.get("/index/search", params={"type": "dataset", **params})
    assert response.status_code == 200, response.text
    return response.json()


def test_dcat_sources_are_mixed_with_fdps_by_default(
    search_api: Any,  # noqa: F811
    network: FakeNetwork,
) -> None:
    _with_a_dcat_source(search_api, network)
    everything = _hits(search_api, size=50)
    kinds = {hit["fdp"]["kind"] for hit in everything["hits"]}
    assert kinds == {"fdp", "dcat"}
    counts = everything["sourceKinds"]
    assert counts["dcat"] == 3 and counts["fdp"] > 0  # datasets a, b and c
    only = _hits(search_api, source="dcat", size=50)
    assert {hit["fdp"]["kind"] for hit in only["hits"]} == {"dcat"}
    assert only["query"]["source"] == ["dcat"]
    # The counts are of every kind, whichever kind is chosen.
    assert only["sourceKinds"] == counts
    assert search_api.client.get("/index/search", params={"source": "ckan"}).status_code == 400
    feed = search_api.client.get("/index/catalog", headers={"Accept": "text/turtle"}).text
    assert f"{P}/dataset/a" in feed


def test_dcat_sources_apart_show_only_when_asked_for(
    search_api: Any,  # noqa: F811
    network: FakeNetwork,
) -> None:
    _with_a_dcat_source(search_api, network)
    settings = search_api.client.get("/index/settings", headers=ADMIN).json()
    settings.pop("isDefault")
    settings["sources"]["display"] = "apart"
    saved = search_api.client.put("/index/settings", json=settings, headers=ADMIN)
    assert saved.status_code == 200, saved.text
    default = _hits(search_api, size=50)
    assert {hit["fdp"]["kind"] for hit in default["hits"]} == {"fdp"}
    assert default["query"]["source"] == ["fdp"]
    assert default["sourceKinds"]["dcat"] == 3  # so a visitor can ask for them
    asked = _hits(search_api, source="dcat", size=50)
    assert {hit["fdp"]["kind"] for hit in asked["hits"]} == {"dcat"}
    feed = search_api.client.get("/index/catalog", headers={"Accept": "text/turtle"}).text
    assert f"{P}/dataset/a" not in feed


def test_the_directory_tells_dcat_sources_from_fdps(
    search_api: Any,  # noqa: F811
    network: FakeNetwork,
) -> None:
    _with_a_dcat_source(search_api, network)
    info = search_api.client.get("/index/entries/info").json()
    assert info["kinds"] == {"fdp": 1, "dcat": 1, "index": 0}
    only = search_api.client.get("/index/entries", params={"kind": "dcat"}).json()["content"]
    assert [e["kind"] for e in only] == ["dcat"]
    fdps = search_api.client.get("/index/entries", params={"kind": "fdp"}).json()["content"]
    assert [e["kind"] for e in fdps] == ["fdp"]


# --- checks (TASKS 12.6) -------------------------------------------------------------------


async def test_a_dcat_source_has_a_health_report_without_the_fdp_findings(
    services: Services, network: FakeNetwork
) -> None:
    network.serve(f"{P}/catalog.ttl", CATALOG)
    network.serve(f"{P}/dataset/c", DATASET_C)
    entry_id = await _register(services, f"{P}/catalog.ttl")
    assert await services.index.schedule_health() == 1
    await services.jobs.drain()
    health = await services.index.metadata_health(entry_id)
    assert health is not None and health.report is not None
    report = health.report
    assert report["notApplicable"] == [
        "linked-only-in-dcat",
        "not-linked-in-dcat",
        "catalog-without-datasets",
    ]
    assert report["findings"] == []
    assert report["reach"] == "distribution"
    # DCAT's advice applies: dataset c has no distribution.
    [note] = report["notes"]
    assert (note["code"], note["examples"]) == ("dataset-without-distributions", [f"{P}/dataset/c"])
    assert report["status"] == "fine"


# --- what the review of phase 12 found ----------------------------------------------------


def _pages(first_links: str, second_links: str) -> tuple[str, str]:
    page1 = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dct:title "Portal" ; dcat:dataset {first_links} .
    <{P}/dataset/a> a dcat:Dataset ; dct:title "A" .
    <{P}/api/datasets?page=1> hydra:next <{P}/api/datasets?page=2> .
    """
    page2 = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dct:title "Portal" ; dcat:dataset {second_links} .
    <{P}/dataset/b> a dcat:Dataset ; dct:title "B" .
    <{P}/dataset/c> a dcat:Dataset ; dct:title "C" .
    """
    return page1, page2


@pytest.mark.parametrize("unchanged", ["page=1", "page=2"])
async def test_unchanged_and_changed_pages_both_keep_their_links(
    services: Services, network: FakeNetwork, unchanged: str
) -> None:
    """A catalogue restated on an unchanged page and on a changed one keeps both's links."""
    page1, page2 = _pages(f"<{P}/dataset/a>", f"<{P}/dataset/b>")
    network.serve(f"{P}/api/datasets?page=1", page1)
    network.serve(f"{P}/api/datasets?page=2", page2)
    network.etags[f"{P}/api/datasets?{unchanged}"] = '"v1"'
    entry_id = await _register(services, f"{P}/api/datasets?page=1")
    # The other page changes: it adds dataset c.
    if unchanged == "page=1":
        network.serve(
            f"{P}/api/datasets?page=2",
            page2.replace(
                f"dcat:dataset <{P}/dataset/b>", f"dcat:dataset <{P}/dataset/b> , <{P}/dataset/c>"
            ),
        )
    else:
        network.serve(
            f"{P}/api/datasets?page=1",
            page1.replace(
                f"dcat:dataset <{P}/dataset/a>", f"dcat:dataset <{P}/dataset/a> , <{P}/dataset/c>"
            )
            + f'<{P}/dataset/c> a dcat:Dataset ; dct:title "C" .\n',
        )
    await services.index.harvest_entry(entry_id)
    await services.jobs.drain()
    catalog = (await _nodes(services, entry_id))[f"{P}/catalog"].ntriples
    for name in ("a", "b", "c"):
        assert f"<{P}/dataset/{name}>" in catalog, name


async def test_an_unchanged_own_document_is_not_overridden_by_a_listing(
    services: Services, network: FakeNetwork
) -> None:
    catalog = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dcat:dataset <{P}/dataset/c> , <{P}/series/s> .
    """
    series = f"""{PREFIXES}
    <{P}/series/s> a dcat:DatasetSeries ; dct:title "S" ; dcat:seriesMember <{P}/dataset/c> .
    <{P}/dataset/c> a dcat:Dataset ; dct:title "C short" .
    """
    own = f"""{PREFIXES}
    <{P}/dataset/c> a dcat:Dataset ; dct:title "C" ; dct:description "All of C" .
    """
    network.serve(f"{P}/catalog.ttl", catalog)
    network.serve(f"{P}/series/s", series)
    network.serve(f"{P}/dataset/c", own)
    network.etags[f"{P}/dataset/c"] = '"v1"'
    entry_id = await _register(services, f"{P}/catalog.ttl")
    stored = (await _nodes(services, entry_id))[f"{P}/dataset/c"].ntriples
    assert "All of C" in stored and "C short" not in stored
    network.serve(f"{P}/series/s", series.replace('"S"', '"S, renamed"'))
    await services.index.harvest_entry(entry_id)
    await services.jobs.drain()
    stored = (await _nodes(services, entry_id))[f"{P}/dataset/c"].ntriples
    assert "All of C" in stored and "C short" not in stored


async def test_an_iri_with_a_space_does_not_stop_the_harvest(
    services: Services, network: FakeNetwork
) -> None:
    """RDF/XML lets an IRI with a space through; the rest is stored, and it encoded."""
    xml = f"""<?xml version="1.0"?>
    <rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
             xmlns:dcat="http://www.w3.org/ns/dcat#" xmlns:dct="http://purl.org/dc/terms/">
      <dcat:Catalog rdf:about="{P}/catalog">
        <dct:title>Portal</dct:title>
        <dcat:dataset>
          <dcat:Dataset rdf:about="{P}/dataset/my data set">
            <dct:title>Spaced</dct:title>
            <dcat:landingPage rdf:resource="{P}/pages/my page"/>
          </dcat:Dataset>
        </dcat:dataset>
        <dcat:dataset>
          <dcat:Dataset rdf:about="{P}/dataset/plain"><dct:title>Plain</dct:title></dcat:Dataset>
        </dcat:dataset>
      </dcat:Catalog>
    </rdf:RDF>
    """
    network.serve(f"{P}/catalog.rdf", xml, content_type="application/rdf+xml")
    entry_id = await _register(services, f"{P}/catalog.rdf")
    nodes = await _nodes(services, entry_id)
    assert {f"{P}/catalog", f"{P}/dataset/plain", f"{P}/dataset/my%20data%20set"} <= set(nodes)
    assert f"<{P}/pages/my%20page>" in nodes[f"{P}/dataset/my%20data%20set"].ntriples
    [record] = await _records(services)
    assert record.outcome == "complete"


async def test_pages_count_against_the_run_budget(services: Services, network: FakeNetwork) -> None:
    """Pages that each restate the catalogue store no new resource; they still count."""
    for n in range(1, 31):
        network.serve(
            f"{P}/api/datasets?page={n}",
            f"""{PREFIXES}
            <{P}/catalog> a dcat:Catalog ; dct:title "Portal" .
            <{P}/api/datasets?page={n}> hydra:next <{P}/api/datasets?page={n + 1}> .
            """,
        )
    entry_id = await _register(services, f"{P}/api/datasets?page=1")
    await services.index.update_options(entry_id, budget={"run_pages": 5})
    before = len(network.requests)
    await services.index.harvest_entry(entry_id)
    await services.jobs.drain()
    pages = [u for u in _requested(network)[before:] if "/api/datasets?page=" in u]
    assert len(pages) == 5  # a run reads at most five documents
    async with services.session_factory() as session:
        walk = await session.get(HarvestWalk, entry_id)
    assert walk is not None and walk.queue


async def test_a_source_that_answers_empty_keeps_what_it_had(
    services: Services, network: FakeNetwork
) -> None:
    """A portal reindexing answers 200 with no resource: nothing is removed for that."""
    network.serve(f"{P}/catalog.ttl", CATALOG)
    network.serve(f"{P}/dataset/c", DATASET_C)
    entry_id = await _register(services, f"{P}/catalog.ttl")
    assert len(await _nodes(services, entry_id)) == 6
    network.serve(f"{P}/catalog.ttl", PREFIXES)
    await services.index.harvest_entry(entry_id)
    await services.jobs.drain()
    last = (await _records(services))[-1]
    assert last.removed == 0 and last.outcome != "complete"
    nodes = await _nodes(services, entry_id)
    assert len(nodes) == 6
    assert nodes[f"{P}/dataset/a"].fetch_error == (
        "not reached: the source answered without any resource"
    )


@pytest.mark.parametrize(
    ("predicate", "link"),
    [
        ("hydra:nextPage", '"{P}/api/datasets?page=2"'),
        ("hydra:nextPage", '"?page=2"'),
        ("hydra:nextPage", "<{P}/api/datasets?page=2>"),
        # The Linked Data API's paging (datos.gob.es).
        ("<http://www.w3.org/1999/xhtml/vocab#next>", "<{P}/api/datasets?page=2>"),
    ],
)
async def test_a_next_page_is_followed(
    services: Services, network: FakeNetwork, predicate: str, link: str
) -> None:
    page1 = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dcat:dataset <{P}/dataset/a> .
    <{P}/dataset/a> a dcat:Dataset ; dct:title "A" .
    <{P}/api/datasets?page=1> {predicate} {link.format(P=P)} .
    """
    page2 = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dcat:dataset <{P}/dataset/b> .
    <{P}/dataset/b> a dcat:Dataset ; dct:title "B" .
    """
    network.serve(f"{P}/api/datasets?page=1", page1)
    network.serve(f"{P}/api/datasets?page=2", page2)
    entry_id = await _register(services, f"{P}/api/datasets?page=1")
    assert f"{P}/dataset/b" in await _nodes(services, entry_id)


async def test_an_address_too_long_to_store_is_left_aside(
    services: Services, network: FakeNetwork
) -> None:
    long = f"{P}/dataset/{'x' * 2100}"
    network.serve(
        f"{P}/catalog.ttl",
        f"""{PREFIXES}
        <{P}/catalog> a dcat:Catalog ; dcat:dataset <{P}/dataset/a> , <{long}> .
        <{P}/dataset/a> a dcat:Dataset ; dct:title "A" .
        """,
    )
    entry_id = await _register(services, f"{P}/catalog.ttl")
    assert long not in _requested(network)
    assert f"{P}/dataset/a" in await _nodes(services, entry_id)
    async with services.session_factory() as session:
        urls = list(await session.scalars(select(SourceDocument.url)))
    assert all(len(u) <= 2048 for u in urls)


async def test_another_entrys_skolem_iri_is_refused(
    services: Services, network: FakeNetwork
) -> None:
    """A source cannot give a resource under the index's IRI for another entry's node."""
    from uuid import uuid4

    from fdpindex.dcat import genid_base

    foreign = genid_base(services.index._public_url, uuid4()) + "dataset-1"  # pyright: ignore[reportPrivateUsage]
    network.serve(
        f"{P}/catalog.ttl",
        f"""{PREFIXES}
        <{P}/catalog> a dcat:Catalog ; dcat:dataset <{P}/dataset/a> , <{foreign}> .
        <{P}/dataset/a> a dcat:Dataset ; dct:title "A" .
        <{foreign}> a dcat:Dataset ; dct:title "Not this source's" .
        """,
    )
    entry_id = await _register(services, f"{P}/catalog.ttl")
    nodes = await _nodes(services, entry_id)
    assert f"{P}/dataset/a" in nodes and foreign not in nodes


def test_a_catalogue_that_describes_several_of_its_datasets_is_the_root() -> None:
    """Context is a catalogue around one described dataset; four of ten is content."""
    listed = ", ".join(f"<{P}/dataset/{n}>" for n in range(10))
    described = "\n".join(f'<{P}/dataset/{n}> a dcat:Dataset ; dct:title "{n}" .' for n in range(4))
    text = f"{PREFIXES}\n<{P}/catalog> a dcat:Catalog ; dcat:dataset {listed} .\n{described}"
    url = f"{P}/export.ttl"
    assert find_roots(_graph(text, url), url) == [URIRef(f"{P}/catalog")]
    # One described, the rest bare links: a portal's page for that one dataset.
    one = "\n".join(described.split("\n")[:1])
    text = f"{PREFIXES}\n<{P}/catalog> a dcat:Catalog ; dcat:dataset {listed} .\n{one}"
    assert find_roots(_graph(text, url), url) == [URIRef(f"{P}/dataset/0")]
    # Unless the answer is a page of a listing (a Link: rel="next" header).
    assert find_roots(_graph(text, url), url, paged=True) == [URIRef(f"{P}/catalog")]


# --- what the review said was not tested ----------------------------------------------------


def _two_pages() -> tuple[str, str]:
    page1 = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dcat:dataset <{P}/dataset/a> .
    <{P}/dataset/a> a dcat:Dataset ; dct:title "A" .
    """
    page2 = f"""{PREFIXES}
    <{P}/catalog> a dcat:Catalog ; dcat:dataset <{P}/dataset/b> .
    <{P}/dataset/b> a dcat:Dataset ; dct:title "B" .
    """
    return page1, page2


async def test_a_link_header_names_the_next_page(services: Services, network: FakeNetwork) -> None:
    page1, page2 = _two_pages()
    network.serve(f"{P}/api/datasets", page1)
    network.headers[f"{P}/api/datasets"] = {"Link": f'<{P}/api/datasets?page=2>; rel="next"'}
    network.serve(f"{P}/api/datasets?page=2", page2)
    entry_id = await _register(services, f"{P}/api/datasets")
    nodes = await _nodes(services, entry_id)
    assert {f"{P}/dataset/a", f"{P}/dataset/b"} <= set(nodes)


async def test_a_source_asking_to_wait_is_read_on_later(
    services: Services, network: FakeNetwork
) -> None:
    page1, page2 = _two_pages()
    network.serve(
        f"{P}/api/datasets?page=1", page1 + f"<{P}/x> hydra:next <{P}/api/datasets?page=2> ."
    )
    network.serve(f"{P}/api/datasets?page=2", "busy", status=429, content_type="text/plain")
    network.headers[f"{P}/api/datasets?page=2"] = {"Retry-After": "60"}
    entry_id = await _register(services, f"{P}/api/datasets?page=1")
    assert f"{P}/dataset/b" not in await _nodes(services, entry_id)
    async with services.session_factory() as session:
        walk = await session.get(HarvestWalk, entry_id)
    assert walk is not None and walk.queue
    network.serve(f"{P}/api/datasets?page=2", page2)
    network.headers.pop(f"{P}/api/datasets?page=2")
    async with services.session_factory() as session, session.begin():
        await session.execute(
            update(HarvestWalk).values(continue_at=utcnow() - timedelta(seconds=1))
        )
    assert await services.index.schedule_due_walks() == 1
    await services.jobs.drain()
    nodes = await _nodes(services, entry_id)
    assert {f"{P}/dataset/a", f"{P}/dataset/b"} <= set(nodes)
    assert (await _records(services))[-1].outcome == "complete"


async def test_links_to_other_sites_are_not_followed(
    services: Services, network: FakeNetwork
) -> None:
    network.serve(
        f"{P}/catalog.ttl",
        f"""{PREFIXES}
        <{P}/catalog> a dcat:Catalog ;
            dcat:dataset <{P}/dataset/a> , <https://elsewhere.example.org/dataset/z> .
        """,
    )
    network.serve(f"{P}/dataset/a", f'{PREFIXES} <{P}/dataset/a> a dcat:Dataset ; dct:title "A" .')
    entry_id = await _register(services, f"{P}/catalog.ttl")
    assert not [u for u in _requested(network) if "elsewhere.example.org" in u]
    assert f"{P}/dataset/a" in await _nodes(services, entry_id)


# rdflib's JSON-LD parser uses its own deprecated ConjunctiveGraph; warnings are errors here.
@pytest.mark.filterwarnings("ignore::DeprecationWarning")
async def test_a_json_ld_catalogue(services: Services, network: FakeNetwork) -> None:
    document = {
        "@context": {
            "dcat": "http://www.w3.org/ns/dcat#",
            "dct": "http://purl.org/dc/terms/",
            "dataset": {"@id": "dcat:dataset", "@type": "@id"},
        },
        "@id": f"{P}/catalog",
        "@type": "dcat:Catalog",
        "dct:title": "Portal",
        "dataset": [
            {"@id": f"{P}/dataset/j1", "@type": "dcat:Dataset", "dct:title": "J1"},
            {"@id": f"{P}/dataset/j2", "@type": "dcat:Dataset", "dct:title": "J2"},
        ],
    }
    network.serve(f"{P}/catalog.jsonld", json.dumps(document), content_type="application/ld+json")
    entry_id = await _register(services, f"{P}/catalog.jsonld")
    nodes = await _nodes(services, entry_id)
    assert {f"{P}/catalog", f"{P}/dataset/j1", f"{P}/dataset/j2"} <= set(nodes)


async def test_a_listing_page_that_times_out_is_read_again_later(
    services: Services, network: FakeNetwork
) -> None:
    """Every page after a slow one is known only from it: it waits, the walk goes on."""
    page1, page2 = _two_pages()
    second = f"{P}/api/datasets?page=2"
    network.serve(f"{P}/api/datasets?page=1", page1 + f"<{P}/x> hydra:next <{second}> .")
    network.serve(second, page2)
    network.slow.add(second)
    entry_id = await _register(services, f"{P}/api/datasets?page=1")
    assert f"{P}/dataset/b" not in await _nodes(services, entry_id)
    async with services.session_factory() as session:
        walk = await session.get(HarvestWalk, entry_id)
    assert walk is not None and walk.queue == [f"page {second}"] and not walk.failed
    network.slow.discard(second)
    async with services.session_factory() as session, session.begin():
        await session.execute(
            update(HarvestWalk).values(continue_at=utcnow() - timedelta(seconds=1))
        )
    assert await services.index.schedule_due_walks() == 1
    await services.jobs.drain()
    assert {f"{P}/dataset/a", f"{P}/dataset/b"} <= set(await _nodes(services, entry_id))
    assert (await _records(services))[-1].outcome == "complete"
