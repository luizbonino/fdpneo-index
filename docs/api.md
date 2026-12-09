# API examples

Worked examples for programs that use an index. Every request below runs in
the index's test suite against a test index (`tests/test_docs.py`), so they
stay correct. Replace `https://index.example.org` with your index's address.
The full list of operations is in the [API reference](api-reference.md).

Everything public needs no credentials. Visitors' searches and SPARQL
queries are rate-limited per address (120 searches and 30 queries a minute by
default); a `429` answer says when to try again.

## Search

The faceted search as JSON:

```http
GET /index/search?q=registry&type=dataset&size=5
```

```sh
curl -s 'https://index.example.org/index/search?q=registry&type=dataset&size=5'
```

```python
import httpx

hits = httpx.get(
    "https://index.example.org/index/search",
    params={"q": "registry", "type": "dataset", "size": 5},
).json()["hits"]
for hit in hits:
    print(hit["title"], hit["iri"], hit["fdp"]["clientUrl"])
```

Where the index also holds DCAT sources (data portals, catalogues, single
DCAT records), `source=fdp` or `source=dcat` limits the search to one kind
of source, and the answer counts the matches of each (`sourceKinds`). An
index that shows DCAT sources apart searches FDPs only unless `source` asks
for them:

```http
GET /index/search?type=dataset&source=dcat
```

Filters are parameters named after the filter; the values are the ones
`facets` returns. Several values of one filter are alternatives; `!` excludes
a value:

```http
GET /index/search?type=dataset&theme=http://publications.europa.eu/resource/authority/data-theme/HEAL&facets=theme,conformance
```

**Records that meet a profile** this index checks (the "Meets profile"
filter; values are the profiles' specification IRIs, and
`urn:fdpneo-index:conformance:declared` for records that meet what they
declare themselves):

```http
GET /index/search?type=dataset&conformance=https://semiceu.github.io/DCAT-AP/releases/3.0.1/
```

Field prefixes in `q` narrow words to one field: `title:cancer`,
`keyword:asthma`, `publisher:"Example University"`.

**Typed filters**: `POST /index/search` takes the same search as JSON with a
list of filters (see [Search and SPARQL](search-and-sparql.md)):

```http
POST /index/search
Content-Type: application/json

{"q": "", "types": ["dataset"], "filters": [{"field": "modified", "op": "gte", "value": "2020-01-01"}]}
```

**All results**: page with `page` and `size` (up to 100), or follow `cursor`
for a stable walk through everything:

```http
GET /index/search?type=dataset&size=2&sort=modified
```

**As RDF**: `output=ttl` (or `jsonld`, `nt`, `rdf`) returns the hits as a
DCAT catalogue page:

```http
GET /index/search?q=registry&output=ttl
```

## One resource

A hit's `id` names it in the index:

```http
GET /index/search/resources/{id}
```

The answer has its values with labels, its parents and children, and its
copies in other FDPs; `?format=ttl` returns the harvested triples.

## SPARQL

```http
GET /index/sparql?query=SELECT%20(COUNT(*)%20AS%20?n)%20WHERE%20%7B%20GRAPH%20?g%20%7B%20?d%20a%20dcat:Dataset%20%7D%20%7D
```

```sh
curl -s https://index.example.org/index/sparql \
  -H 'Accept: application/sparql-results+json' \
  --data-urlencode 'query=SELECT ?title WHERE { GRAPH ?g { ?d a dcat:Dataset ; dct:title ?title } } LIMIT 10'
```

Common prefixes (`dcat:`, `dct:`, `foaf:` …) are declared for you. Each FDP is
a named graph (its address); `fdpindex:entries` describes the FDPs
themselves. Read-only queries only, with a time and row budget.

## The catalogue feed

The harvested metadata as a DCAT-AP catalogue, page by page (follow
`hydra:next`):

```http
GET /index/catalog?size=100
Accept: text/turtle
```

The FDPs themselves are records too, as data services of the catalogue
(`dcat:service`). To read only what changed, for example since a previous
harvest, add `since` (ISO 8601; UTC when no time zone is given):

```http
GET /index/catalog?since=2026-12-01T00:00:00Z
```

`since` gives the records harvested again from that moment, and, when the
feed has a conformance minimum, those validated again. A record can also
become visible without either: its FDP accepted or no longer expired, or
DCAT sources shown with the FDPs again. Read the whole feed from time to
time to see those, and what was removed; an FDPneo Index reading another
one does so every seventh read.

and over OAI-PMH, for harvesters that speak it:

```http
GET /index/oai?verb=ListRecords&metadataPrefix=dcat_ap
```

## Registering a DCAT source

`POST /index/register` (anyone) and `POST /index/entries` (administrators)
take `kind`: `fdp` (the default) or `dcat`, for a DCAT catalogue, a dump
file (optionally gzipped) or a single DCAT record:

```http
POST /index/register
Content-Type: application/json

{"clientUrl": "https://portal.example.org/catalog.ttl", "kind": "dcat"}
```

The index reads the document at once and says what it found (`state`,
`title`). A DCAT source proposed by a visitor waits for an administrator,
whatever the approval policy. Entries carry `kind` in `/index/entries` and
on each entry.

