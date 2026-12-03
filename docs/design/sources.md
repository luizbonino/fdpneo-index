# Sources beyond FDPs — design

- Status: **built** (2026-12-03): 12.1 to 12.8 (§11). CKAN without
  `ckanext-dcat` and Molgenis (§9, 12.9) only on request. CKAN and Molgenis (§9) still proposed. Phase 12 in `TASKS.md`.
- First draft: 2026-11-19, after FDPneo `docs/architecture/discovery.md`
  §1 and §2.
- Context: PostgreSQL with `harvested_node` as the store, one graph per
  source, the reference index's wire contract kept.

## 1. Why

Some networks want their index to include sources that publish DCAT without
being FAIR Data Points: data portals, institutional catalogues, a single
dataset described in RDF on a web site. Whether a network wants that is its
own choice; the index makes it possible and leaves the choice to each index
(decisions 3 and 4).

What a plain DCAT source does not give, compared with an FDP:

- no FDP root, no metadata record about each record, no navigation the FDP
  specification defines: the FDP specification's checks do not apply;
- no ping: liveness and freshness come from polling only;
- size: public portals hold up to millions of datasets, many of them copies
  of other portals' (an institution's dataset in its national portal, then in
  the European one). Search was measured at 2 million resources in all
  (`search-performance.md`).

## 2. Decisions (2026-12-03)

1. **Forms**: one reader for RDF documents: a dump file (optionally
   gzipped), a catalogue endpoint paged with Hydra, and resources on their
   own URLs. **Loose records** can be registered too: the URL of a single
   dataset, series, data service, distribution or catalogue. From the
   registered resource, the reader follows DCAT's relations to the records
   below it (§4). SPARQL endpoints and OAI-PMH sources later, on request.
2. **Sources are registered one by one.** Nothing is discovered
   automatically.
3. **Selection is a setting**: everything a source holds (up to its
   limits), or only what matches a filter, with the network profile's
   filter as the default for every source and a filter of its own per
   source (§6).
4. **Display is a setting**: DCAT sources mixed with FDPs (the default),
   with a filter on the kind of source and a badge; or apart, shown only
   when a visitor asks for them (§7).
5. **Anyone proposes a source; an administrator always approves it**,
   whatever the approval policy for FDPs. Pings stay FDP-only.

Decided by the design, not asked:

6. Datasets described as **blank nodes** get a stable IRI of the index's
   own (§5.3).
7. Metadata health shows the DCAT parts for these sources; the FDP
   specification's checks show as **not applicable**, not as failed (§8).
