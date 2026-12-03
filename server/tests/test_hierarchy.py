"""Indexes of indexes: what every index publishes for a parent (TASKS 16.2)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
from rdflib import RDF, Graph, Namespace, URIRef

from tests.conftest import FDP
from tests.test_api import (
    ADMIN,
    Api,
    api,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)
from tests.test_conformance_service import (
    SearchApi,
    search_api,  # noqa: F401  # pyright: ignore[reportUnusedImport]
)

pytestmark = pytest.mark.unit

DCAT = Namespace("http://www.w3.org/ns/dcat#")
DCT = Namespace("http://purl.org/dc/terms/")
FOAF = Namespace("http://xmlns.com/foaf/0.1/")
FDPO = Namespace("https://w3id.org/fdp/fdp-o#")
HYDRA = Namespace("http://www.w3.org/ns/hydra/core#")
INDEX = URIRef("http://testserver/")
DIRECTORY = URIRef("http://testserver/#directory")


def _rdf(api: Api, **headers: str) -> Graph:  # noqa: F811
    response = api.client.get("/", headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers["vary"] == "Accept"
    return Graph().parse(data=response.text, format="turtle")


def test_json_stays_the_default_answer(api: Api) -> None:  # noqa: F811
    for headers in ({}, {"Accept": "application/json"}, {"Accept": "text/html,*/*"}):
        body = api.client.get("/", headers=headers).json()
        assert body["name"] == "FDPneo Index"
    # JSON first wins over an RDF type later in the list.
    response = api.client.get("/", headers={"Accept": "application/json, text/turtle"})
    assert response.headers["content-type"].startswith("application/json")


def test_an_index_describes_itself_and_its_fdps(api: Api) -> None:  # noqa: F811
    assert api.ping(FDP).status_code == 204
    graph = _rdf(api, Accept="text/turtle")
    assert (INDEX, RDF.type, FDPO.FAIRDataPointIndex) in graph
    assert (INDEX, RDF.type, DCAT.DataService) in graph
    assert (INDEX, DCAT.servesDataset, DIRECTORY) in graph
    assert (DIRECTORY, RDF.type, DCAT.Catalog) in graph
    [fdp] = list(graph.objects(DIRECTORY, DCAT.service))
    assert (fdp, RDF.type, FDPO.FAIRDataPoint) in graph
    assert graph.value(fdp, DCAT.endpointURL) == URIRef(FDP)
    [record] = list(graph.objects(DIRECTORY, DCAT.record))
    assert graph.value(record, FOAF.primaryTopic) == fdp
    assert graph.value(record, FDPO.indexState) == FDPO.IndexStateActive
    assert graph.value(record, FDPO.fetchedAt) is not None
    assert graph.value(record, DCT.issued) is not None

    # format= works as well as Accept, in every RDF format.
    jsonld = api.client.get("/", params={"format": "jsonld"})
    assert jsonld.headers["content-type"].startswith("application/ld+json")


def test_fdps_visitors_cannot_see_are_not_listed(api: Api) -> None:  # noqa: F811
    assert api.ping(FDP).status_code == 204
    [entry] = api.client.get("/index/entries", params={"state": "ALL"}, headers=ADMIN).json()[
        "content"
    ]
    api.client.put(f"/index/entries/{entry['uuid']}", json={"permit": "REJECTED"}, headers=ADMIN)
    graph = _rdf(api, Accept="text/turtle")
    assert list(graph.objects(DIRECTORY, DCAT.service)) == []
    assert (INDEX, RDF.type, FDPO.FAIRDataPointIndex) in graph


def test_the_feed_is_named_when_it_is_on(search_api: SearchApi) -> None:  # noqa: F811
    response = search_api.client.get("/", headers={"Accept": "text/turtle"})
    graph = Graph().parse(data=response.text, format="turtle")
    feed = URIRef("http://testserver/index/catalog")
    assert (INDEX, DCAT.servesDataset, feed) in graph


def _feed(search_api: SearchApi, **params: str) -> Graph:  # noqa: F811
    response = search_api.client.get(
        "/index/catalog", params=params, headers={"Accept": "text/turtle"}
    )
    assert response.status_code == 200, response.text
    return Graph().parse(data=response.text, format="turtle")


def test_the_feed_gives_what_changed_since(search_api: SearchApi) -> None:  # noqa: F811
    catalog = URIRef("http://testserver/index/catalog")
    everything = _feed(search_api)
    total = int(everything.value(catalog, HYDRA.totalItems))  # pyright: ignore[reportArgumentType]
    assert total == 5
    past = (datetime.now(UTC) - timedelta(days=1)).isoformat()
    assert int(_feed(search_api, since=past).value(catalog, HYDRA.totalItems)) == total  # pyright: ignore[reportArgumentType]
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    later = _feed(search_api, since=future)
    assert int(later.value(catalog, HYDRA.totalItems)) == 0  # pyright: ignore[reportArgumentType]
    assert list(later.objects(catalog, DCAT.record)) == []
    # Without a time zone, the moment is UTC; the pages keep since.
    paged = _feed(search_api, since=past[:19], size="2")
    following = paged.value(paged.value(catalog, HYDRA.view), HYDRA.next)
    assert following is not None and "since=" in str(following)
    assert search_api.client.get("/index/catalog", params={"since": "yesterday"}).status_code == 400
