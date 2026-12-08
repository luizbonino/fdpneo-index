"""Indexes of indexes: a parent reading its children (TASKS 16.3 to 16.7).

The children here are real indexes: each test builds them as apps, lets them
harvest the fake FDP, and serves what they publish (``GET /`` in RDF and the
catalogue feed) on the fake network, where the parent reads it.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import ExitStack
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from fastapi.testclient import TestClient
from rdflib import RDF, Graph, Namespace, URIRef

from fdpindex.auth import token_digest
from fdpindex.config import Settings
from fdpindex.hierarchy import describe, feed_url, read_feed_page
from fdpindex.main import create_app
from fdpindex.service import FULL_READ_EVERY
from tests.conftest import FDP, FakeNetwork, public_resolver
from tests.test_api import ADMIN, TOKEN
from tests.test_conformance_service import serve

pytestmark = pytest.mark.unit

DCAT = Namespace("http://www.w3.org/ns/dcat#")
FOAF = Namespace("http://xmlns.com/foaf/0.1/")
FDPO = Namespace("https://w3id.org/fdp/fdp-o#")
PROV = Namespace("http://www.w3.org/ns/prov#")

CHILD = "https://child.example.org"
PARENT = "https://parent.example.org"
TOP = "https://top.example.org"
OTHER_FDP = "https://other-fdp.example.org"


class Node:
    """One index, an app of its own on the shared fake network."""

    def __init__(self, client: TestClient, public_url: str, network: FakeNetwork) -> None:
        self.client = client
        self.url = public_url
        self.network = network

    @property
    def app(self) -> Any:
        return self.client.app

    def call(self, function: Any) -> Any:
        portal = self.client.portal
        assert portal is not None
        return portal.call(function)

    def settle(self) -> None:
        for _ in range(3):
            self.call(self.app.state.jobs.drain)
            self.call(self.app.state.search.indexer.sync_once)

    def publish(self) -> None:
        """Serve what this index publishes where a parent reads it."""
        root = self.client.get("/", headers={"Accept": "text/turtle"})
        assert root.status_code == 200, root.text
        self.network.serve(f"{self.url}/", root.text)
        feed = self.client.get(
            "/index/catalog", params={"size": "500"}, headers={"Accept": "text/turtle"}
        )
        assert feed.status_code == 200, feed.text
        self.network.serve(feed_url(f"{self.url}/index/catalog", since=None), feed.text)

    def add_index(self, url: str) -> dict[str, Any]:
        """Register a child as an administrator. Through the service, not the API: the unit
        tests' SQLite has one connection, so a request still reading while the harvest job
        writes would roll the job's writes back (PostgreSQL has no such limit)."""
        index = self.app.state.index
        outcome = self.call(
            lambda: index.register(f"{url}/", remote_addr=None, actor="admin", kind="index")
        )
        self.settle()
        return self.entry(str(outcome.entry.uuid))

    def harvest(self, uuid: str) -> None:
        index = self.app.state.index
        self.call(lambda: index.harvest_entry(UUID(uuid)))
        self.settle()

    def entries(self, **params: str) -> list[dict[str, Any]]:
        response = self.client.get(
            "/index/entries", params={"state": "ALL", "size": "100", **params}, headers=ADMIN
        )
        assert response.status_code == 200, response.text
        return response.json()["content"]

    def entry(self, uuid: str) -> dict[str, Any]:
        response = self.client.get(f"/index/entries/{uuid}", headers=ADMIN)
        assert response.status_code == 200, response.text
        return response.json()

    def memberships(self, uuid: str) -> list[dict[str, Any]]:
        response = self.client.get(f"/index/entries/{uuid}/memberships", headers=ADMIN)
        assert response.status_code == 200, response.text
        return response.json()

    def search(self, **params: Any) -> dict[str, Any]:
        response = self.client.get("/index/search", params=params)
        assert response.status_code == 200, response.text
        return response.json()


