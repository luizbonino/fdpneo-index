# Changelog

All notable changes to the FDPneo Index. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/); versions follow
[Semantic Versioning](https://semver.org/). The server and the client are
released together, with one version.

## [Unreleased]

## [0.1.2] - 2026-12-10

### Changed

- **Directory**: opens on the active entries; *All* is the last tile.
- **States**: an HTTP error answer (such as *404 Not Found*) makes an entry
  *unreachable*, like no answer, instead of *invalid*. *Invalid* now means a
  document came but was not usable metadata. A scheduled check still waits for
  several failures in a row before marking an entry unreachable.

## [0.1.1] - 2026-12-09

### Fixed

- **DCAT sources**: a listing page that times out is read again in the walk's
  next run, as after a 429, instead of ending the harvest there with every
  later page unread (datos.gob.es, about six seconds a page, timed out on
  page 23 of 105). A page that keeps timing out ends the walk after a day
  without progress, partial, removing nothing.

## [0.1.0] - 2026-12-09

The first release:

- **Directory**: the Java FAIR Data Point index's API (`POST /` pings,
  `/index/*`), entries, approvals, settings, webhooks with retries, and an
  importer from a Java FDP's index (ADR-0001).
- **Liveness checks** of registered FDPs (ADR-0004).
- **Harvest** of every FDP's metadata into PostgreSQL, with conditional
  requests, stale nodes kept on partial failures, and outbound safety
  (ADR-0002).
- **Faceted search** over all harvested metadata: full text in 16
  languages, facets including Theme and Subject, filters on any property,
  default facets set by administrators, "Show as SPARQL", measured at
  1 000 FDPs (ADR-0005, docs/search-performance.md).
- **Temporal coverage**: `dct:temporal` in its DCAT, schema.org, OWL-Time
  and literal forms, searched by overlap (`temporalFrom`/`temporalTo`, a
  year, month or day) and shown on results.
- **Spatial coverage**: a country is one filter value whether an FDP names
  it by the EU authority table, GeoNames, lexvo or an ISO code; continents
  are labelled in ten languages.
- **Number and Yes/No filters** from the profile, with ranges of your own,
  and a bundled **HealthDCAT-AP** extension to load in Settings.
- **Copies across FDPs**: a resource several FDPs list (the same DOI,
  identifier, IRI, or an `owl:sameAs` mirror) says where else it is, and
  **Group copies** shows it once.
- **Accessibility**: an axe-core and keyboard pass over the public pages
  (WCAG 2.2 AA), with fixes to contrast, heading order and the Subject tree.
- **Concept labels** from Wikidata, ROR, OLS and RDF vocabularies, off by
  default (ADR-0006).
- **SPARQL** endpoint and page: editor, builder, example library, charts.
- **Conformance packs**: the SHACL shapes of DCAT-AP 3.0.1, HealthDCAT-AP
  Release 8 (per access level) and Health-RI core v2.0.3, bundled as data
  with the EU vocabulary facts their checks need; operator packs from a
  directory; `fdpindex conformance validate` checks a file offline, and
  `GET /index/conformance/packs` lists them.
- **Conformance checks** of every harvested record in the background
  (worker processes; only changed records again), with a report on each
  FDP's page (most frequent problems, the records that have them), findings
  on each resource's page, and settings for the profiles and who may read
  reports (public by default).
- **Conformance in search and per surface**: a "Meets profile" filter and
  card line, and a minimum per surface (search, SPARQL, the list of FDPs,
  the catalogue feed) that shows visitors only conforming records.
- **Catalogue feed**: the harvested metadata republished as DCAT-AP 3 at
  `/index/catalog` (Hydra paging) and over OAI-PMH at `/index/oai`, one
  catalogue record per resource with links back to its FDP, for
  aggregators such as data.europa.eu.
- **EHDS deployment profile** (`FDPINDEX_DEPLOYMENT_PROFILE=ehds`):
  HealthDCAT-AP checked first, a feed of HealthDCAT-AP records only, and the
  HealthDCAT-AP search extension, now with quality certificates.
- **Seven interface languages**: English, Dutch, German, French, Spanish,
  Italian and Portuguese, chosen in the header and remembered; dates and
  numbers in the reader's language; metadata shown in the interface language
  by default; the search filters' names and saved searches' titles per
  language.
