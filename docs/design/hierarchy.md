# Indexes of indexes (TASKS 16.1)

Status: **built** (2026-12-08): the seven recommendations of §6 were
agreed on 2026-12-03; 16.2 to 16.8 are built (§8), with the deviations
listed there.

## 1. Why

The FAIR Data Point idea has many indexes, and it has them today: each index
knows the FDPs that pinged it or that an administrator registered. Each index
is flat, though. The original idea also had **hierarchy**: an index that
indexes FDPs and other indexes.

- A thematic index (say, for one group of diseases) indexes the FDPs of its
  field.
- A network's index indexes some FDPs directly and the thematic index as
  well.
- A visitor of the network's index searches everything, the FDPs it indexes
  directly and those below the thematic index, or only the FDPs of one
  index.

The same shape appears elsewhere: institutional, regional, national and
European catalogues. The European Health Data Space requires each national
catalogue to be federated into the EU datasets catalogue (Regulation (EU)
2025/327, Art. 79), in HealthDCAT-AP (ADR-0021 of FDPneo). There, the upper
level takes the lower level's catalogue, and it does not, or may not, reach
the data holders below.

Nothing here depends on one network. An index is a child because it says it
is an index and publishes a catalogue, not because of its name or its
network.

## 2. What exists

Every index already publishes what a parent would read:

| Surface | What it gives | Gaps for a parent |
|---|---|---|
| `GET /` (JSON) | name, version, and the addresses of ping, search, SPARQL, feed and OAI-PMH | FDPneo's own JSON; no RDF saying "this is an index" |
| `GET /index/entries` | the FDPs it lists, with state (the reference index's contract) | no RDF; says nothing about child indexes |
| `GET /index/catalog` | DCAT-AP, paged with Hydra: one `dcat:CatalogRecord` per catalogue, dataset, series and service, with the copy's provenance (15.3) | FDP roots are left out; no "changed since"; removals show only as absence; needs search on |
| `GET /index/oai` | the same records over OAI-PMH, incremental with `from` | as the feed |
| `/index/sparql` | the harvested graphs and the provenance graph | |

Phase 12 (proposed, its questions still open) plans the connector protocol
(12.1: probe, enumerate, fetch) and DCAT sources (12.2: a dereferenceable
catalogue or a dump). **A child index is a DCAT source with more**: the list
of its FDPs and their states, and its own children.

## 3. Three ways for a parent to take a child (question 1)

| | a. Directory only | b. Copies through the child's catalogue | c. Query at search time |
|---|---|---|---|
| What the parent reads from the child | its list of FDPs | its catalogue feed (records with provenance) and its list of FDPs | nothing stored; each search is forwarded |
| Who contacts the FDPs | the parent, as for its own FDPs | only the child | only the child |
| Load on an FDP | one walk per index above it | one walk in the whole network | one walk in the whole network |
| FDPs only the child can reach | missing | included | included |
| Freshness | the parent's own | the child's, plus the parent's interval | the child's |
| Search, facets, SPARQL, health, conformance, benchmarks | unchanged | unchanged (they read copies) | hard: facets and counts from several indexes, ranks not comparable, SPARQL needs `SERVICE` |
| A child that is not an FDPneo index | needs its FDP list in a known form | any paged DCAT-AP catalogue (12.2) | needs our search API |
| Fits "the upper level takes the lower level's catalogue" | no | yes | partly |
| Provenance | the parent's harvests | parent record ← child record ← FDP record, as built in 15.3 | none |

**Recommendation**: b, with a as a per-child option ("harvest this index's
FDPs ourselves") for networks that want their own freshness and checks and
may contact the FDPs. c is left out; a `SERVICE` clause to a child's SPARQL
endpoint can come later if asked for.

## 4. Proposed design (with the recommendations of §6)

### 4.1 An index says what it is

`GET /` answers RDF on content negotiation (Turtle, JSON-LD), the JSON
stays the default:

```turtle
<https://index.example.org/> a fdp-o:FAIRDataPointIndex , dcat:DataService ;
    dct:title "Example index" ;
    dcat:servesDataset <https://index.example.org/#directory> ,
                       <https://index.example.org/index/catalog> .

<https://index.example.org/#directory> a dcat:Catalog ;
    dcat:service <https://fdp1.example.org/> ;                   # its FDPs
    dcat:catalog <https://child.example.org/#directory> ;        # its child indexes (16.4)
    dcat:record <https://index.example.org/#entry-2b7e…> .

<https://index.example.org/#entry-2b7e…> a dcat:CatalogRecord ;
    foaf:primaryTopic <https://fdp1.example.org/> ;
    fdp-o:indexState fdp-o:IndexStateActive .
```

FDP-O makes an FDP a `dcat:DataService`, so `dcat:service` lists FDPs with
existing terms; `dcat:catalog` lists child indexes. The **directory** (what
the index lists) and the **feed** (the copies it harvested) are two
catalogues the index serves. An FDP's **state in an index** is on the
directory's record of it (`fdp-o:indexState`, question 7); the index is an
`fdp-o:MetadataService` in FDP-O 2.1, so `dcat:servesDataset` links it to
both catalogues without a new term.

An index can be a child only with `FDPINDEX_PUBLIC_URL` set: its IRIs must
resolve, and its IRI is how cycles are found (§4.5).

### 4.2 What a child publishes in addition

For every index, whether it has a parent or not:

- FDP roots in the feed (a record per FDP), so the parent gets each FDP's
  own description and not only what lies below it. Their state is in the
  directory (§4.1), so the index states it once.
- `since` on the feed: records changed after a moment, so a parent reads
  only what changed. A full read every seventh harvest (default) shows what
  was removed.
- The provenance chain kept: a record the child itself took from its own
  child says so (`prov:wasDerivedFrom` the grandchild's record).

### 4.3 Registering a child

- An index registers with a parent the way an FDP does: by **ping**, with
  its own URL. The parent probes the URL, reads that it is an index (§4.1),
  and stores it as an entry of kind `index`. An administrator can also
  register one by URL.
- One ping brings in many FDPs, so a new index waits for an administrator
  whatever the approval policy (question 2).
- Any URL answering a `dcat:Catalog` that is not an index is a DCAT source
  (12.2). Its records count as that source's, with no FDPs below it.

### 4.4 Storage

- The child is an `index_entry` of kind `index`.
- Each FDP the child lists becomes an `index_entry` of kind `fdp`, marked as
  reached **through** the child and not walked by the parent (with option b).
  A membership table keeps `(fdp entry, index entry, depth, path)`.
- The records land in `harvested_node` under the FDP's entry, exactly as
  harvested ones do. Search, SPARQL, labels, the feed, conformance, metadata
  health and benchmarks need no change.
- An FDP the parent indexes **directly** and through a child is one entry:
  the parent's own harvest wins for the copy, and both memberships are kept,
  so it shows under "this index" and under the child.
- An FDP reached through two children is one entry; the copy with the more
  recent `fdp-o:fetchedAt` wins.

### 4.5 Harvesting a child

- A harvest of a child is an `fdp-o:Harvest` that `prov:used` the child
  index, with runs and counts as in 15.3.
- It reads the child's description (FDPs, states, children), then its feed
  from `since`.
- Each copied record gets the parent's own feed record with
  `prov:wasDerivedFrom` the child's record, which is derived from the FDP's
  record. A grandparent sees the full path.
- **Cycles** (A indexes B, B indexes A): a record whose chain already
  contains the parent's own IRI is dropped. A depth limit of 5 guards
  against chains without IRIs.

### 4.6 Choosing the scope

- Search gets a facet **Index**: "this index directly" and each child, and
  under a child its own children, with counts. Selecting a child selects
  everything below it (question 4). The facet appears only when the index
  has children. `?via=<index>` links straight to one index's records.
- The directory gets the same filter and shows child indexes as entries
  with their own page: their FDPs, their latest harvest, "Search this
  index's records".
- SPARQL: the membership is in the provenance graph
  (`<fdp> fdp-o:indexedVia <child>`, question 7), so a query can do the
  same.

### 4.7 States and checks below a child

The parent does not contact FDPs below a child (option b). Their state is
the child's (question 6 asks whose verdict the parent shows). Everything
computed from copies (conformance, metadata shape, profile requirements,
benchmarks, which FAIR Champion runs, not the index) works as for direct
FDPs, measured against the parent's profile. What needs a walk (reach, dead
ends, failed pages) comes from the child's harvests.

### 4.8 Parents and children that are not FDPneo indexes

- **As a child**: any DCAT-AP harvester (the EU catalogue, CKAN with
  `ckanext-dcat`, piveau) can harvest an FDPneo index's feed today. A strict
  feed (`surfaces.feed`) keeps only records that conform to a pack, for
  example HealthDCAT-AP.
- **As a parent**: a child that is any paged DCAT-AP catalogue is a DCAT
  source (12.2). The scope filter works for it; it has no FDPs below it,
  since it does not list them.

## 5. What this needs from phase 12

The index kind is a connector (12.1) that reads a DCAT catalogue (12.2) and
then the index-specific parts. Building 12.1 and 12.2 first, and the
hierarchy on them, avoids a second reader for the same feeds. Phase 12's own
questions (`sources.md` §6) are still open; two of them (who may register
non-FDP sources; "sources" or "FDPs" in the wording) touch this design too.

## 6. Questions

1. **How a parent takes a child**: a. directory only, b. copies through the
   child's catalogue, c. query at search time, d. b with a as a per-child
   option. *Recommended: d.*
2. **Registering a child**: a. administrators only, b. ping like an FDP,
   always approved by an administrator, c. ping under the approval policy as
   for FDPs. *Recommended: b.*
3. **Which of the child's FDPs enter**: a. all that the child accepts (the
   child is accepted or rejected as a whole), b. each under the parent's
   approval policy, c. a, plus leaving out single FDPs. *Recommended: c.*
4. **Depth**: a. everything below, cycles cut, b. only the child's direct
   FDPs, c. a depth per child. *Recommended: a.*
5. **Scope in search**: a. a facet Index (combinable, with counts), b. a
   selector above the search (one index at a time), c. both. *Recommended:
   a.*
6. **Whose verdict on FDPs below a child**: a. the parent's, on the copies
   and against its profile, with reach from the child's harvests, b. the
   child's, as it reports it, c. both side by side. *Recommended: a.*
7. **Terms**: a. add `fdp-o:indexedVia`, an FDP's state in an index, and the
   index-to-catalogue link to the local FDP-O 2.1 draft, b. DCAT only, with
   states in the JSON list. *Recommended: a.*

## 7. Tasks (if the recommendations hold)

- 16.1 This design.
- 16.2 What every index publishes: RDF self-description at `/`, FDP roots in
  the feed with their state, `since` on the feed, the chain of derivation.
- 16.3 Child indexes through the DCAT reader of phase 12 (12.3), with what is particular to an index.
- 16.4 The index kind: probe, ping and registration, membership, harvests of
  a child, leaving out FDPs.
- 16.5 One entry per FDP across direct and indirect paths; cycles.
- 16.6 Scope: the Index facet, `?via=`, the directory filter, the child
  index's page, the membership in SPARQL.
- 16.7 Checks below a child; the option to harvest a child's FDPs directly.
- 16.8 Documentation: administering (hierarchies), data holders, API.

## 8. As built

**16.2 (2026-12-03).**

- `GET /` in RDF (`fdpindex.catalog.directory`) as §4.1: the directory is
  `<{public URL}/#directory>`, each FDP's record `<…/#entry-{uuid}>` with
  `fdp-o:indexState`, `dct:issued` (registration), `dct:modified` and
  `fdp-o:fetchedAt` (the last read of its root), and `rdfs:seeAlso` its
  JSON. An FDP is named by its root metadata's subject, as in the feed, or
  by its URL until the index has read it (`dcat:endpointURL` is always its
  URL). Only FDPs visitors can see are listed. JSON stays the answer for
  `application/json`, `text/html` and `*/*`, and when JSON comes first in
  `Accept`.
- The feed and OAI-PMH have a record per FDP root, linked with
  `dcat:service`. The record adds `a dcat:DataService` to the FDP: entailed
  by `dcat:service`, and needed by DCAT-AP, whose catalogue record shape
  wants its topic to be a catalogue, dataset, series or data service. FDPs
  typed only as `r3d:Repository` would otherwise fail it.
- `since` on `GET /index/catalog` (the feed already had it for OAI-PMH's
  `from`); Hydra links keep it.
- FDP-O 2.1 draft (local branch `propose/fdpneo-index-harvest-terms`,
  commit bdbb793): `fdp-o:IndexState` with `IndexStateUnknown`, `Active`,
  `Inactive`, `Unreachable`, `Invalid`; `fdp-o:indexState` and
  `fdp-o:indexedVia` on `dcat:CatalogRecord`; `fdp-o:FAIRDataPointIndex`
  also an `fdp-o:MetadataService`.
- The chain of derivation (§4.2, third point) needs a child to copy from and
  comes with 16.4.

**16.3 to 16.8 (2026-12-08).**

- `fdpindex.hierarchy` reads a child: `describe` (its `GET /`), and
  `read_feed`/`read_feed_page` (its catalogue feed, split per resource with
  the DCAT reader's skolemising and closure; a dataset's distributions go
  with it). The service's child harvest syncs what the child lists, then
  reads the feed as a walk over runs (`HarvestWalk.queue` holds the next
  page), `since` the start of the last complete read less five minutes, and
  whole every seventh read (`FULL_READ_EVERY`) and whenever an FDP changed
  hands. Only a complete full read removes copies.
- Storage as §4.4: `index_entry.kind = "index"`, `direct` (registered here)
  and `through_uuid` (the child its copies come from), `child_index`,
  `index_membership (member, child, index IRI, depth, the child's state,
  record and fetchedAt)`, `harvested_node.derived_from` (migration 0025).
  Copies are keyed by the resource's IRI, as DCAT sources are.
- **Attribution** (not in §4): every feed record says which FDP or source
  it came from, `prov:hadPrimarySource` the FDP as the directory names it,
  so a parent (and a grandparent) knows whose copy a record is. A copy the
  child took through its own child adds `prov:wasDerivedFrom` that child's
  record and `fdp-o:indexedVia` the chain. A record naming no source is
  stored under the child's own entry.
- **Two children** (§4.4 said the copy with the more recent `fetchedAt`
  wins, per copy): per FDP, the child it came through first keeps it,
  unless another child's directory says it read the FDP more than a day
  more recently. Comparing copy by copy would mix two children's walks in
  one FDP.
- **Registered here**: a ping from the FDP or a registration makes an
  entry `direct` and read here; an administrator's "check now" on a copied
  FDP checks it but does not.
- **States** (§4.7): ACTIVE and INACTIVE from the child are both valid
  here, told apart by this index's own valid duration from the child's
  `fetchedAt`. Copied entries are not checked by this index's sweep.
- **SPARQL** (§4.6 proposed `<fdp> fdp-o:indexedVia <child>`): FDP-O 2.1
  puts `fdp-o:indexedVia` on a catalogue record, which the feed and the
  directory carry. The provenance graph states membership as the child's
  own directory does: `<index> dcat:servesDataset <directory>`, `<directory>
  dcat:service <fdp>` (`dcat:resource` for a DCAT source), for every index
  below this one.
- **Checks** (§4.7): reports of copies mark the FDP specification's findings
  not applicable and say they are copies (`copied`); the walk's failures
  are the child's. Declared conformance still fetches the profiles records
  name from the FDP's site, as for any record: the parent's verdict needs
  them.
- **API**: memberships are their own endpoint
  (`/index/entries/{uuid}/memberships`) rather than part of an entry's
  detail; the tree of indexes is in `/index/entries/info`.
- A child pings its parents (`FDPINDEX_PARENT_INDEXES`, every
  `FDPINDEX_PARENT_PING_DAYS`, 7) with its public URL, which it needs.
- Tried on two local indexes on PostgreSQL: the parent copied the 74
  resources of the child's three sources (data.gov.ie filtered, a loose EU
  portal dataset, the FAIR Data Point Index) in one page, without contacting
  them, with search counts equal to the child's; the next read asked only
  for what changed.