@pytest.fixture
def make(network: FakeNetwork) -> Iterator[Any]:
    with ExitStack() as stack:

        def build(public_url: str) -> Node:
            config = Settings(
                database_url="sqlite+aiosqlite://",
                admin_tokens=[token_digest(TOKEN)],
                worker_concurrency=1,
                search_enabled=True,
                conformance_enabled=False,
                public_url=public_url,
            )
            app = create_app(
                config,
                transport=httpx.MockTransport(network.handler),
                resolver=public_resolver,
                create_tables=True,
                configure_logs=False,
                run_scheduler=False,
            )
            client = stack.enter_context(TestClient(app))
            node = Node(client, public_url, network)
            node.call(app.state.search.indexer.stop)
            return node

        yield build


@pytest.fixture
def child(make: Any, network: FakeNetwork) -> Node:
    """A child index that harvested the fake FDP, and publishes it."""
    serve(network)
    node: Node = make(CHILD)
    assert node.client.post("/", json={"clientUrl": FDP}).status_code == 204
    node.settle()
    node.publish()
    return node


def _fdp_requests(network: FakeNetwork, start: int) -> list[str]:
    return [str(r.url) for r in network.requests[start:] if str(r.url).startswith(FDP)]


# --- reading -----------------------------------------------------------------------------


DESCRIPTION = f"""
@prefix dcat: <http://www.w3.org/ns/dcat#> .
@prefix dct: <http://purl.org/dc/terms/> .
@prefix foaf: <http://xmlns.com/foaf/0.1/> .
@prefix fdp-o: <https://w3id.org/fdp/fdp-o#> .
@prefix hydra: <http://www.w3.org/ns/hydra/core#> .

<{CHILD}/> a fdp-o:FAIRDataPointIndex , dcat:DataService ;
    dct:title "Child"@en ;
    dcat:servesDataset <{CHILD}/#directory> , <{CHILD}/index/catalog> .
<{CHILD}/index/catalog> a dcat:Catalog , hydra:Collection .
<{CHILD}/#directory> a dcat:Catalog ;
    dcat:service <{FDP}> , <{OTHER_FDP}> , <https://loop.example.org> ;
    dcat:catalog <https://grand.example.org/#directory> ;
    dcat:record <{CHILD}/#entry-1> , <{CHILD}/#entry-2> , <{CHILD}/#entry-3> .
<https://grand.example.org/> a fdp-o:FAIRDataPointIndex ;
    dct:title "Grandchild" ;
    dcat:servesDataset <https://grand.example.org/#directory> .
<https://grand.example.org/#directory> dcat:catalog <{PARENT}/#directory> .
<{PARENT}/> a fdp-o:FAIRDataPointIndex ; dcat:servesDataset <{PARENT}/#directory> .
<{FDP}> a fdp-o:FAIRDataPoint ; dct:title "Direct" ; dcat:endpointURL <{FDP}> .
<{OTHER_FDP}> a fdp-o:FAIRDataPoint ; dcat:endpointURL <{OTHER_FDP}> .
<https://loop.example.org> a fdp-o:FAIRDataPoint .
<{CHILD}/#entry-1> a dcat:CatalogRecord ; foaf:primaryTopic <{FDP}> ;
    fdp-o:indexState fdp-o:IndexStateActive .
<{CHILD}/#entry-2> a dcat:CatalogRecord ; foaf:primaryTopic <{OTHER_FDP}> ;
    fdp-o:indexState fdp-o:IndexStateUnreachable ;
    fdp-o:indexedVia <https://grand.example.org/> .
<{CHILD}/#entry-3> a dcat:CatalogRecord ; foaf:primaryTopic <https://loop.example.org> ;
    fdp-o:indexedVia <https://grand.example.org/> , <{PARENT}/> .
"""


