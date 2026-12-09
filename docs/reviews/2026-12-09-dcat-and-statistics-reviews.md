# Reviews of DCAT sources and of statistics and provenance, 2026-12-09

Two independent reviews (Fable 5.2): one of phase 12 and 16.2 (`e6ef171` to
`81962e3`), one of phase 15 (`505c663` to `a506bae`). The findings below
marked fixed were fixed in the commit that adds this file, each with a
regression test that fails without the fix.

## Phase 15: statistics and provenance

| # | Finding | Resolution |
|---|---|---|
| 1 | Shapes an FDP declares that pySHACL refuses (`SERVICE` in a SPARQL constraint) came back as a report that was not a graph; an `assert` stopped conformance for every entry after it, retried every 5 s | Such a report is the record's error; each entry is validated in isolation; declared IRIs longer than 2 048 characters are left out. Tests |
| 2 | A failed re-read of a benchmark's description deleted every stored result | The last description read is kept (and says so); results go only when the profile no longer names the benchmark or their record left. Test |
| 3 | A walk on an FDP that always answers 429 never ended | A walk whose runs read nothing for a day ends, partial, removing nothing. Test |
| 4 | Health reported pages the index left unread (ceiling, waiting, failures past the 1 000 kept) as *linked only through DCAT* | Not reported when the walk stopped by the index's own rules. Test |
| 5 | *Catalogue without datasets* did not fire for a catalogue with `dct:isPartOf` (every catalogue of the reference FDP) | A link up is not a child. Test |

Deferred:

| # | Finding | Why deferred |
|---|---|---|
| 6 | A data service meets a required reach without the levels between | Depends on what "reach" should mean; to decide with the network profile's users |
| 7 | Declared-profile resolution has no cap on profiles fetched | Bounded by depth, documents and timeouts; a total cap to add |
| 8 | Benchmark calls are not claimed across replicas | The index runs one replica today; needs a lease like walks |
| 9 | A profile change during a health computation leaves a stale report until the next walk | Rare; to store the expectations' digest with the report |
| 10 | Lower-severity items (health failure marker, pre-check slots, `offSite` across runs, backfill at start-up, harvest IRIs without a public URL) | Listed for a later pass |

## Phase 12: DCAT sources (and 16.2)

| # | Finding | Resolution |
|---|---|---|
| 1 | A resource given by an unchanged (304) document and restated by a changed one lost what the unchanged one said; in the other order the reuse was skipped | The stored version is the base a changed document adds to, in either order; a resource's own unchanged document still wins over listings. Tests for both orders and for an own document |
| 2 | One IRI with a space made the whole harvest fail | IRIs that cannot be written are percent-encoded when read (also a source's root); a resource that still cannot be stored fails alone. Test with RDF/XML |
| 3 | Paging was not bounded by the page budget (pages restating one catalogue add no resource) | Documents count against the run budget, and the walk's ceiling counts the larger of documents and resources. Test |
| 4 | A valid but empty answer deleted everything the source had | Documents that give no resource, with nothing left out by the selection, keep what was stored, marked not reached. Test |
| 5 | Next pages given as strings were ignored | Followed when the string is an address or relative to the page. Tests |
| 6 | Only the first member of a gzip file was read | Every member, within the limit; a file cut short is an error. Test |
| 7 | Addresses longer than 2 048 characters failed the run's transaction on PostgreSQL; validators of reused documents were not clipped | Such addresses are left aside; validators clipped. Test |

Deferred:

| # | Finding | Why deferred |
|---|---|---|
| 8 | The catalogue-as-context heuristic can drop a real catalogue | Needs real portals to tune against |
| 9 | Feed `since` misses records that become visible without changing | Full reads (every seventh) are authoritative; to filter on the latest of the relevant times |
| 10 | Resource IRIs are not tied to the source's site | Attribution stays correct; to refuse IRIs under the index's genid base for other entries |

Missing tests the reviews named and still open: `Link: rel="next"`, 429 on a
DCAT walk, off-site links, JSON-LD input, migrations 0023/0024 on PostgreSQL
with data, untrusted declared shapes beyond `SERVICE`, multi-replica runs.