8. The reader follows links **down** (a catalogue's datasets, a dataset's
   distributions), never up (a dataset's catalogue or series): a loose
   record brings what lies below it, not its parents and siblings (§4).

## 3. What changes, and what does not

An FDP gives the index three things; a DCAT source gives them differently:

| | FDP | DCAT source |
|---|---|---|
| The root: registration, liveness, the directory entry | the FDP's root metadata | the registered resource (§5.1) |
| One document per resource: identity, conditional requests, changes | every resource has its own URL | a document describes many resources; it is split by subject, and changes are found by each resource's content hash (§5.2) |
| Navigation | LDP containers | DCAT's own relations (§4) and Hydra paging |

Below that, nothing changes. The search takes a resource's kind from its
`rdf:type` and its parent from `dct:isPartOf` or the resource that lists it;
SPARQL, the feed, conformance, provenance and benchmarks read stored
resources. Copies of one dataset from several sources are grouped by the
search's duplicate keys (TASKS 8.8): "also published in …".

## 4. Navigation

The relations the reader follows, by the type of the resource that has
them:

| From | Relations followed |
|---|---|
| `dcat:Catalog` | `dcat:dataset`, `dcat:service`, `dcat:catalog`, `dcat:resource`, `dcat:record` (then the record's `foaf:primaryTopic`), `dct:hasPart` |
| `dcat:Dataset` | `dcat:distribution`, `dct:hasPart` |
| `dcat:DatasetSeries` | `dcat:seriesMember`, `dcat:distribution` |
| `dcat:Distribution` | `dcat:accessService` |
| `dcat:DataService` | `dcat:servesDataset`, only when the service is the registered resource |

Not followed: `dct:isPartOf`, `dcat:inSeries`, `dcat:prev`/`dcat:next`
(up or sideways), and a distribution's `dcat:accessURL` and
`dcat:downloadURL` (data, not metadata). A service reached through a
distribution does not lead on to everything it serves: an API that serves a
whole portal would bring the portal.

**When to fetch.** A linked resource is fetched only when the documents read
so far do not describe it (nothing but the link, no `rdf:type`). A catalogue
page that describes its datasets in full costs one request, not one per
dataset. A resource described in its own document keeps that description
over a listing's.

**Where.** Only on the registered URL's site and the sites an administrator
allowed for the source (ADR-0002), as for FDPs.

**Paging.** `hydra:next` and `hydra:nextPage`, on the document or its
`hydra:view`, and a `Link: <…>; rel="next"` header. A page is one page of
the walk's budget.

**Formats.** Any RDF format the index parses, gzip included. Web pages with
embedded JSON-LD are not read (later, if asked for).

The table is the default in code; a network profile may extend it later if
a source needs other relations.

## 5. Reading a source

### 5.1 The root

The registered URL must answer RDF that describes a DCAT resource
(`dcat:Catalog`, `dcat:Dataset`, `dcat:DatasetSeries`, `dcat:DataService`,
`dcat:Distribution`). The root is the resource whose IRI is the URL; else, in
a dump, the catalogue no other catalogue lists; else the only DCAT resource
of the document. Its `dct:title` and publisher fill the directory entry.

States as for FDPs: **valid** when the root is found, **invalid** when the
answer has no DCAT resource ("no DCAT resource found"), **unreachable** when
there is no usable answer. Liveness checks read the root; there is no ping.

### 5.2 Resources from documents

A document is split by subject: each catalogue, dataset, series, data
service, distribution and catalogue record, with the blank nodes it
reaches, is one stored resource (`harvested_node`, keyed by the resource's
IRI). Triples about other IRIs (a publisher, a concept) stay with the
resource that refers to them, as an FDP's document keeps them.

Each document's conditional-request headers and hash are kept per document
(a new table): an unchanged dump costs one request with `304`, and its
resources are reused. Pages of a paged endpoint are asked for again each
walk. A resource no longer present when a walk ends complete is removed;
after a failed or partial walk, it is kept and marked stale, as for FDPs.

### 5.3 Blank-node resources

A dataset (or other DCAT resource) described as a blank node gets a
skolem IRI of the index's own (RDF 1.1 §3.5): `{public URL}/.well-known/genid/{source}/{key}`,
or `urn:fdpindex:genid:{source}:{key}` without a public URL. The key is a
hash of its `dct:identifier` when it has one, which stays put across walks;
else of its content, so a changed description becomes a new resource and
the old one is removed. Its records say `prov:wasDerivedFrom` the document
it came from.

### 5.4 Limits

The walk's limits apply per source as per FDP (pages per run, pages per walk,
100 000 by default, per-source overrides); for a DCAT source they count
resources, not documents, and a document is read whole. A document larger
than the outbound limit fails, except the registered one (a dump), whose
limit is `FDPINDEX_DCAT_DUMP_MAX_BYTES`, 50 MB by default, downloaded and
once gunzipped. (The first draft said 200 MB; parsing that much RDF takes
gigabytes of memory.)

## 6. Selection (decision 3)

Setting **Sources: what to keep**: `everything` (the default) or `filter`.

With `filter`, a dataset or series is kept when one rule matches. The rules
are data, so the index stays free of any network's subject:

```yaml
# network profile, or a source's own options
sources:
  keep:
    - theme: [http://publications.europa.eu/resource/authority/data-theme/HEAL]
    - keyword: [rare disease, orphan disease]   # whole words, case-insensitive
    - property: dct:subject                       # any property
      values: [http://www.orpha.net/ORDO/Orphanet_C001]
    - text: [rare disease]                        # in titles and descriptions
    - publisher: [https://ror.org/05xvt9f17]
    - catalog: [https://portal.example.org/catalog/health]   # only below these
```

- A distribution is kept with its dataset; a catalogue or service is kept
  when something below it is kept, so the structure holds.
- The network profile's `sources.keep` is the default for every source; a
  source's own options replace it.
- What is left out is not stored. Harvests count it (`left out by the
  selection`), and the source's page says how much.
- A loose record that does not match keeps its entry, with nothing stored
  and a note saying so.

## 7. Display (decision 4)

Setting **Sources: how to show them**: `mixed` (the default) or `apart`.

- **Mixed**: search, statistics, the feed and SPARQL include DCAT sources.
  Search has a filter **Kind of source** (FAIR Data Point, DCAT) and cards
  carry a DCAT badge.
- **Apart**: search, statistics and the feed leave them out unless the
  visitor picks the kind of source; SPARQL keeps them in their own graphs,
  which a query can leave out.
- The directory lists them as their own group, **DCAT sources**, in either
  mode; the FDP filter of search becomes **Source** once one exists.
- `/index/entries` carries `kind` (`fdp`, `dcat`); clients of the reference
  ignore it. `GET /` in RDF lists DCAT sources with `dcat:catalog` (a
  catalogue) or `dcat:resource` (a loose record), not `dcat:service`.

## 8. Checks

- **Conformance**: unchanged; DCAT-AP and its profiles are what such sources
  usually claim.
- **Metadata health**: reach through the DCAT relations, failed pages, dead
  links, the index's own stops, and DCAT's advice. The FDP specification's
  findings (root, LDP containers, metadata records) show as not applicable.
- **Network profile**: requirements on datasets and below apply; those on
  the FDP root do not.
- **Benchmarks**: apply to the records, as for FDPs.

## 9. Later: CKAN and Molgenis

- **CKAN** with `ckanext-dcat` is a DCAT source already (its
  `/catalog.ttl`, paged with Hydra). Without it, the CKAN API mapped to DCAT
  (the mapping of the first draft: `title`, `notes`, `tags`, `groups`,
  `organization`, licence, dates, `url`, `resources`), the mapped records
  marked as derived. Only if a network needs a portal without `ckanext-dcat`.
- **Molgenis** EMX2 publishes an FDP of its own: the FDP walk harvests it.

## 10. Tasks

- 12.1 This design.
- 12.2 The kind of source: `index_entry.kind` (migration), registration of a
  DCAT source (anyone proposes, an administrator approves), the root and
  its states (§5.1), liveness checks, `kind` in the API and `GET /`.
- 12.3 The DCAT reader: documents, gzip, Hydra paging, splitting by subject,
  skolem IRIs, navigation (§4), conditional requests per document, removals
  and stale resources, limits; the harvest service runs it for DCAT
  sources, with harvests and provenance as for FDPs.
- 12.4 Selection: the setting, the profile's and the source's rules, the
  counts.
- 12.5 Display: the setting, the Kind of source filter, badges, the
  directory group, Source in search, statistics, feed.
- 12.6 Checks: metadata health for DCAT sources, not-applicable findings,
  the network profile's scope.
- 12.7 Client: the Register page's choice of kind, a DCAT source's page,
  settings, seven languages.
- 12.8 Documentation: administering, data holders, API.
- 12.9 CKAN without `ckanext-dcat`, Molgenis: only on request.

## 11. As built

**12.2 and 12.3 (2026-12-03).**

- `index_entry.kind` (`fdp`, `dcat`) and `source_document` (migration
  0023). `POST /index/register` and `POST /index/entries` take `kind`; a
  visitor's DCAT source is pending whatever the approval policy, and
  verified approval does not apply to it; an administrator's is accepted.
  A URL has one kind: registering it as the other is refused (400).
- `fdpindex.dcat`: the reader of §4 and §5. The harvest service runs it for
  DCAT sources, with walks, runs, budgets, removals, stale resources and
  provenance as for FDPs. Liveness checks read the registered document and
  its root.
- **The root, refined** after reading the EU data portal: piveau serves a
  dataset at an API URL that is not its IRI, and its document names the
  dataset's catalogue with all the catalogue's other datasets as bare
  links. A top catalogue that lists more resources than the document
  describes is therefore context: the roots are what the document describes
  below it, so a loose record stays loose. A document with a next page is a
  listing, and its catalogue is the root.
- **Accept**: no `*/*` (a portal that negotiates then answers its web page);
  a web page answered to the weighted list is asked for again with
  `Accept: text/turtle` alone, which the EU portal needs to give RDF for a
  dataset IRI; a web page in the end fails as "the URL answered a web page,
  not RDF".
- **Sites by host**, not by origin: the EU portal's IRIs are `http` and its
  API `https`.
- Tried on live sources: a loose EU-portal dataset ("Rare Disease Network")
  with its four distributions and without its catalogue; a dataset IRI
  dereferenced through the portal; data.gov.ie's `catalog.ttl` (one
  document, 1 103 resources, about a second); data.gouv.fr's, paged with
  Hydra (799 resources per page of 100 datasets). piveau lists a
  catalogue's datasets as JSON, not DCAT: its catalogues cannot be walked,
  its datasets can be registered as loose records.