def test_describe_reads_an_index_and_cuts_what_comes_back() -> None:
    graph = Graph().parse(data=DESCRIPTION, format="turtle")
    found = describe(graph, f"{CHILD}/", own=f"{PARENT}/")
    assert found is not None
    assert found.iri == f"{CHILD}/"
    assert found.title == "Child"
    assert found.feed == f"{CHILD}/index/catalog"
    assert found.directory == f"{CHILD}/#directory"
    by_iri = {m.iri: m for m in found.members}
    assert set(by_iri) == {FDP, OTHER_FDP}
    assert by_iri[FDP].state == "ACTIVE" and by_iri[FDP].title == "Direct"
    assert by_iri[OTHER_FDP].via == ("https://grand.example.org/",)
    assert by_iri[OTHER_FDP].depth == 2
    # Listed through the parent itself: a cycle, left out and counted.
    assert found.dropped == 1
    # The tree below stops where it reaches the reading index.
    assert [(n.iri, n.parent) for n in found.indexes] == [("https://grand.example.org/", None)]
    assert describe(Graph().parse(data="<a:b> <a:c> <a:d> .", format="turtle"), CHILD) is None


def test_a_feed_page_splits_into_copies_by_source() -> None:
    page = f"""
    @prefix dcat: <http://www.w3.org/ns/dcat#> .
    @prefix dct: <http://purl.org/dc/terms/> .
    @prefix foaf: <http://xmlns.com/foaf/0.1/> .
    @prefix prov: <http://www.w3.org/ns/prov#> .
    @prefix fdp-o: <https://w3id.org/fdp/fdp-o#> .
    @prefix hydra: <http://www.w3.org/ns/hydra/core#> .
    <{CHILD}/index/catalog> a dcat:Catalog ; dcat:dataset <{FDP}/d1> ;
        hydra:view [ hydra:next <{CHILD}/index/catalog?after=9> ] .
    <{CHILD}/r/1> a dcat:CatalogRecord ; foaf:primaryTopic <{FDP}/d1> ;
        prov:hadPrimarySource <{FDP}> .
    <{CHILD}/r/2> a dcat:CatalogRecord ; foaf:primaryTopic <{FDP}/d2> ;
        fdp-o:indexedVia <{PARENT}/> .
    <{FDP}/d1> a dcat:Dataset ; dct:title "One" ; dcat:distribution <{FDP}/x1> ;
        dct:publisher [ foaf:name "Someone" ] .
    <{FDP}/x1> a dcat:Distribution ; dcat:accessURL <https://files.example.org/1> .
    <{FDP}/d2> a dcat:Dataset ; dct:title "Two" .
    """
    graph = Graph().parse(data=page, format="turtle")
    found = read_feed_page(graph, f"{CHILD}/index/catalog", own=f"{PARENT}/", genid="urn:x:")
    assert found.next == f"{CHILD}/index/catalog?after=9"
    assert found.records == 2 and found.dropped == 1  # r/2 came through the parent
    copies = {c.iri: c for c in found.copies}
    assert set(copies) == {f"{FDP}/d1", f"{FDP}/x1"}  # the distribution goes with it
    assert copies[f"{FDP}/d1"].member == FDP
    assert copies[f"{FDP}/d1"].record == f"{CHILD}/r/1"
    dataset = copies[f"{FDP}/d1"].graph
    assert len(list(dataset.objects(None, FOAF.name))) == 1  # its blank publisher with it
    assert (URIRef(f"{CHILD}/r/1"), None, None) not in dataset  # the child's record is not
    assert (URIRef(f"{FDP}/x1"), None, None) not in dataset  # a node of its own


# --- a parent and its child --------------------------------------------------------------