- **Documentation site** (MkDocs, built in CI and attached to releases),
  with guides per audience, a configuration reference, API examples that
  run in the tests, and a guide for AI agents through fdp-mcp's index mode.
- **Statistics** (`/statistics`, `GET /index/stats`): FDPs and records now
  and over time (daily counts, kept from the upgrade on), registrations by
  month, datasets by year of issue, conformance shares and the FDPs with most
  records, counted as visitors see the index; charts with tables and "Open as
  SPARQL query" links.
- **Where FDPs are, and where their data is about**: two maps on the
  Statistics page. An FDP is placed by an administrator's choice, its own
  `r3d:country`, its publisher's ROR record, its country-code domain or its
  server's address (DB-IP Lite, after redirects), in that order, and its page
  says which; records by the country their `dct:spatial` names (EU country
  codes, NUTS), each country a search. `fdpindex geoip download`; the image
  includes the month's database (`GEOIP_MONTH`).
- **`deploy/compose.proxy.yaml`**: the client joins the Docker network of a
  reverse proxy on the same host, such as Caddy.
- **Records are checked against what they declare** (TASKS 15.12): the
  profiles they name with `dct:conformsTo`, an FDP profile's own SHACL
  (read from the FDP's site under the outbound rules, kept for a day) or a
  bundled pack whose specification they name. "Declares no profile" is not
  held against a record. This is the default; **DCAT-AP 3.0.1 is no longer
  on by default**, and the profiles an administrator activates are shown as
  this index's requirements or as lenses. Migration 0020.
- **Harvest provenance** (TASKS 15.2, 15.3): every walk over an FDP's
  metadata is kept as a harvest with its runs, its outcome (failed walks
  too), page counts and failure reasons, public at `/index/harvests/{id}` in
  PROV-O and the FAIR Data Point Ontology 2.1 (draft) or JSON, and listed per
  FDP. Catalogue-feed and OAI-PMH records say where each copy came from:
  `prov:wasDerivedFrom`, `prov:wasGeneratedBy` its harvest, fetch time,
  content hash and staleness. SPARQL has the latest harvest of each FDP in
  `urn:fdpindex:provenance`; FDP, harvest and resource pages show it. Walks
  from before are rebuilt from their events. Migration 0022.
- **Plain DCAT sources** (TASKS 12.2, 12.3): a DCAT catalogue, a dump
  file (gzip too), a catalogue paged with Hydra, or a single DCAT record
  can be registered (`kind: dcat`); the index reads it through DCAT's own
  relations, downward only, splits documents into their resources, and
  harvests it like an FDP. Proposed by anyone, approved by an
  administrator. `FDPINDEX_DCAT_DUMP_MAX_BYTES` (50 MB). Migration 0023.
- **What DCAT sources keep** (TASKS 12.4): setting `sources.selection`,
  `everything` or `filter`; rules in the network profile's `sources.keep`
  (theme, keyword, text, publisher, any property, catalogue) or a source's
  own (`sourceKeep`); harvests count what was left out. Migration 0024.
- **How DCAT sources show** (TASKS 12.5): setting `sources.display`,
  `mixed` (the default) or `apart`; search's `source` filter and
  `sourceKinds` counts, the Kind of source choice and a DCAT badge in the
  client; the directory's Kind filter (`kind`, `kinds`); apart, statistics
  and the feed keep to FDPs.
- **DCAT sources in the client and the guides** (TASKS 12.6 to 12.8):
  registering one on the Register page, its page with its own rules and
  what harvests left out, the DCAT sources settings card; metadata health
  for DCAT sources without the FDP specification's checks; administering,
  data holders' and user guides.
- **What a parent index reads** (TASKS 16.2, indexes of indexes): `GET /`
  answers RDF when asked (`format` or an RDF type in `Accept`; JSON stays
  the default): the index as an `fdp-o:FAIRDataPointIndex`, and its
  directory, a `dcat:Catalog` listing every FDP visitors can see with its
  state (`fdp-o:indexState`). The catalogue feed now has a record per FDP
  root (`dcat:service`), and `since` for the records that changed from a
  moment on.
- **Indexes of indexes** (TASKS 16.3 to 16.8): another index can be a
  child (`kind: index`; a ping from one is recognised and waits for an
  administrator). The parent reads the child's directory and catalogue
  feed (what changed since the last read, all of it every seventh read) and
  copies each record under its FDP or source without contacting it; every
  level below comes through, cycles and chains deeper than five are cut;
  an FDP registered here stays read here. `FDPINDEX_PARENT_INDEXES` and
  `FDPINDEX_PARENT_PING_DAYS` make an index ping its parents. Search's
  `via` and `indexes`, the directory's `via`, `/index/entries/{uuid}/
  memberships`, the index tree in `/index/entries/info`; feed records name
  their source (`prov:hadPrimarySource`) and, for copies, the child's
  record and `fdp-o:indexedVia`; SPARQL's provenance graph lists what each
  index below lists. The option to harvest a child's FDPs directly; health
  reports of copies say so. Client: the Index filter, the directory's
  Listed by filter, a child index's page, Listed by on an FDP's page.
  After review: rejection and *directory only* hold for copied FDPs; a
  ping for a copied FDP meets the approval policy; an FDP a child stops
  listing leaves after three readings without it; an FDP that names its
  index stays an FDP. Migrations 0025 and 0026.
- **After review of phases 12 and 15**
  ([reviews](docs/reviews/2026-12-09-dcat-and-statistics-reviews.md)):
  conformance checks one entry at a time, so shapes an FDP declares that
  pySHACL refuses fail that record, not the whole loop; a benchmark's
  description that cannot be read again keeps its results; a walk that
  reads nothing for a day ends, partial; health does not report pages
  the index left unread as *linked only through DCAT*, and an empty
  catalogue with `dct:isPartOf` is reported. DCAT sources: unchanged and
  changed pages of one walk both keep what they give; an IRI with a space
  is percent-encoded instead of failing the harvest; pages count against
  the page budgets; an empty answer removes nothing; next pages given as
  strings are followed; every member of a gzip file is read; addresses
  longer than 2 048 characters are left aside.
- **User-Agent** `fdpneo-index harvester (+https://github.com/luizbonino/fdpneo-index)`:
  some portals' firewalls (Finland's avoindata.suomi.fi) admit harvesters by
  that word and refuse other unknown agents.
- **Outbound connections** try a host's checked addresses IPv4 first, then
  the others in turn: an FDP or source with both IPv6 and IPv4 addresses was
  unreachable from a host without IPv6 (Docker's default) when its IPv6
  address sorted first (datos.gob.es).
- **DCAT sources** paged with the Linked Data API's `xhv:next` (the XHTML
  vocabulary's link, as datos.gob.es pages) are read page after page.
- **Hardening after review** (the deferred findings of
  [the reviews](docs/reviews/)): a child index's feed is read only on its
  own site, and an oversized page is asked again at half the size;
  switching *harvest directly* no longer runs the harvest in the request;
  a child's own records name it in `fdp-o:indexedVia`; the tree below a
  child counts levels as members do. Declared profiles are read within 10
  documents and 60 s; a health report computed while the profile changed
  stays due, and one that fails waits for the next walk; visitors'
  pre-checks have their own slots. A DCAT catalogue that describes several
  of its datasets is the root, a `Link` header makes a listing, and IRIs
  under another entry's skolem base are refused. With a conformance
  minimum, the feed's `since` includes records validated again. Migration
  0023's downgrade removes DCAT sources. The index warns at start without
  `FDPINDEX_PUBLIC_URL`.
- **The network's benchmarks** (TASKS 15.10): the FAIR Testing Resources
  benchmarks a network profile names (ERDERA's Onboarding Benchmark, for
  one) run through FAIR Champion on every record they apply to, read from
  the benchmark's own description. Off by default; on request (an
  administrator runs one record) or scheduled (after a harvest, records that
  changed, at most weekly per FDP), one call at a time under a daily cap,
  another FAIR Champion instance if wanted. Results per record and
  condition with the network's guidance and the tests' logs on each FDP's
  page, counts on the Statistics page, the FTR result set republished;
  the network's verdict, never in the health status. Migration 0021.
  Pages no longer grow wider than a phone's screen when a card holds a
  wide table or a long line (the Settings page did).
- **Check before registering** (TASKS 15.11): the Register page and a
  waiting FDP's page read an FDP as the index would, its root metadata and
  the metadata health of a sample of its pages (200 pages, 5 children of
  each), without storing anything (`POST /index/checks`). Open to anyone
  when FDPs are accepted without an administrator, otherwise to
  administrators; the `checkBeforeRegistering` setting changes that. A walk
  stopped at its page limit no longer reports a network's required reach,
  which it cannot know.
- **Network profiles** (TASKS 15.9): what an index expects of its FDPs, as
  one YAML document with a JSON Schema (reach, per-level required and
  recommended properties and types, vocabularies, SHACL shapes, the
  network's own benchmarks). Edited in Settings or installed with
  `FDPINDEX_NETWORK_PROFILE`; shown on a public Expectations page; checked
  in each FDP's metadata health and, for shapes, as the required
  conformance check "This network's rules". The generic default expects
  nothing beyond the FDP specification; ERDERA's is bundled as an example.
- **Lenses** (TASKS 15.13): a profile an administrator switches on is a lens
  by default, which visitors look through one at a time on an FDP's page
  and the Statistics page, worded as not claimed (or with how many records
  declare it); or required, always shown. Search's **Meets profile** filter
  offers "Meets what it declares".
- **Maps** on the Statistics page open on the world, with a view of each
  continent that has FDPs or records, and its count.
- **Metadata health** (TASKS 15.8): after every harvest, how far an FDP's
  metadata reaches (FDP → catalogue → dataset → distribution → data
  service), the pages that could not be read by kind, the index's own stops,
  findings against the FDP specification (records linked only through DCAT,
  children listed only in an LDP container, catalogues without datasets) and
  notes with DCAT's advice that do not count against the FDP. On the FDP's
  page, summed on the Statistics page with a table and CSV download, and at
  `GET /index/entries/{uuid}/health` and `GET /index/health`. Readable as
  conformance reports are. Migration 0019; FDPs harvested earlier get a
  report from the next sweep.
- **Operations**: Compose stack with an optional Keycloak profile, trusted
  reverse proxy, backup and restore (docs/operations.md).

### Fixed

- Registration answers no longer reveal the index's network. When a URL's
  host resolved to a private address, `POST /index/register` (open to
  anyone) answered with that address, so names inside the index's network
  could be looked up through it. The answer now names the host only; the
  address goes to the log.
- Large FDPs are harvested in full. A harvest stopped at 2,000 pages, so
  an FDP larger than that was never held whole (two FDPs on
  home.fairdatapoint.org). It is now a walk over runs of that size, a few
  minutes apart, up to 100,000 pages (50,000 until 2026-11-25:
  `fdp.lovd.nl` has about 69,000), and continues where it stopped; an FDP
  answering `429`, or `503` with `Retry-After`, is left alone for that
  long. Administrators can set an FDP's own budget and other sites it may
  read. Migration 0018. A page that fails but has a stored version still
  leads the harvest to the pages below it.
- One FDP, one entry. URLs that differ only in `http`/`https`, letter case
  in the host, a default port or a trailing slash were separate entries, so
  the FDP counted twice; home.fairdatapoint.org had ten such pairs. A ping
  for a variant now updates the known entry, and
  `GET /index/admin/duplicates` and `POST /index/admin/duplicates/merge`
  clean up the existing ones, keeping the entry that works. Migration 0017.
- Outbound requests: a connection kept open for one host name could carry a
  request for another name at the same address, without that name's
  certificate being checked. The index put the checked address in the URL,
  and connections are pooled by the URL's host. The address is now chosen
  where the socket is opened, and the URL keeps the name, so connections are
  per name and still kept open between requests to one FDP. A request
  without a checked address no longer connects at all. `HTTP(S)_PROXY` is
  ignored for outbound requests, as a proxy would resolve the name itself
  after the check. (Found while fixing F-01 of the 2026-11-23 audit in the
  FDPneo server.)
- SPARQL: one harvested node the store could not parse (an IRI such as
  `<;https://example.org/>`, which rdflib accepts) failed every sync pass, so
  no snapshot was published and SPARQL stayed empty or stale. Such nodes are
  now left out and logged (`sparql_nodes_rejected`), and one FDP's failure no
  longer stops the pass.
- The Register page was wider than a phone's screen (a long command in a
  copy field).
- A literal holding a character Python treats as a line break (U+0085,
  U+2028, form feed; seen in double-encoded UTF-8 on a live FDP) was cut in
  two when a node was stored, which broke the search projection of that
  FDP.