- Metadata health is not computed for DCAT sources until 12.6; the
  directory and search show them like FDPs until 12.5 and 12.7.

**12.4 (2026-12-03).**

- `fdpindex.selection`: the rules of §6 (`theme`, `keyword`, `text`,
  `publisher`, `property` with `values`, `catalog`), checked when a profile
  or a source's options are saved (one kind per rule; CURIEs must resolve).
  Setting `sources.selection` (`everything`, `filter`); the profile's
  `sources.keep`; a source's `sourceKeep` option (migration 0024). With
  `filter` and no rules, everything is kept.
- The selection is applied per document while it is read: what a left-out
  dataset links to is not fetched. Links from catalogues are always
  followed (the datasets are judged where they are read); a catalogue with
  links left to follow is kept, so a catalogue may stay although none of
  its datasets matches in the end.
- Each document stores the key of the rules it was read with; other rules
  read it again even when it did not change. A change applies from each
  source's next harvest.
- Harvests count what was left out (`leftOut`, per run and per harvest).
  A loose record that matches nothing keeps its entry; its harvest is
  complete, with nothing stored.
- The run budget counts what is kept, so a filtered run reads further into
  a portal (bytes and time still bound it). On data.gouv.fr, a `text` rule
  "santé" kept 153 resources and left out 2 284 over five pages.