def test_a_parent_copies_a_child_through_its_catalogue(
    make: Any, child: Node, network: FakeNetwork
) -> None:
    parent: Node = make(PARENT)
    before = len(network.requests)
    added = parent.add_index(CHILD)
    assert added["kind"] == "index" and added["permit"] == "ACCEPTED"
    # The parent never contacts the FDP: everything came through the child.
    assert _fdp_requests(network, before) == []

    entries = {e["kind"]: e for e in parent.entries()}
    fdp = entries["fdp"]
    assert fdp["clientUrl"] == FDP
    assert fdp["direct"] is False and fdp["through"] == added["uuid"]
    assert fdp["state"] == "ACTIVE"
    detail = parent.entry(fdp["uuid"])
    assert detail["harvest"]["nodes"] >= 5
    assert [(m["index"], m["depth"]) for m in parent.memberships(fdp["uuid"])] == [(f"{CHILD}/", 1)]
    child_view = parent.entry(added["uuid"])["childIndex"]
    assert child_view["members"] == 1 and child_view["feed"] == f"{CHILD}/index/catalog"
    assert child_view["lastFullRead"] is not None

    # Search over the copies, and the Index facet.
    everything = parent.search(q="")
    assert everything["totalResults"] >= 4
    indexes = {i["value"]: i for i in everything["indexes"]}
    assert indexes["self"]["count"] == 0
    assert indexes[f"{CHILD}/"]["count"] == everything["totalResults"]
    assert indexes[f"{CHILD}/"]["uuid"] == added["uuid"]
    assert parent.search(via="self")["totalResults"] == 0
    assert parent.search(via=f"{CHILD}/")["totalResults"] == everything["totalResults"]
    assert [e["clientUrl"] for e in parent.entries(via=f"{CHILD}/")] == [FDP]
    assert [e["kind"] for e in parent.entries(via="self")] == ["index"]

    # What the parent publishes says how it got the copies.
    directory = Graph().parse(
        data=parent.client.get("/", headers={"Accept": "text/turtle"}).text, format="turtle"
    )
    own = URIRef(f"{PARENT}/#directory")
    assert (own, DCAT.catalog, URIRef(f"{CHILD}/#directory")) in directory
    assert (URIRef(f"{CHILD}/"), RDF.type, FDPO.FAIRDataPointIndex) in directory
    [record] = [
        r
        for r in directory.objects(own, DCAT.record)
        if directory.value(r, FOAF.primaryTopic) == URIRef(FDP)
    ]
    assert directory.value(record, FDPO.indexedVia) == URIRef(f"{CHILD}/")
    feed = Graph().parse(
        data=parent.client.get("/index/catalog", headers={"Accept": "text/turtle"}).text,
        format="turtle",
    )
    records = list(feed.subjects(RDF.type, DCAT.CatalogRecord))
    assert records
    for item in records:
        assert feed.value(item, PROV.hadPrimarySource) == URIRef(FDP)
        assert feed.value(item, FDPO.indexedVia) == URIRef(f"{CHILD}/")
        derived = {str(o) for o in feed.objects(item, PROV.wasDerivedFrom)}
        assert any(d.startswith(f"{CHILD}/index/catalog/records/") for d in derived)

    # Health: the copies are measured, the walk is the child's.
    index = parent.app.state.index
    parent.call(index.schedule_health)
    parent.settle()
    health = parent.client.get(f"/index/entries/{fdp['uuid']}/health", headers=ADMIN)
    assert health.status_code == 200, health.text
    assert health.json()["copied"] is True
    assert "not-linked-in-dcat" in health.json()["notApplicable"]