**After review (2026-12-09).** A review of 16.3 to 16.8
([reviews/2026-12-09-hierarchy-review.md](../reviews/2026-12-09-hierarchy-review.md))
changed:

- An address is an index when the document describes the index at that
  address, or describes no FDP at all; an FDP naming the index it belongs
  to stays an FDP (`describe(..., exact=True)` for entries not registered
  as indexes).
- Copies are stored only for accepted entries with harvest on: rejection
  and *directory only* hold for copied FDPs, and a full read removes what
  was stored before.
- A ping that claims a copied entry meets the approval policy; only an
  administrator's registration keeps it accepted.
- Records read by this index itself no longer carry the child's record
  (`prov:wasDerivedFrom`) after a takeover.
- What a child stops listing leaves after `MISSES_BEFORE_RELEASE` (3)
  readings in a row (`index_membership.missed`, migration 0026); a rejected
  entry stays as a tombstone. The child's acceptance is re-read under a lock
  before its members are synced.
- Two children: a `fetchedAt` in the future counts as now, and a child that
  gives no date keeps what it has.
- What a child says is checked like any outside input: its IRI, directory
  and feed, `fdp-o:indexedVia` (without the child itself, once each), record
  IRIs and sources must be web IRIs a column holds.
- Migration 0025's downgrade removes index entries and copied entries.