When the index filters DCAT sources (setting `sources.selection`:
`filter`), a source keeps what the network profile's `sources.keep` rules
match. An administrator can give a source rules of its own, which replace
them from its next harvest, with `PUT /index/entries/{uuid}` (`null`
returns to the profile's):

```json
{"options": {"sourceKeep": [{"theme": ["http://publications.europa.eu/resource/authority/data-theme/HEAL"]},
                            {"text": ["rare disease"]}]}}
```

Harvests count what the selection left out (`leftOut`, per harvest and per
run).

## The index itself

`GET /` answers JSON by default: the index's name, version, and the
addresses of its ping, search, SPARQL and feed. Asked for RDF (`Accept:
text/turtle`, or `?format=ttl`, `jsonld`, `rdf`, `nt`) it describes the
index for another index that would index it:

```turtle
<https://index.example.org/> a fdp-o:FAIRDataPointIndex , dcat:DataService ;
    dcat:servesDataset <https://index.example.org/#directory> ,
                       <https://index.example.org/index/catalog> .

<https://index.example.org/#directory> a dcat:Catalog ;
    dcat:service <https://fdp.example.org/> ;
    dcat:record <https://index.example.org/#entry-2b7e…> .

<https://index.example.org/#entry-2b7e…> a dcat:CatalogRecord ;
    foaf:primaryTopic <https://fdp.example.org/> ;
    fdp-o:indexState fdp-o:IndexStateActive ;
    fdp-o:fetchedAt "2026-12-03T09:12:00Z"^^xsd:dateTime .
```

The directory lists the FDPs visitors can see; `fdp-o:indexState` is their
state as `/index/entries` gives it (`IndexStateUnknown`, `Active`,
`Inactive`, `Unreachable`, `Invalid`). The terms are proposed for the FAIR
Data Point Ontology 2.1.

### Indexes below this one

An index registered as a child (`kind: index`, or found to be one when it
pings) is read through its description and its feed. The directory and the
feed then say how copies came:

```turtle
<https://index.example.org/#directory> dcat:catalog <https://child.example.org/#directory> .
<https://child.example.org/> a fdp-o:FAIRDataPointIndex ;
    dcat:servesDataset <https://child.example.org/#directory> .

<https://index.example.org/#entry-91c0…> a dcat:CatalogRecord ;
    foaf:primaryTopic <https://fdp.example.org/> ;
    fdp-o:indexedVia <https://child.example.org/> .

# A record of the feed
<https://index.example.org/index/catalog/records/Xb…> a dcat:CatalogRecord ;
    foaf:primaryTopic <https://fdp.example.org/dataset/1> ;
    prov:hadPrimarySource <https://fdp.example.org/> ;
    prov:wasDerivedFrom <https://fdp.example.org/dataset/1> ,
                        <https://child.example.org/index/catalog/records/7Q…> ;
    fdp-o:indexedVia <https://child.example.org/> .
```

Every feed record names the FDP or source it came from
(`prov:hadPrimarySource`); a copy through a child also names the child's
record and the indexes it came through. In the API:

```
GET /index/search?via=self                          # registered with this index itself
GET /index/search?via=https://child.example.org/    # everything below that index
GET /index/entries?via=https://child.example.org/   # what it lists
GET /index/entries/{uuid}/memberships               # the indexes that list an entry
GET /index/entries/info                             # indexes: the tree of indexes below
```

A search answers `indexes` (matches per index, nested by `parent`) once the
index has a child. An entry says whether it was registered here (`direct`)
and which child its copies come through (`through`); a child's entry has
`childIndex` (what the last reading found). `options.harvestDirectly: true`
makes the index read a child's FDPs itself.

## FDPs

The directory, in the Java FAIR Data Point index's format:

```http
GET /index/entries?page=0&size=20
```

`kind=fdp` or `kind=dcat` lists one kind of source; `/index/entries/info`
counts the entries of each kind (`kinds`).

An FDP's metadata health, when the index publishes reports:

```http
GET /index/entries/{uuid}/health
```

Checking an FDP before registering it: the answer (`202 Accepted`) has an
`id`; poll it until `status` is `done` (a check takes up to two minutes).
The result has the root metadata's state and the health `report` of a
sample of the FDP's pages. `GET /index/checks` says whether the caller may
check.

```http
POST /index/checks
Content-Type: application/json

{"clientUrl": "https://fdp.example.org"}
```

```http
GET /index/checks/{check}
```

The network's benchmarks on an FDP, when the index publishes health reports:
per benchmark, its records assessed and per condition how many meet it, and
the result on the FDP itself. The results per record can be filtered by
benchmark, by `condition` and by `met`:

```http
GET /index/entries/{uuid}/benchmarks
```

```http
GET /index/entries/{uuid}/benchmarks/results?met=false&size=10
```

One result, with every test's verdict and log, is at
`GET /index/benchmark-results/{id}`; the FAIR Testing Resources result set as
the runner gave it (JSON-LD) at `GET /index/benchmark-results/{id}/result-set`.
Administrators run the benchmarks on one record at once with
`POST /index/entries/{uuid}/benchmarks/runs` and `{"record": "…"}` (the FDP
itself when left out); the answer is `202 Accepted`, or `409` while runs are
off.

An FDP's harvests, the latest first: when the index walked its metadata,
how each walk ended, and the pages it read, added, changed, removed, found
unchanged and could not read, per run too:

```http
GET /index/entries/{uuid}/harvests?size=5
```

Each harvest's IRI is `/index/harvests/{id}`: JSON, or Turtle, JSON-LD,
N-Triples and RDF/XML in PROV-O and the FAIR Data Point Ontology (`format`
or `Accept`); a browser is sent to its page.

An FDP's conformance report, when the index publishes reports:

```http
GET /index/conformance/entries/{uuid}
```

## Statistics

What the index holds now, FDPs by month of registration, datasets by year of
issue, and daily counts over the last `days` (365 by default), as the
Statistics page shows them:

```http
GET /index/stats?days=90
```

`history.series` has one value per day for each count (`fdps.total`,
`fdps.state.ACTIVE`, `records.kind.dataset` …), `null` where the index took no
count that day. Conformance shares are there only for those who may read
conformance reports.

## Search engines and browsers

An OpenSearch description lets browsers add the index as a search engine:

```http
GET /index/search/opensearch.xml
```