def test_a_grandparent_sees_the_whole_chain(make: Any, child: Node) -> None:
    parent: Node = make(PARENT)
    parent.add_index(CHILD)
    parent.publish()
    top: Node = make(TOP)
    top.add_index(PARENT)
    [fdp] = top.entries(kind="fdp")
    assert fdp["through"] is not None
    memberships = top.memberships(fdp["uuid"])
    assert sorted((m["index"], m["depth"]) for m in memberships) == [
        (f"{CHILD}/", 2),
        (f"{PARENT}/", 1),
    ]
    info = top.client.get("/index/entries/info").json()["indexes"]
    assert [(i["iri"], i["parent"], bool(i["uuid"])) for i in info] == [
        (f"{PARENT}/", None, True),
        (f"{CHILD}/", f"{PARENT}/", False),
    ]
    indexes = {i["value"]: i for i in top.search(q="")["indexes"]}
    assert indexes[f"{CHILD}/"]["parent"] == f"{PARENT}/"
    assert indexes[f"{CHILD}/"]["count"] == indexes[f"{PARENT}/"]["count"] > 0
    assert top.search(via=f"{CHILD}/")["totalResults"] == indexes[f"{CHILD}/"]["count"]


def test_a_cycle_is_cut(make: Any, child: Node, network: FakeNetwork) -> None:
    """The child indexes the parent, and the parent the child: nothing comes back."""
    parent: Node = make(PARENT)
    parent.add_index(CHILD)
    parent.publish()
    child.add_index(PARENT)
    child.publish()
    parent.settle()
    parent.harvest(parent.entries(kind="index")[0]["uuid"])
    assert len(parent.entries(kind="fdp")) == 1
    [fdp] = parent.entries(kind="fdp")
    assert {m["index"] for m in parent.memberships(fdp["uuid"])} == {f"{CHILD}/"}


def test_an_index_that_pings_waits_for_an_administrator(make: Any, child: Node) -> None:
    parent: Node = make(PARENT)
    assert parent.client.post("/", json={"clientUrl": f"{CHILD}/"}).status_code == 204
    parent.settle()
    [entry] = parent.entries(permit="all")
    assert entry["kind"] == "index"
    assert entry["permit"] == "PENDING"
    assert parent.entries(kind="fdp", permit="all") == []  # nothing read before approval


def test_an_fdp_registered_here_is_read_here(make: Any, child: Node, network: FakeNetwork) -> None:
    parent: Node = make(PARENT)
    assert parent.client.post("/", json={"clientUrl": FDP}).status_code == 204
    parent.settle()
    added = parent.add_index(CHILD)
    [fdp] = parent.entries(kind="fdp")
    assert fdp["direct"] is True and fdp["through"] is None
    assert [m["index"] for m in parent.memberships(fdp["uuid"])] == [f"{CHILD}/"]
    assert parent.entry(added["uuid"])["childIndex"]["members"] == 1
    indexes = {i["value"]: i["count"] for i in parent.search(q="")["indexes"]}
    assert indexes["self"] == indexes[f"{CHILD}/"] > 0


def test_rejecting_a_child_removes_what_only_it_listed(make: Any, child: Node) -> None:
    parent: Node = make(PARENT)
    added = parent.add_index(CHILD)
    assert len(parent.entries(kind="fdp")) == 1
    response = parent.client.put(
        f"/index/entries/{added['uuid']}", json={"permit": "REJECTED"}, headers=ADMIN
    )
    assert response.status_code == 200, response.text
    parent.settle()
    assert parent.entries(kind="fdp", permit="all") == []
    assert parent.search(q="")["totalResults"] == 0


def test_leaving_out_an_fdp_of_a_child(make: Any, child: Node) -> None:
    parent: Node = make(PARENT)
    added = parent.add_index(CHILD)
    [fdp] = parent.entries(kind="fdp")
    parent.client.put(f"/index/entries/{fdp['uuid']}", json={"permit": "REJECTED"}, headers=ADMIN)
    parent.harvest(added["uuid"])
    [kept] = parent.entries(kind="fdp", permit="rejected")
    assert kept["uuid"] == fdp["uuid"]
    assert parent.search(q="")["totalResults"] == 0