**12.5 (2026-12-03).**

- Setting `sources.display`: `mixed` (the default) or `apart`.
- Search: `source` (`fdp`, `dcat`; both: every kind) and `sourceKinds`, the
  matches per kind whichever is chosen, given only once the index has a
  DCAT source, so FDP-only indexes run no extra query. Apart, a search
  without `source` keeps to FDPs (`query.source` says so). Each hit's `fdp`
  carries `kind`. The client: a **Kind of source** choice with counts in
  the filters, a DCAT badge on cards, the FDP filter named **Source**.
- Statistics count as visitors see: apart, without DCAT sources. The feed
  leaves them out when apart.
- Directory: rather than a separate group, which a paged list cannot keep
  apart, a **Kind** filter (`kind` on `/index/entries`, `kinds` counts on
  `/index/entries/info`) shown once a DCAT source exists, a DCAT badge on
  rows, and "sources" for "FDPs" in the count and the column.
- Seen in a browser with data.gov.ie, a loose EU-portal dataset and an FDP
  (PostgreSQL; light, dark and phone, no overflow or console errors). On
  SQLite, concurrent harvests and projection lose writes (one shared
  connection): local trials need PostgreSQL.

**12.6 to 12.8 (2026-12-03).**

- Metadata health: `fdpindex.findings.analyse(kind="dcat")` leaves out the
  FDP specification's findings and lists them as `notApplicable`; the
  rest applies. "Catalogue without datasets" is among them: a selection can
  rightly leave a catalogue's datasets out.
- Client: the Register page asks what is registered; a DCAT source's page
  shows its kind and resource type, words it as a source (state help, its
  resource, no last ping, "Search this source's metadata"), lets an
  administrator give it rules of its own, and its harvests say what they
  left out; Settings has a DCAT sources card. Tried on data.gov.ie with a
  keyword and a text rule: 311 resources kept, 698 left out, 792 earlier
  copies removed.
- Guides: administering, data holders, user guide; the API, network
  profile and configuration pages since 12.2.