def test_harvesting_a_childs_fdps_directly(make: Any, child: Node, network: FakeNetwork) -> None:
    parent: Node = make(PARENT)
    added = parent.add_index(CHILD)
    before = len(network.requests)
    response = parent.client.put(
        f"/index/entries/{added['uuid']}",
        json={"options": {"harvestDirectly": True}},
        headers=ADMIN,
    )
    assert response.status_code == 200, response.text
    assert response.json()["options"]["harvestDirectly"] is True
    [fdp] = parent.entries(kind="fdp")
    assert fdp["through"] is None and fdp["direct"] is False
    # The index walks it itself now.
    parent.harvest(fdp["uuid"])
    assert _fdp_requests(network, before)
    detail = parent.entry(fdp["uuid"])
    assert detail["harvest"]["nodes"] >= 5
    assert [m["index"] for m in parent.memberships(fdp["uuid"])] == [f"{CHILD}/"]


def test_later_reads_take_what_changed_and_every_seventh_all(
    make: Any, child: Node, network: FakeNetwork
) -> None:
    parent: Node = make(PARENT)
    added = parent.add_index(CHILD)
    index = parent.app.state.index
    feed = f"{CHILD}/index/catalog"
    body = network.pages[feed_url(feed, since=None)][2]
    kinds: list[bool] = []
    for _ in range(FULL_READ_EVERY):
        reading = parent.call(lambda: index.child_index(UUID(added["uuid"])))
        incremental = not reading.full_needed and reading.reads_since_full + 1 < FULL_READ_EVERY
        kinds.append(incremental)
        expected = (
            feed_url(feed, since=reading.read_since - timedelta(minutes=5))
            if incremental
            else feed_url(feed, since=None)
        )
        network.serve(expected, body)
        before = len(network.requests)
        parent.harvest(added["uuid"])
        asked = [str(r.url) for r in network.requests[before:] if str(r.url).startswith(feed)]
        assert asked == [expected]
        assert ("since=" in asked[0]) is incremental
    # The first read was full; then six of what changed, then a full one again.
    assert kinds == [True] * (FULL_READ_EVERY - 1) + [False]
    # Nothing changed hands, so nothing was removed along the way.
    [fdp] = parent.entries(kind="fdp")
    assert parent.entry(fdp["uuid"])["harvest"]["nodes"] >= 5


def test_an_index_pings_its_parents(make: Any, network: FakeNetwork) -> None:
    node: Node = make(CHILD)
    index = node.app.state.index
    index._parents = [f"{PARENT}/"]  # pyright: ignore[reportPrivateUsage]
    before = len(network.requests)
    assert node.call(index.ping_parents) == 1
    [ping] = [r for r in network.requests[before:] if r.method == "POST"]
    assert str(ping.url) == f"{PARENT}/"
    assert json.loads(ping.content) == {"clientUrl": f"{CHILD}/"}
    assert node.call(index.ping_parents) == 0  # not again before its interval


def test_an_index_registered_as_an_fdp_becomes_an_index(make: Any, child: Node) -> None:
    parent: Node = make(PARENT)
    index = parent.app.state.index
    outcome = parent.call(
        lambda: index.register(f"{CHILD}/", remote_addr=None, actor="admin", kind="fdp")
    )
    parent.settle()
    entry = parent.entry(str(outcome.entry.uuid))
    assert entry["kind"] == "index"
    assert entry["permit"] == "ACCEPTED"  # an administrator registered it
    assert len(parent.entries(kind="fdp")) == 1


def test_checking_a_copied_fdp_does_not_register_it_here(make: Any, child: Node) -> None:
    parent: Node = make(PARENT)
    parent.add_index(CHILD)
    index = parent.app.state.index
    parent.call(lambda: index.admin_trigger(FDP, actor="admin", remote_addr=None))
    [fdp] = parent.entries(kind="fdp")
    assert fdp["direct"] is False and fdp["through"] is not None
    # A ping from the FDP itself does: it registers with this index.
    assert parent.client.post("/", json={"clientUrl": FDP}).status_code == 204
    parent.settle()
    [fdp] = parent.entries(kind="fdp")
    assert fdp["direct"] is True and fdp["through"] is None
